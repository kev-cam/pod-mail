#!/usr/bin/python3
# mailhub store: run Thunderbird message filters (with FiltaQuilla's
# conditions) on the hub, on each user's new mail.
#
#   mailhub-rules serve              watch every user's INBOX (the store runs this)
#   mailhub-rules export             write the filters for the desktop's Thunderbird once (serve does it)
#   mailhub-rules check FILE         what a msgFilterRules.dat holds, and what cannot run here
#   mailhub-rules test USER [MAILBOX] [--limit N] [--all]
#                                    which filter each message would hit; nothing is changed
#   mailhub-rules apply USER [MAILBOX] [--limit N]
#                                    run the filters on mail already there (as Thunderbird's
#                                    Run Filters on Folder)
#   mailhub-rules rerun [USER...]    run the filters again on unread and To Do INBOX mail
#                                    now (serve does it every MAILHUB_RULES_RERUN seconds)
#
# A user's filters are /etc/mailhub/rules/USER.dat (SITE/rules/USER.dat), in
# Thunderbird's own format (msgFilterRules.dat): edited in Thunderbird, with
# FiltaQuilla if wanted, and copied here by the admin UI (Rules). They run as
# Thunderbird runs incoming-mail filters: in order, every enabled filter for
# incoming mail whose conditions match does its actions; Move to folder and
# Delete come last and end the filtering of that message, as does Stop
# execution. Folder URIs (imap://user@host/Some/Folder) name the folder of the
# same path in the user's mailbox here, made if missing.
#
# Conditions: Thunderbird's subject, from, to, cc, bcc, to or cc, all
# addresses, body, size, date, age in days, status, tag, junk status, has
# attachment status and custom headers; FiltaQuilla's subjectRegex,
# headerRegex, bodyRegex, subjectBodyRegex, attachmentRegex, folderName and
# searchBcc. Actions: Move/Copy to folder, Delete, Mark read/unread/flagged,
# AddTag, JunkScore, Stop execution; FiltaQuilla's removeTag, removeStar,
# markUnread, markReplied, copyAsRead. A filter with anything else
# (Thunderbird's own Reply and Forward, JavaScript) is listed by `check`, and a condition
# that cannot run here never matches. A filter that adds the tag Agent or
# Agent-draft hands the message to the agent (see "the agent" below).
#
# Part of pod-mail, GPLv3 (see LICENSE). The FiltaQuilla conditions follow
# FiltaQuilla (GPLv3, github.com/RealRaven2000/FiltaQuilla).
import argparse
import datetime
import difflib
import email
import email.header
import email.policy
import email.utils
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import secrets
import time
import urllib.parse
import zoneinfo

RULES_DIR = os.environ.get("MAILHUB_RULES_DIR", "/etc/mailhub/rules")
USERS_FILE = os.environ.get("MAILHUB_USERS", "/etc/mailhub/users")
MAIL_ROOT = os.environ.get("MAILHUB_MAIL_ROOT", "/srv/mail")
DOVEADM = os.environ.get("MAILHUB_DOVEADM", "doveadm")
POLL = float(os.environ.get("MAILHUB_RULES_POLL", "2"))

SPOOL = os.environ.get("MAILHUB_SPOOL", "/var/spool/mailhub")
AGENT_DIR = os.environ.get("MAILHUB_AGENT_DIR", "/etc/mailhub/agent")
# A filter that adds the tag Agent hands the message to the agent, which may
# send its reply; Agent-draft keeps the reply for approval (admin UI: Agent).
AGENT_TAGS = {"agent": "send", "agent-draft": "draft", "agent-sort": "sort"}
# Agent-sort: Claude files, tags and (with job tracking) records the message, and
# never replies; it also takes the mail Agent / Agent-draft may not answer
# (bulk mail, job alerts, no-reply senders) when a filter adds both.
AGENT_RANK = {"sort": 0, "send": 1, "draft": 2}


def agent_mode_with(cur, new):
    """The agent mode once a filter adds the tag for mode new: "send", "draft",
    "sort", or "send+sort" / "draft+sort" (answer when possible, else sort)."""
    base, _, srt = (cur or "").partition("+")
    sort = srt == "sort" or base == "sort" or new == "sort"
    if new != "sort":
        base = new if base in ("", "sort") or AGENT_RANK[new] > AGENT_RANK[base] else base
    elif base in ("", "sort"):
        base = ""
    if not base:
        return "sort"
    return base + ("+sort" if sort else "")
# A filter that adds the tag Expand has the desktop open the message's link
# (LinkedIn) and put what the page shows at the top of the message.
EXPAND_TAG = "expand"

FQ = "filtaquilla@mesquilla.com#"
INCOMING = 0x1 | 0x20          # Thunderbird filter types: Inbox, PostPlugin (after junk classification)


def log(*a):
    print("mailhub-rules:", *a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- the filter file

class Term:
    def __init__(self, is_and, attrib, op, value):
        self.is_and, self.attrib, self.op, self.value = is_and, attrib, op, value

    def __repr__(self):
        return f"{'AND' if self.is_and else 'OR'} ({self.attrib},{self.op},{self.value})"


class Filter:
    def __init__(self, name):
        self.name = name
        self.enabled = True
        self.type = 0
        self.actions = []          # [action, value, custom id]
        self.terms = []
        self.match_all = False
        self.problems = []

    @property
    def incoming(self):
        return bool(self.type & INCOMING)

    @property
    def key(self):
        """The filter, as remembered for a message it acted on: its name and its
        actions (given other actions, it counts as a new filter)."""
        return f"{self.name}#{hashlib.sha1(json.dumps(self.actions).encode()).hexdigest()[:8]}"


def file_values(text):
    """(key, value) pairs of a msgFilterRules.dat: key="value" lines; inside a
    value \\" is a quote, every other character is as written."""
    out, i, n = [], 0, len(text)
    while i < n:
        eq = text.find('="', i)
        if eq < 0:
            break
        key = text[i:eq].strip()
        j, val = eq + 2, []
        while j < n:
            c = text[j]
            if c == "\\" and j + 1 < n and text[j + 1] == '"':
                val.append('"')
                j += 2
                continue
            if c == '"':
                break
            val.append(c)
            j += 1
        out.append((key, "".join(val)))
        nl = text.find("\n", j)
        i = n if nl < 0 else nl + 1
    return out


def parse_condition(cond):
    """Thunderbird's nsMsgFilter::ParseCondition: AND/OR (attrib,op,value) ..."""
    if cond.strip() == "ALL":
        return [], True
    terms, pos = [], 0
    while True:
        open_paren = cond.find("(", pos)
        if open_paren < 0:
            break
        is_and = "OR" not in cond[pos:open_paren]
        in_quote, k, end = False, open_paren + 1, -1
        while k < len(cond):
            c = cond[k]
            if c == "\\" and cond[k + 1:k + 2] == '"':
                k += 2
                continue
            if c == ")" and not in_quote:
                end = k
                break
            if c == '"':
                in_quote = not in_quote
            k += 1
        if end < 0:
            raise ValueError(f"no closing parenthesis in {cond[open_paren:open_paren + 60]!r}")
        terms.append(parse_term(is_and, cond[open_paren + 1:end]))
        pos = end + 1
    return terms, False


def parse_term(is_and, s):
    """nsMsgSearchTerm::DeStreamNew: attrib,op,value (the value may hold commas)."""
    if s.startswith('"'):
        close = s.find('"', 1)
        attrib, rest = s[:close + 1], s[close + 1:]
        rest = rest[1:] if rest.startswith(",") else rest
    else:
        attrib, _, rest = s.partition(",")
    op, _, value = rest.partition(",")
    value = value.lstrip()
    if value.startswith('"'):
        value = value[1:-1] if value.endswith('"') and len(value) > 1 else value[1:]
        value = value.replace('\\"', '"')
    return Term(is_and, attrib.strip(), op.strip(), value)


def parse_filters(text):
    filters, f = [], None
    for key, val in file_values(text):
        if key == "name":
            f = Filter(val)
            filters.append(f)
        elif f is None:
            continue
        elif key == "enabled":
            f.enabled = val == "yes"
        elif key == "type":
            f.type = int(val) if val.isdigit() else 0
        elif key == "action":
            f.actions.append([val, None, None])
        elif key == "actionValue" and f.actions:
            f.actions[-1][1] = val
        elif key == "customId" and f.actions:
            f.actions[-1][2] = val
        elif key == "condition":
            try:
                f.terms, f.match_all = parse_condition(val)
            except ValueError as e:
                f.problems.append(str(e))
    for f in filters:
        for a in f.actions:
            if action_kind(a) is None:
                f.problems.append(f"action {a[2] or a[0]!r} does not run here")
        for t in f.terms:
            if not term_supported(t):
                f.problems.append(f"condition {t!r} never matches here")
            elif t.op in ("matches", "doesn't match"):
                rx = t.value.partition(":")[2] if t.attrib == FQ + "headerRegex" else t.value
                try:
                    js_regex(rx)
                except re.error as e:
                    f.problems.append(f"condition {t!r}: bad regular expression ({e})")
    return filters


# ---------------------------------------------------------------- the message

def decode(v):
    if v is None:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(str(v))))
    except Exception:
        return str(v)


class Message:
    def __init__(self, raw, flags=(), folder="INBOX"):
        self.raw = raw
        self.msg = email.message_from_bytes(raw, policy=email.policy.compat32)
        self.flags = {f.lower() for f in flags}
        self.folder = folder
        self._body = None

    def header(self, name):
        vals = self.msg.get_all(name) or []
        return ", ".join(decode(v) for v in vals)

    def addresses(self, *names):
        vals = []
        for n in names:
            vals += [str(v) for v in self.msg.get_all(n) or []]
        return [(decode(nm), addr) for nm, addr in email.utils.getaddresses(vals) if nm or addr]

    @property
    def subject(self):
        return self.header("Subject")

    @property
    def body(self):
        if self._body is None:
            parts = []
            for p in self.msg.walk():
                if p.get_content_maintype() != "text" or p.get_filename():
                    continue
                try:
                    data = p.get_payload(decode=True) or b""
                    t = data.decode(p.get_content_charset() or "utf-8", errors="replace")
                except (LookupError, AssertionError):
                    t = str(p.get_payload())
                if p.get_content_subtype() == "html":
                    t = html.unescape(re.sub(r"<[^>]*>", " ", t))
                parts.append(t)
            self._body = "\n".join(parts)
        return self._body

    def attachment_names(self):
        return [decode(p.get_filename()) for p in self.msg.walk() if p.get_filename()]

    @property
    def date(self):
        try:
            return email.utils.parsedate_to_datetime(self.msg.get("Date"))
        except (TypeError, ValueError, IndexError):
            return None


RE_PREFIX = re.compile(r"^\s*((re|aw|sv|fwd?|wg)(\[\d+\])?:\s*)+", re.I)


def strip_re(subject):
    return RE_PREFIX.sub("", subject)


# ---------------------------------------------------------------- conditions

NEGATIVE = {"doesn't contain", "isn't", "doesn't match", "isn't empty"}
POSITIVE_OF = {"doesn't contain": "contains", "isn't": "is", "doesn't match": "matches"}


def string_op(op, have, want):
    h, w = have.lower(), want.lower()
    if op == "contains":
        return w in h
    if op == "doesn't contain":
        return w not in h
    if op == "is":
        return h == w
    if op == "isn't":
        return h != w
    if op == "begins with":
        return h.startswith(w)
    if op == "ends with":
        return h.endswith(w)
    if op == "is empty":
        return h == ""
    if op == "isn't empty":
        return h != ""
    return None


def address_op(op, addrs, want):
    """As Thunderbird's MatchRfc822String: a positive test holds if it holds
    for any address (its name or its address); a negative one only if it
    holds for all of them."""
    if op in ("is empty", "isn't empty"):
        return string_op(op, ",".join(a for _, a in addrs), "")
    pos = POSITIVE_OF.get(op, op)
    hit = None
    for name, addr in addrs:
        r = string_op(pos, addr, want)
        if r is None:
            return None
        if r or (name and string_op(pos, name, want)):
            hit = True
            break
    else:
        hit = False
    return (not hit) if op in POSITIVE_OF else hit


def js_regex(value):
    """FiltaQuilla's _getRegEx: /pattern/flags (or a bare pattern),
    case-insensitive unless the flags hold c."""
    pat, flags = value, ""
    if value.startswith("/"):
        last = value.rfind("/")
        if last > 0:
            pat, flags = value[1:last], value[last + 1:]
            flags = re.sub(r"\{.*\}", "", flags)
    f = 0
    if "c" not in flags:
        f |= re.I
    if "m" in flags:
        f |= re.M
    if "s" in flags:
        f |= re.S
    pat = re.sub(r"\(\?<(?![=!])", "(?P<", pat)        # JavaScript named groups
    return re.compile(pat, f)


def regex_op(op, have, value):
    try:
        r = js_regex(value).search(have) is not None
    except re.error:
        return None
    if op == "matches":
        return r
    if op == "doesn't match":
        return not r
    return None


FQ_HEADERS = {"sender": "From", "author": "From", "recipients": "To", "cclist": "Cc", "bcclist": "Bcc"}


def fq_header(msg, value, op):
    name, sep, rx = value.partition(":")
    if not sep:
        return op != "matches"
    h = FQ_HEADERS.get(name.lower(), name)
    if msg.msg.get(h) is None:
        return op != "matches"
    return regex_op(op, msg.header(h), rx)


def number_op(op, have, want):
    try:
        w = float(want)
    except ValueError:
        return None
    if op == "is":
        return have == w
    if op == "isn't":
        return have != w
    if op in ("is greater than", "is higher than"):
        return have > w
    if op in ("is less than", "is lower than"):
        return have < w
    return None


def date_op(op, msg, want):
    d = msg.date
    try:
        w = datetime.datetime.strptime(want.strip(), "%d-%b-%Y").date()
    except ValueError:
        return None
    if d is None:
        return False
    d = d.date()
    return {"is": d == w, "isn't": d != w, "is before": d < w, "is after": d > w}.get(op)


STATUS_FLAGS = {"read": "\\seen", "replied": "\\answered", "flagged": "\\flagged", "deleted": "\\deleted"}


def eval_term(t, msg):
    a = t.attrib.lower()
    if a.startswith(FQ.lower()):
        kind = t.attrib[len(FQ):]
        if kind == "subjectRegex":
            return regex_op(t.op, strip_re(msg.subject), t.value)
        if kind == "headerRegex":
            return fq_header(msg, t.value, t.op)
        if kind == "bodyRegex":
            return regex_op(t.op, msg.body, t.value)
        if kind == "subjectBodyRegex":
            r = regex_op("matches", strip_re(msg.subject) + "\n" + msg.body, t.value)
            return r if t.op == "matches" or r is None else not r
        if kind == "attachmentRegex":
            hit = any(regex_op("matches", n, t.value) for n in msg.attachment_names())
            return hit if t.op == "matches" else not hit
        if kind == "folderName":
            return regex_op(t.op, msg.folder, t.value) if t.op in ("matches", "doesn't match") \
                else string_op(t.op, msg.folder, t.value)
        if kind == "searchBcc":
            return address_op(t.op, msg.addresses("Bcc"), t.value)
        return None
    if a.startswith('"') and a.endswith('"'):
        return string_op(t.op, msg.header(t.attrib[1:-1]), t.value)
    if a == "subject":
        return string_op(t.op, msg.subject, t.value)
    if a in ("from", "to", "cc", "bcc"):
        return address_op(t.op, msg.addresses({"from": "From", "to": "To", "cc": "Cc", "bcc": "Bcc"}[a]), t.value)
    if a == "to or cc":
        return address_op(t.op, msg.addresses("To", "Cc"), t.value)
    if a == "all addresses":
        return address_op(t.op, msg.addresses("From", "To", "Cc", "Bcc"), t.value)
    if a == "body":
        return string_op(t.op, msg.body, t.value)
    if a == "size":
        return number_op(t.op, len(msg.raw) / 1024, t.value)
    if a == "date":
        return date_op(t.op, msg, t.value)
    if a == "age in days":
        d = msg.date
        if d is None:
            return False
        now = datetime.datetime.now(d.tzinfo or datetime.timezone.utc)
        return number_op(t.op, (now - d).total_seconds() / 86400, t.value)
    if a == "status":
        v = t.value.lower()
        if v == "new":
            have = "\\recent" in msg.flags and "\\seen" not in msg.flags
        elif v in STATUS_FLAGS:
            have = STATUS_FLAGS[v] in msg.flags
        else:
            return None
        return {"is": have, "isn't": not have}.get(t.op)
    if a in ("tag", "keywords"):
        tags = " ".join(sorted(msg.flags))
        if t.op in ("contains", "is"):
            return t.value.lower() in msg.flags
        if t.op in ("doesn't contain", "isn't"):
            return t.value.lower() not in msg.flags
        return string_op(t.op, tags, t.value)
    if a == "junk status":
        junk = "$junk" in msg.flags or "junk" in msg.flags
        good = "$notjunk" in msg.flags or "nonjunk" in msg.flags
        if t.op in ("is empty", "isn't empty"):
            return (not junk and not good) == (t.op == "is empty")
        want_junk = t.value.strip() == "2"
        have = junk if want_junk else good
        return {"is": have, "isn't": not have}.get(t.op)
    if a == "has attachment status":
        have = bool(msg.attachment_names())
        want = t.value.strip().lower() in ("true", "1", "has attachments", "yes")
        return {"is": have == want, "isn't": have != want}.get(t.op)
    return None


def term_supported(t):
    probe = Message(b"Subject: x\r\nFrom: a@b\r\nDate: Mon, 21 Dec 2026 10:00:00 +0000\r\n\r\nx\r\n")
    return eval_term(t, probe) is not None


def matches(f, msg):
    """The terms combined left to right, each by its own AND/OR, as Thunderbird does."""
    if f.match_all:
        return True
    result = None
    for t in f.terms:
        r = eval_term(t, msg)
        r = bool(r) if r is not None else False
        result = r if result is None else (result and r) if t.is_and else (result or r)
    return bool(result)


# ---------------------------------------------------------------- actions

def action_kind(a):
    name, _, custom = a
    if name == "Custom" or (name.startswith(FQ) and not custom):
        custom = custom or name
    if custom:
        return {FQ + "removeTag": "untag", FQ + "removeStar": "unflag", FQ + "markUnread": "unread",
                FQ + "markReplied": "replied", FQ + "copyAsRead": "copy-read"}.get(custom)
    return {"Move to folder": "move", "Copy to folder": "copy", "Delete": "delete", "Mark read": "read",
            "Mark unread": "unread", "Mark flagged": "flag", "AddTag": "tag", "JunkScore": "junk",
            "Stop execution": "stop"}.get(name)


def folder_of(uri):
    """imap://user@host/Some/Folder -> Some/Folder (as named in the user's mailbox here)."""
    if not uri:
        return None
    u = urllib.parse.urlsplit(uri)
    path = urllib.parse.unquote(u.path.lstrip("/")) if u.scheme else uri
    head, sep, rest = path.partition("/")
    if head.upper() == "INBOX":                # Thunderbird's local folders call it Inbox
        path = "INBOX" + sep + rest
    return path or None


class Plan:
    """What the filters decided for one message."""

    def __init__(self):
        self.hits = []             # filter names
        self.keys = []             # their Filter.key
        self.passed = []           # filters that matched but had acted on the message before
        self.add, self.remove = set(), set()
        self.copies = []           # (folder, extra flags)
        self.move = None
        self.skipped = []          # actions that do not run here
        self.agent = None          # "send", "draft", "sort" or "send+sort"/"draft+sort" (agent_mode_with)
        self.expand = False        # the Expand tag was added

    def __bool__(self):
        return bool(self.hits)

    def describe(self):
        out = []
        if self.add:
            out.append("flags +" + " +".join(sorted(self.add)))
        if self.remove:
            out.append("flags -" + " -".join(sorted(self.remove)))
        out += [f"copy to {c}" + (" (read)" if fl else "") for c, fl in self.copies]
        if self.move:
            out.append(f"move to {self.move}")
        out += [f"not run here: {s}" for s in self.skipped]
        if self.agent:
            out.append("to the agent" + (" (draft)" if self.agent == "draft" else ""))
        if self.expand:
            out.append("to be expanded")
        return "; ".join(out) or "nothing"


ORDER = {"move": 2, "delete": 2}


def ends_filtering(f):
    return any(action_kind(a) in ("stop", "delete") or (action_kind(a) == "move" and folder_of(a[1]))
               for a in f.actions)


def plan(filters, msg, done=()):
    """done: the keys of filters that acted on this message before (when the
    filters run again): they do nothing now, but still end the filtering
    where they would."""
    p = Plan()
    for f in filters:
        if not f.enabled or not f.incoming or not matches(f, msg):
            continue
        if f.key in done:
            p.passed.append(f.name)
            if ends_filtering(f):
                break
            continue
        p.hits.append(f.name)
        p.keys.append(f.key)
        stop = False
        # as Thunderbird: Move and Delete after the other actions
        for a in sorted(f.actions, key=lambda a: ORDER.get(action_kind(a), 0)):
            kind, value = action_kind(a), a[1]
            if kind is None:
                p.skipped.append(f"{f.name}: {a[2] or a[0]}")
            elif kind == "read":
                p.add.add("\\Seen"); p.remove.discard("\\Seen")
            elif kind == "unread":
                p.remove.add("\\Seen"); p.add.discard("\\Seen")
            elif kind == "flag":
                p.add.add("\\Flagged")
            elif kind == "unflag":
                p.remove.add("\\Flagged"); p.add.discard("\\Flagged")
            elif kind == "replied":
                p.add.add("\\Answered")
            elif kind == "tag" and value:
                p.add.add(value)
                mode = AGENT_TAGS.get(value.lower())
                if mode:
                    p.agent = agent_mode_with(p.agent, mode)
                if value.lower() == EXPAND_TAG:
                    p.expand = True
            elif kind == "untag" and value:
                p.remove.add(value); p.add.discard(value)
            elif kind == "junk":
                yes, no = ("$Junk", "$NotJunk") if (value or "").strip() not in ("0", "") else ("$NotJunk", "$Junk")
                p.add.add(yes); p.add.discard(no)
                p.remove.add(no); p.remove.discard(yes)
            elif kind in ("copy", "copy-read"):
                folder = folder_of(value)
                if folder:
                    p.copies.append((folder, kind == "copy-read"))
            elif kind == "move":
                p.move = folder_of(value)
                stop = bool(p.move)
            elif kind == "delete":
                p.move, stop = "Trash", True
            elif kind == "stop":
                stop = True
        if stop:
            break
    return p


# ---------------------------------------------------------------- the store

def doveadm(*args, check=True):
    r = subprocess.run([DOVEADM, *args], capture_output=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"doveadm {' '.join(args[:3])}: {r.stderr.decode(errors='replace').strip()}")
    return r


def users():
    try:
        with open(USERS_FILE, encoding="utf-8") as f:
            return [l.split(":", 1)[0] for l in f if l.strip() and not l.startswith("#") and ":" in l]
    except FileNotFoundError:
        return []


def fetch(user, mailbox, uid):
    out = doveadm("fetch", "-u", user, "text", "mailbox", mailbox, "uid", str(uid)).stdout
    return out[len(b"text:\n"):] if out.startswith(b"text:\n") else out


def flags_of(user, mailbox, uid):
    out = doveadm("fetch", "-u", user, "flags", "mailbox", mailbox, "uid", str(uid)).stdout.decode(errors="replace")
    m = re.search(r"^flags:\s*(.*)$", out, re.M)
    return m.group(1).split() if m else []


def uids(user, mailbox, first=1):
    out = doveadm("search", "-u", user, "mailbox", mailbox, "uid", f"{first}:*", check=False).stdout.decode()
    found = sorted({int(l.split()[1]) for l in out.splitlines() if len(l.split()) == 2 and l.split()[1].isdigit()})
    return [u for u in found if u >= first]


def status(user, mailbox="INBOX"):
    out = doveadm("mailbox", "status", "-u", user, "uidvalidity uidnext", mailbox).stdout.decode()
    return {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", out)}


def ensure_folder(user, folder):
    doveadm("mailbox", "create", "-s", "-u", user, folder, check=False)


def carry_out(user, mailbox, uid, p):
    where = mailbox
    if p.add:
        doveadm("flags", "add", "-u", user, " ".join(sorted(p.add)), "mailbox", mailbox, "uid", str(uid))
    if p.remove:
        doveadm("flags", "remove", "-u", user, " ".join(sorted(p.remove)), "mailbox", mailbox, "uid", str(uid))
    for folder, read in p.copies:
        if folder == mailbox:
            continue
        ensure_folder(user, folder)
        if read:
            doveadm("flags", "add", "-u", user, "\\Seen", "mailbox", mailbox, "uid", str(uid))
        doveadm("copy", "-u", user, folder, "mailbox", mailbox, "uid", str(uid))
        if read and "\\Seen" not in p.add:
            doveadm("flags", "remove", "-u", user, "\\Seen", "mailbox", mailbox, "uid", str(uid))
    if p.move and p.move != mailbox:
        ensure_folder(user, p.move)
        doveadm("move", "-u", user, p.move, "mailbox", mailbox, "uid", str(uid))
        where = p.move
    return where


# ---------------------------------------------------------------- the agent
#
# A message one of the user's filters tags Agent (or Agent-draft) goes to the
# agent. First the agent's own rules (RULES_DIR/USER.agent.json, which the
# agent adds as kinds of mail recur, and the admin UI lists): the first that
# matches decides (no reply, file it, or a fixed reply) and the model is not
# asked. Otherwise, unless the message must not be answered (below), it is
# queued for the desktop (SPOOL/agent/queue/), where mailhub-agent asks
# Claude (Claude Code, signed in with the owner's subscription) and puts the
# decision in SPOOL/agent/result/. A reply goes to SPOOL/send/ (Thunderbird
# sends it, mailhub-tbsend) with Agent, or to SPOOL/drafts/ with Agent-draft
# or when Claude thinks it needs the owner, for approval in the admin UI.
# Never answered: old mail (X-Mailhub-Backfill), lists and bulk mail, other
# automatic mail, bounces, no-reply addresses, the user's own addresses, a
# sender answered in the last day, and anything past the hourly limit.
# The agent is set up per user in the admin UI (AGENT_DIR/USER.json).

SENDER_GAP = 86400
PENDING_MAX = 86400
# (also as a part: messages-noreply, info-noreply.x)
NOREPLY = re.compile(r"^(.*[+._-])?(no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer-daemon|postmaster|bounces?|"
                     r"notifications?|alerts?)([+._-].*)?$", re.I)
RULE_FIELDS = {"from": "from", "to": "to or cc", "subject": "subject", "body": "body", "list-id": '"List-Id"'}
RULE_OPS = ("contains", "is", "begins with", "ends with")
RULE_ACTIONS = ("no reply", "file", "canned reply")
MAX_AGENT_RULES = 200
TAG_OK = re.compile(r"^[A-Za-z0-9_$-]{1,40}$")


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def spool(*p):
    return os.path.join(SPOOL, *p)


def write_json(path, obj, mode=0o666):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def agent_config(user):
    """The user's agent settings (admin UI: Agent), or None when not set up."""
    c = read_json(os.path.join(AGENT_DIR, f"{user}.json"))
    if not isinstance(c, dict) or not c.get("enabled", True):
        return None
    c.setdefault("instructions", "")
    c.setdefault("addresses", [])
    c.setdefault("hourly_limit", 20)
    c.setdefault("model", "opus")
    c.setdefault("approvers", [])
    c.setdefault("timezone", "UTC")
    return c


def agent_rules_path(user):
    return os.path.join(RULES_DIR, f"{user}.agent.json")


def load_agent_rules(user):
    r = read_json(agent_rules_path(user), {})
    return r.get("rules", []) if isinstance(r, dict) else []


def save_agent_rules(user, rules):
    write_json(agent_rules_path(user), {"rules": rules}, 0o644)


def agent_state_path(user):
    return os.path.join(MAIL_ROOT, user, ".mailhub-agent.json")


def load_agent_state(user):
    st = read_json(agent_state_path(user), {})
    st = st if isinstance(st, dict) else {}
    st.setdefault("replied", {})
    st.setdefault("recent", [])
    st.setdefault("pending", {})
    return st


def save_agent_state(user, st):
    t = time.time()
    st["replied"] = {a: w for a, w in st["replied"].items() if t - w < SENDER_GAP}
    st["recent"] = [w for w in st["recent"] if t - w < 3600]
    write_json(agent_state_path(user), st, 0o600)


def rule_filter(r):
    f = Filter(r.get("name", "agent rule"))
    f.type = INCOMING
    all_ = r.get("match", "all") != "any"
    f.terms = [Term(all_, RULE_FIELDS[c["field"]], c["op"], c["value"]) for c in r.get("conditions", [])]
    return f


def valid_folder(name):
    if not isinstance(name, str):
        return None
    name = name.strip().strip("/")
    if not name or len(name) > 200 or any(ord(c) < 32 for c in name) \
            or any(part in ("", ".", "..") for part in name.split("/")):
        return None
    return name


def check_rule(r, existing):
    """The rule cleaned up, or raise ValueError saying what is wrong with it."""
    if not isinstance(r, dict):
        raise ValueError("not a rule")
    name = one_line(str(r.get("name") or ""), 80)
    if not name:
        raise ValueError("the rule has no name")
    conds = r.get("conditions")
    if not isinstance(conds, list) or not 1 <= len(conds) <= 5:
        raise ValueError("a rule needs 1 to 5 conditions")
    clean = []
    for c in conds:
        if not isinstance(c, dict) or c.get("field") not in RULE_FIELDS or c.get("op") not in RULE_OPS:
            raise ValueError(f"condition {c!r}: field must be one of {', '.join(RULE_FIELDS)}, op one of {', '.join(RULE_OPS)}")
        v = str(c.get("value") or "").strip()
        if len(v) < 3 or len(v) > 200:
            raise ValueError(f"condition {c['field']} {c['op']} {v!r}: the value must be 3 to 200 characters")
        clean.append({"field": c["field"], "op": c["op"], "value": v})
    action = r.get("action")
    if action not in RULE_ACTIONS:
        raise ValueError(f"action must be one of {', '.join(RULE_ACTIONS)}")
    out = {"name": name, "match": "any" if r.get("match") == "any" else "all", "conditions": clean, "action": action}
    if action == "file":
        folder = valid_folder(r.get("folder"))
        if not folder:
            raise ValueError("a file rule needs a folder")
        out["folder"] = folder
    if action == "canned reply":
        text = str(r.get("reply_text") or "").strip()
        if not text or len(text) > 5000:
            raise ValueError("a canned reply needs its text (up to 5000 characters)")
        out["reply_text"] = text
    if len(existing) >= MAX_AGENT_RULES:
        raise ValueError(f"there are {MAX_AGENT_RULES} agent rules already")
    key = (out["match"], sorted(json.dumps(c, sort_keys=True) for c in clean))
    for e in existing:
        if (e.get("match", "all"), sorted(json.dumps(c, sort_keys=True) for c in e.get("conditions", []))) == key:
            raise ValueError(f"rule {e.get('name')!r} has the same conditions")
    return out


def reply_address(msg):
    for h in ("Reply-To", "From"):
        for _, addr in msg.addresses(h):
            if "@" in addr:
                return addr.strip()
    return None


def why_not_answer(msg, cfg, st):
    """Why this message must not be answered, or None."""
    if msg.header("X-Mailhub-Backfill").strip().lower() == "yes":
        return "old mail (fetched as history)"
    if msg.header("X-Mailhub-Agent"):
        return "sent by the agent itself"
    auto = msg.header("Auto-Submitted").strip().lower()
    if auto and auto != "no":
        return f"automatic mail (Auto-Submitted: {auto})"
    if msg.header("Precedence").strip().lower() in ("bulk", "list", "junk", "auto_reply"):
        return f"bulk mail (Precedence: {msg.header('Precedence').strip()})"
    if msg.header("List-Id") or msg.header("List-Unsubscribe") or msg.header("List-Post"):
        return "mailing-list or bulk mail"
    if re.search(r"\b(all|oof|autoreply)\b", msg.header("X-Auto-Response-Suppress"), re.I):
        return "the sender asks for no automatic replies"
    if msg.header("Return-Path").strip() == "<>":
        return "a bounce"
    to = reply_address(msg)
    if not to:
        return "no address to reply to"
    if NOREPLY.match(to.split("@")[0]):
        return f"a no-reply address ({to})"
    own = {a.lower() for a in cfg.get("addresses", [])}
    if to.lower() in own:
        return f"the user's own address ({to})"
    t = time.time()
    if t - st["replied"].get(to.lower(), 0) < SENDER_GAP:
        return f"{to} was answered in the last day"
    if len([w for w in st["recent"] if t - w < 3600]) >= int(cfg.get("hourly_limit") or 20):
        return f"the hourly limit ({cfg.get('hourly_limit')}) is reached"
    return None


def re_subject(subject):
    s = one_line(subject or "", 200)
    return s if RE_PREFIX.match(s) else f"Re: {s}"


def queue_reply(user, msg, body, mode, why, job_id, st):
    """Put a reply in the send queue (mode send) or with the drafts."""
    to = reply_address(msg)
    own = {a.lower() for a in (agent_config(user) or {}).get("addresses", [])}
    sent_to = next((a for _, a in msg.addresses("To", "Cc") if a.lower() in own), None)
    rec = {"id": job_id, "user": user, "to": [to], "subject": re_subject(msg.subject), "body": body,
           "reply_to": msg.header("Message-ID").strip() or None, "created": now_iso(), "reason": why,
           "original": {"from": msg.header("From"), "subject": msg.subject, "date": msg.header("Date")}}
    if sent_to:
        rec["from"] = sent_to              # the address the sender wrote to (one of the user's own)
    st["replied"][to.lower()] = time.time()
    st["recent"].append(time.time())
    if mode == "send":
        write_json(spool("send", f"{job_id}.json"), rec)
        return f"reply to {to} sent to Thunderbird"
    write_json(spool("drafts", f"{job_id}.json"), rec)
    return f"reply to {to} waits for approval"


def find_uid(user, mailbox, message_id):
    if not message_id:
        return None
    out = doveadm("search", "-u", user, "mailbox", mailbox, "header", "Message-ID", message_id,
                  check=False).stdout.decode(errors="replace")
    found = [int(l.split()[1]) for l in out.splitlines() if len(l.split()) == 2 and l.split()[1].isdigit()]
    return found[-1] if found else None


def file_message(user, mailbox, uid, folder):
    if not uid or folder == mailbox:
        return mailbox
    ensure_folder(user, folder)
    doveadm("move", "-u", user, folder, "mailbox", mailbox, "uid", str(uid))
    return folder


def mailbox_names(user):
    out = doveadm("mailbox", "list", "-u", user, check=False).stdout.decode(errors="replace")
    return [l.strip() for l in out.splitlines() if l.strip()][:300]


def rule_summary(r):
    conds = f" {'or' if r.get('match') == 'any' else 'and'} ".join(
        f"{c['field']} {c['op']} {c['value']!r}" for c in r.get("conditions", []))
    what = r.get("action")
    if what == "file":
        what = f"file in {r.get('folder')}"
    return f"{r.get('name')}: if {conds} -> {what}"


def new_job_id(user, uid):
    return f"{user}-{uid or 'x'}-{time.time_ns() // 1000}"


SORT_ONLY = "sorting only (Agent-sort)"
SORT_HOURLY = 60

# ---------------------------------------------------------------- job offers
#
# With "Track job offers" (the user's agent settings: jobs), Claude is shown the
# jobs offered so far and says, for a message about one job, what it is (title,
# end client, location, rate, the client's job id...) and whether it is one
# already known (same_as): the same job often comes from several agencies with
# no rate and no job id. The register is AGENT_DIR/USER.jobs.json; the admin UI
# (Agent, Jobs) lists it.

JOB_FIELDS = ("title", "client", "location", "work_mode", "duration", "kind", "rate", "job_id")
JOBS_SHOWN = 150
JOBS_KEPT = 3000


def jobs_path(user):
    return os.path.join(AGENT_DIR, f"{user}.jobs.json")


def load_jobs(user):
    reg = read_json(jobs_path(user), {}) or {}
    reg.setdefault("jobs", [])
    reg.setdefault("next", len(reg["jobs"]) + 1)
    return reg


def jobs_summary(user):
    """The jobs known, most recent first, for Claude to tell a job it has seen."""
    out = []
    for j in sorted(load_jobs(user)["jobs"], key=lambda x: x.get("last", ""), reverse=True)[:JOBS_SHOWN]:
        e = {k: j[k] for k in JOB_FIELDS if j.get(k)}
        e["id"] = j["id"]
        e["agencies"] = sorted({s.get("agency") or s.get("from", "") for s in j.get("sources", [])})[:8]
        e["first_seen"] = j.get("first", "")[:10]
        out.append(e)
    return out


def job_missing(j):
    return [label for k, label in (("rate", "rate"), ("job_id", "job id"), ("client", "end client")) if not j.get(k)]


def record_job(user, msg, j):
    """Put the job a message is about in the register: a line for the log, or None."""
    if not isinstance(j, dict):
        return None
    def s(k, n=200):
        v = j.get(k)
        return one_line(str(v), n) if isinstance(v, (str, int, float)) and str(v).strip() else ""
    fields = {k: s(k) for k in JOB_FIELDS}
    if not fields["title"]:
        return None
    src = {"when": now_iso(), "date": msg.header("Date"), "from": one_line(msg.header("From"), 200),
           "subject": one_line(msg.subject, 200), "message_id": msg.header("Message-ID").strip(),
           "agency": s("agency"), "recruiter": s("recruiter"), "rate": fields["rate"], "job_id": fields["job_id"]}
    reg = load_jobs(user)
    jobs = reg["jobs"]
    same = s("same_as", 40)
    hit = next((x for x in jobs if x.get("id") == same), None) if same else None
    if hit:
        if src["message_id"] and any(x.get("message_id") == src["message_id"] for x in hit.get("sources", [])):
            return f"job {hit['id']}: already recorded from this message"
        hit.setdefault("sources", []).append(src)
        for k, v in fields.items():
            if v and not hit.get(k):
                hit[k] = v
        hit["last"] = now_iso()
        j2 = hit
        line = f"job {hit['id']} again ({len(hit['sources'])} offers of it)"
    else:
        j2 = dict({k: v for k, v in fields.items() if v}, id=f"J{reg['next']}", first=now_iso(), last=now_iso(),
                  sources=[src])
        if isinstance(j.get("relocation"), bool):
            j2["relocation"] = j["relocation"]
        reg["next"] += 1
        jobs.append(j2)
        line = f"job {j2['id']}: new"
    if isinstance(j.get("relocation"), bool):
        j2["relocation"] = j["relocation"]
    if len(jobs) > JOBS_KEPT:
        jobs.sort(key=lambda x: x.get("last", ""))
        del jobs[:len(jobs) - JOBS_KEPT]
    write_json(jobs_path(user), reg, 0o644)
    miss = job_missing(j2)
    return line + (f"; missing: {', '.join(miss)}" if miss else "; rate, job id and end client given")


def agent_after_expanding(user, pend, res, mailbox, uid):
    """Ask the agent about a message once it is expanded (res: what was found), or
    about the message as it came when it could not be."""
    try:
        if res:
            return agent_step(user, mailbox, uid, Message(fetch(user, mailbox, uid)), pend["agent"], site=res)
        mailbox, uid = locate(user, pend["message_id"], pend.get("mailbox"))
        if not uid:
            return "agent: the message is gone"
        return agent_step(user, mailbox, uid, Message(fetch(user, mailbox, uid)), pend["agent"])
    except RuntimeError as e:
        return f"agent: error: {e}"


# Reasons not to answer that hold for site actions too
HARD_NO = ("old mail", "sent by the agent itself", "the hourly limit")


def site_actions_of(res):
    """What the agent may do on the site the message was expanded from: [{action, label, url}]."""
    out, seen = [], set()
    for sec in (res or {}).get("sections") or []:
        url = sec.get("url", "")
        for a in sec.get("actions") or []:
            if isinstance(a, dict) and isinstance(a.get("action"), str) and url.startswith(("https://", "http://")) \
                    and (a["action"], url) not in seen:
                seen.add((a["action"], url))
                out.append({"action": a["action"], "label": str(a.get("label", ""))[:80], "url": url})
    return out[:10]


def agent_step(user, mailbox, uid, msg, mode, site=None):
    """The agent's part for a message the filters tagged Agent: a line for the log.
    site: what the message was expanded from (the agent may then act on the site)."""
    cfg = agent_config(user)
    if not cfg:
        return "agent: not set up for this user (admin UI: Agent)"
    base, _, srt = (mode or "").partition("+")
    sortable = srt == "sort" or base == "sort"
    st = load_agent_state(user)
    t = time.time()
    st["sorted"] = [w for w in st.get("sorted", []) if t - w < 3600]
    if base == "sort":
        why_sort = SORT_ONLY
    else:
        why_sort = None
        early = why_not_answer(msg, cfg, st)
        if early and sortable and not early.startswith(("sent by the agent itself",)):
            # mail the agent may not answer, sorted instead
            base, why_sort = "sort", f"{SORT_ONLY}: {early}"
    mode = base
    if mode == "sort":
        if msg.header("X-Mailhub-Agent"):
            return "agent: not sorted (sent by the agent itself)"
        if len(st["sorted"]) >= int(cfg.get("sort_hourly_limit") or SORT_HOURLY):
            return f"agent: not sorted (the sorting limit, {cfg.get('sort_hourly_limit') or SORT_HOURLY} an hour, is reached)"
    message_id = msg.header("Message-ID").strip()
    if uid is None:
        uid = find_uid(user, mailbox, message_id)
    rules = load_agent_rules(user)
    for r in rules:
        try:
            hit = matches(rule_filter(r), msg)
        except (KeyError, TypeError):
            continue
        if not hit:
            continue
        r["hits"] = r.get("hits", 0) + 1
        r["last_hit"] = now_iso()
        save_agent_rules(user, rules)
        name = r.get("name")
        if r.get("action") == "no reply":
            return f"agent rule {name!r}: left for the user"
        if r.get("action") == "file":
            where = file_message(user, mailbox, uid, r.get("folder"))
            return f"agent rule {name!r}: filed in {where}"
        why = why_sort or why_not_answer(msg, cfg, st)
        if why:
            return f"agent rule {name!r}: not answered ({why})"
        what = queue_reply(user, msg, r.get("reply_text", ""), mode, f"agent rule {name!r}",
                           new_job_id(user, uid), st)
        save_agent_state(user, st)
        return f"agent rule {name!r}: {what}"
    why = why_sort or why_not_answer(msg, cfg, st)
    acts = site_actions_of(site) if mode != "sort" else []
    if why and not why_sort and (not acts or why.startswith(HARD_NO)):
        return f"agent: not answered ({why})"
    job_id = new_job_id(user, uid)
    job = {"id": job_id, "user": user, "mode": mode, "model": cfg.get("model"),
           "instructions": cfg.get("instructions", ""), "created": now_iso(),
           "rules": [rule_summary(r) for r in rules], "folders": mailbox_names(user),
           "reply_address": None if why else reply_address(msg)}
    if acts:
        job["site"] = {"name": site.get("site"), "label": site.get("label") or site.get("site"), "actions": acts}
    if why:
        job["no_email_reply"] = why
    if cfg.get("jobs"):
        job["jobs"] = jobs_summary(user)
    os.makedirs(spool("agent", "queue"), exist_ok=True)
    eml = spool("agent", "queue", f"{job_id}.eml")
    with open(eml + ".tmp", "wb") as f:
        f.write(msg.raw)
    os.chmod(eml + ".tmp", 0o644)
    os.replace(eml + ".tmp", eml)
    write_json(spool("agent", "queue", f"{job_id}.json"), job)
    st["pending"][job_id] = {"mailbox": mailbox, "uid": uid, "message_id": message_id, "mode": mode,
                             "when": time.time()}
    if acts:
        st["pending"][job_id].update(site=site.get("site"), site_actions=acts)
    if why:
        st["pending"][job_id]["no_email_reply"] = why
    # counted now, so a burst of mail cannot queue past the limits
    if why_sort:
        st["sorted"].append(time.time())
    else:
        if not why:
            st["replied"][reply_address(msg).lower()] = time.time()
        st["recent"].append(time.time())
    save_agent_state(user, st)
    if why_sort:
        return "agent: asked Claude to sort it (no reply)"
    return ("agent: asked Claude" + (f" (may act on {site.get('site')})" if acts else "")
            + (" (it waits for approval)" if mode == "draft" else ""))


def agent_result(user, res, st):
    """Carry out what came back from the desktop for one job: a line for the log."""
    job_id = res.get("id")
    pend = st["pending"].pop(job_id, None)
    if not pend:
        return None
    if pend.get("approval"):
        return approval_result(user, res, pend)
    mailbox, mode = pend["mailbox"], pend["mode"]
    uid = find_uid(user, mailbox, pend.get("message_id")) or pend.get("uid")
    try:
        msg = Message(fetch(user, mailbox, uid)) if uid else None
    except RuntimeError:
        msg = None
    if msg is None or (pend.get("message_id") and msg.header("Message-ID").strip() != pend["message_id"]):
        return f"agent: {job_id}: the message is no longer in {mailbox}; nothing done"
    subj = one_line(msg.subject)
    if not res.get("ok"):
        return f"agent: {subj!r}: Claude was not asked or did not answer: {one_line(str(res.get('error')), 200)}"
    d = res.get("decision") if isinstance(res.get("decision"), dict) else {}
    reason = one_line(str(d.get("reason") or ""), 200)
    out = []
    action = d.get("action")
    body = str(d.get("reply") or "").strip()
    if pend.get("no_email_reply"):
        if action in ("reply", "draft") and body:
            out.append(f"no email reply ({pend['no_email_reply']})")
    elif action in ("reply", "draft") and body and len(body) <= 20000:
        cfg = agent_config(user) or {"addresses": [], "hourly_limit": 20}
        # the limits were counted when the job was queued
        to = reply_address(msg)
        st2 = {"replied": {}, "recent": [], "pending": {}}
        why = why_not_answer(msg, cfg, st2)
        if why:
            out.append(f"not answered ({why})")
        else:
            send_mode = "send" if action == "reply" and mode == "send" else "draft"
            out.append(queue_reply(user, msg, body, send_mode, reason, job_id, st2))
            st["replied"][to.lower()] = time.time()
    elif action in ("reply", "draft"):
        out.append("no usable reply text")
    else:
        out.append("no reply")
    if d.get("site_actions"):
        out += queue_site_actions(user, msg, pend, d["site_actions"],
                                  "send" if mode == "send" and action != "draft" else "draft", reason, job_id)
    tags = [t for t in (d.get("tags") or []) if isinstance(t, str) and TAG_OK.match(t)][:5]
    tags = [t for t in tags if t.lower() not in AGENT_TAGS]
    if tags:
        doveadm("flags", "add", "-u", user, " ".join(tags), "mailbox", mailbox, "uid", str(uid))
        out.append("tagged " + ", ".join(tags))
    if d.get("job") and (agent_config(user) or {}).get("jobs"):
        line = record_job(user, msg, d["job"])
        if line:
            out.append(line)
    folder = valid_folder(d.get("file_to")) if d.get("file_to") else None
    if folder and folder != mailbox:
        file_message(user, mailbox, uid, folder)
        out.append(f"filed in {folder}")
    if d.get("new_rule"):
        rules = load_agent_rules(user)
        try:
            r = check_rule(d["new_rule"], rules)
            r.update({"created": now_iso(), "from_message": subj, "hits": 0})
            rules.append(r)
            save_agent_rules(user, rules)
            out.append(f"new rule {r['name']!r}")
        except ValueError as e:
            out.append(f"rule not added ({e})")
    return f"agent: {subj!r}: " + "; ".join(out) + (f" — {reason}" if reason else "")


SITE_TEXT_MAX = 3000
MAX_SITE_ACTIONS = 3


def queue_site_actions(user, msg, pend, wanted, mode, why, job_id):
    """The agent's site actions: queued for the desktop (mode send) or held for
    approval in the drafts; lines for the log."""
    allowed = {(a["action"], a["url"]): a for a in pend.get("site_actions") or []}
    out, n = [], 0
    for w in wanted if isinstance(wanted, list) else []:
        if not isinstance(w, dict):
            continue
        key = (str(w.get("action")), str(w.get("url")))
        text = str(w.get("text") or "").strip()
        if key not in allowed:
            out.append(f"not done: {key[0]} on {key[1][:100]} was not one of those offered")
            continue
        if not text or len(text) > SITE_TEXT_MAX:
            out.append(f"not done: {key[0]}: the text is empty or too long")
            continue
        if n >= MAX_SITE_ACTIONS:
            out.append(f"not done: more than {MAX_SITE_ACTIONS} site actions")
            break
        n += 1
        a = allowed[key]
        rec = {"id": f"{job_id}-a{n}", "job": job_id, "kind": "site", "user": user, "site": pend.get("site"),
               "action": key[0], "label": a.get("label"), "url": key[1], "text": text, "reason": why,
               "created": now_iso(), "created_t": time.time(),
               "original": {"from": msg.header("From"), "subject": msg.subject, "date": msg.header("Date")}}
        if mode == "send":
            write_json(spool("act", "queue", f"{rec['id']}.json"), rec)
            out.append(f"{a.get('label') or key[0]} ({key[1]}) sent to the desktop")
        else:
            write_json(spool("drafts", f"{rec['id']}.json"), rec)
            out.append(f"{a.get('label') or key[0]} ({key[1]}) waits for approval")
    return out


def act_results():
    """Log what the desktop did with the site actions (SPOOL/act/result/)."""
    rdir = spool("act", "result")
    if not os.path.isdir(rdir):
        return
    known = set(users())
    for n in sorted(os.listdir(rdir)):
        if not n.endswith(".json"):
            continue
        path = os.path.join(rdir, n)
        res = read_json(path, {})
        user = res.get("user") if isinstance(res, dict) else None
        if user in known:
            what = f"{res.get('site')} {res.get('action')} on {str(res.get('url'))[:150]}"
            if res.get("posted"):
                line = f"agent: {what}: posted" + ("" if res.get("seen") else " (but not seen on the page afterwards)")
            else:
                line = f"agent: {what}: not done: {one_line(str(res.get('error')), 200)}"
            write_status(user, line)
            log(f"{user}: {line}")
        os.unlink(path)


def agent_results():
    """Take in the desktop's answers (SPOOL/agent/result/) and forget jobs
    nobody answered within a day."""
    rdir = spool("agent", "result")
    try:
        names = sorted(n for n in os.listdir(rdir) if n.endswith(".json"))
    except FileNotFoundError:
        names = []
    by_user = {}
    for n in names:
        res = read_json(os.path.join(rdir, n), {})
        user = str(res.get("id", "")).rsplit("-", 2)[0] if isinstance(res, dict) else ""
        by_user.setdefault(user, []).append((n, res))
    for user in users():
        sp = agent_state_path(user)
        if not os.path.exists(sp) and user not in by_user:
            continue
        st = load_agent_state(user)
        changed = False
        for n, res in by_user.get(user, []):
            try:
                line = agent_result(user, res, st)
            except RuntimeError as e:
                line = f"agent: {res.get('id')}: error: {e}"
            if line:
                log(f"{user}: {line}")
                write_status(user, line)
            os.unlink(os.path.join(rdir, n))
            changed = True
        t = time.time()
        for job_id, pend in list(st["pending"].items()):
            if t - pend.get("when", t) > PENDING_MAX:
                st["pending"].pop(job_id)
                write_status(user, f"agent: {job_id}: no answer from the desktop within a day; dropped")
                for ext in (".json", ".eml"):
                    try:
                        os.unlink(spool("agent", "queue", job_id + ext))
                    except FileNotFoundError:
                        pass
                changed = True
        if changed:
            save_agent_state(user, st)
    for n, _ in [x for u, xs in by_user.items() if u not in users() for x in xs]:
        os.unlink(os.path.join(rdir, n))


# ---------------------------------------------------------------- approval by email
# With approvers set for a user (admin UI: Agent, "Ask for approval by
# email"), what the agent leaves for approval (an email reply, a comment on a
# post, a reply in a thread) is also mailed to them, one thing per message,
# through the desktop's Thunderbird like any reply, with a token in the
# subject ([mailhub #...]). The message has the text that would go out, between
# two marks, and the page of the admin UI where it can be done instead
# (MAILHUB_ADMIN_URL). Their answer comes back to the user's INBOX like other
# mail and goes to the agent before any filter. A text changed between the
# marks is taken from the answer as it is (returned_text: the hub's work, not
# Claude's), and is what goes out. Claude reads the rest ("yes", "no", "post
# it at midnight", "say X instead of Y", another text to use, "wait")
# and the hub does what it says: post or send at once, discard, keep
# waiting, or hold until a time (in the time zone set with the approvers),
# then tells the approver what was done. Only an answer from an approver that
# carries the token (or answers one of the hub's messages about the request)
# counts; other mail with the token goes through the filters like any mail.
# Without an answer, the request is sent again after REMIND_AFTER (REMINDERS
# times at most). What is approved or discarded on the Agent page is taken
# off the request. SPOOL/approvals/TOKEN.json keeps each request.

REMIND_AFTER = float(os.environ.get("MAILHUB_APPROVAL_REMIND", "86400"))
REMINDERS = 3
APPROVAL_REPLIES = 10              # answers to one request the agent reads, at most
APPROVAL_KEEP = 7 * 86400          # a settled request is remembered this long
SCHEDULE_MAX = 30 * 86400
TOKEN_RE = re.compile(r"\[mailhub #([0-9a-f]{10})\]")
TEXT_BEGIN, TEXT_END = "===== TEXT =====", "===== END OF TEXT ====="


def notice_path(token):
    return spool("approvals", f"{token}.json")


def load_notice(token):
    n = read_json(notice_path(token))
    return n if isinstance(n, dict) and n.get("token") == token else None


def save_notice(n):
    write_json(notice_path(n["token"]), n, 0o644)


def all_notices():
    try:
        names = sorted(os.listdir(spool("approvals")))
    except FileNotFoundError:
        return []
    return [n for n in (load_notice(x[:-5]) for x in names if x.endswith(".json")) if n]


def drafts_now():
    out = {}
    try:
        names = os.listdir(spool("drafts"))
    except FileNotFoundError:
        return out
    for x in names:
        if x.endswith(".json"):
            d = read_json(spool("drafts", x))
            if isinstance(d, dict) and d.get("id") == x[:-5]:
                out[d["id"]] = d
    return out


def draft_title(d):
    if d.get("kind") == "site":
        return f"{d.get('site') or 'the site'}: {d.get('label') or d.get('action')}"
    return f"email reply to {', '.join(d.get('to') or [])}"


def local_tz(cfg):
    try:
        return zoneinfo.ZoneInfo(cfg.get("timezone") or "UTC")
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return datetime.timezone.utc


def local_time(t, tz):
    return datetime.datetime.fromtimestamp(t, tz).strftime("%a %Y-%m-%d %H:%M %Z")


def parse_local(s, tz):
    """A time given as YYYY-MM-DD HH:MM in the time zone tz: seconds since the epoch, or None."""
    m = re.match(r"^\s*(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d)(?::(\d\d))?\s*$", str(s or ""))
    if not m:
        return None
    try:
        return datetime.datetime(*(int(x or 0) for x in m.groups()), tzinfo=tz).timestamp()
    except ValueError:
        return None


def release_draft(d, how):
    """Send or post a draft now (as approving it on the Agent page does): the line for the log."""
    d = {k: v for k, v in d.items() if k not in ("post_at", "post_at_local", "scheduled_by")}
    d["approved"] = now_iso()
    if d.get("kind") == "site":
        d["created_t"] = time.time()
        write_json(spool("act", "queue", f"{d['id']}.json"), d)
        line = (f"agent: {d.get('site')} {d.get('label') or d.get('action')} on {d.get('url')}: "
                f"approved {how} and sent to the desktop")
    else:
        write_json(spool("send", f"{d['id']}.json"), d)
        line = (f"agent: draft to {', '.join(d.get('to') or [])} {d.get('subject')!r}: "
                f"approved {how} and sent to Thunderbird")
    os.unlink(spool("drafts", f"{d['id']}.json"))
    return line


def draft_text(d):
    return str(d.get("text" if d.get("kind") == "site" else "body") or "")


def text_block(d):
    return f"{TEXT_BEGIN}\n{draft_text(d).strip()}\n{TEXT_END}\n"


def squash(s):
    return " ".join(str(s).split())


def answer_text(msg):
    """The text of an answer: its plain text, else its HTML's, with the line ends of its blocks."""
    plain, rich = [], []
    for p in msg.msg.walk():
        if p.get_content_maintype() != "text" or p.get_filename():
            continue
        try:
            t = (p.get_payload(decode=True) or b"").decode(p.get_content_charset() or "utf-8", errors="replace")
        except (LookupError, AssertionError):
            t = str(p.get_payload())
        if p.get_content_subtype() == "html":
            t = re.sub(r"\s+", " ", re.sub(r"(?is)<(script|style).*?</\1>", " ", t))
            t = re.sub(r"(?i)<br[^>]*>|</?(p|div|li|blockquote|pre|tr)\b[^>]*>", "\n", t)
            rich.append(html.unescape(re.sub(r"<[^>]*>", "", t)))
        else:
            plain.append(t)
    return "\n".join(plain or rich).replace("\r\n", "\n")


def unwrap(lines, original):
    """A text that came back in an answer, without the line ends the mail
    programs put in: where its words are the original's, the space between
    them is too; elsewhere a line that ends in a space (format=flowed) or
    is as long as wrapped ones goes on in the next."""
    words, gaps = [], []                # gaps[i]: what is between words i and i + 1
    blank, last = False, ""
    for line in lines:
        ws = line.split()
        if not ws:
            blank = True
            continue
        if words:
            wrapped = re.search(r"[ \xa0]$", last) or len(last.rstrip()) + 1 + len(ws[0]) > 66
            gaps.append("\n\n" if blank else " " if wrapped else "\n")
        gaps += [" "] * (len(ws) - 1)
        words += ws
        blank, last = False, line
    parts = re.split(r"(\s+)", original.strip())
    owords, ogaps = parts[::2], parts[1::2]
    for a, b, size in difflib.SequenceMatcher(None, owords, words, autojunk=False).get_matching_blocks():
        for i in range(size - 1):
            gaps[b + i] = ogaps[a + i]
    return "".join(w + g for w, g in zip(words, gaps + [""]))


def returned_text(body, texts):
    """The text between the marks in an answer, when it is not one of the
    texts that were sent (the approver changed it); None when it is, or
    there is none."""
    known = {squash(t) for t in texts}
    block, inside = [], False
    for raw in body.split("\n"):
        line = re.sub(r"^(?:[ \t]*>)+[ \t]?", "", raw)
        mark = squash(line)
        if mark == TEXT_BEGIN:
            block, inside = [], True
        elif mark == TEXT_END and inside:
            inside = False
            # mail programs write a link as "https://x <https://x>"
            links = "\n".join(texts)
            t = "\n".join(block)
            t = re.sub(r"(\S+)\s*<(?:mailto:)?(\S+?)>",
                       lambda m: m[1] if m[1].rstrip("/") == m[2].rstrip("/") and m[0] not in links else m[0], t)
            if squash(t) and squash(t) not in known:
                return unwrap(t.split("\n"), texts[-1] if texts else "")
        elif inside:
            block.append(line)
    return None


def admin_link(d=None):
    """Where the admin UI is (deploy/install.sh says), at a draft: "URL (on HOST)", or ""."""
    base = os.environ.get("MAILHUB_ADMIN_URL", "").rstrip("/")
    if not base:
        return ""
    url = base + "/agent" + (f"?draft={urllib.parse.quote(d['id'])}" if d else "")
    host = os.environ.get("MAILHUB_HOST", "")
    if re.match(r"https?://(127\.|localhost\b|\[::1\])", base):
        return url + (f"\n(in a browser on {host})" if host else "")
    return url


def notice_body(user, n, drafts, cfg, reminder):
    tz = local_tz(cfg)
    out = []
    if reminder:
        out.append(f"A reminder: no answer has come to this request, first sent {local_time(n['created_t'], tz)}.\n")
    d = drafts[0]
    where = d.get("url") if d.get("kind") == "site" else f"subject: {d.get('subject')}"
    out.append(f"The mail agent for {user} wants to do this, in {user}'s name, and waits for your approval:\n\n"
               f"{draft_title(d)}\n{where}\n\nThis is what goes out:\n\n{text_block(d)}")
    out.append(f"""Reply to this message to answer:
- yes: it goes out as above
- change the text above in your reply, between the two marks: it goes out as you changed it
- or write what to use instead, or what to change
- no: it is dropped
- post it at midnight: it is held until then (times are {tz})
- wait: it is kept waiting
""")
    link = admin_link(d)
    if link:
        out.append(f"Or do it on the mail hub:\n{link}\n")
    o = d.get("original") or {}
    out.append(f"It is about the message from {o.get('from')} ({o.get('date')}): {o.get('subject')}")
    if d.get("reason"):
        out.append(f"The agent's reason: {str(d['reason']).strip()}")
    out.append(f"Without an answer this is sent again in {REMIND_AFTER / 3600:g} hours.")
    return "\n".join(out) + "\n"


def notice_subject(n, drafts, reminder):
    d = drafts[0]
    s = one_line(draft_title(d), 120)
    if d.get("kind") == "site":         # several comments may wait at once: tell them apart
        s += f": {one_line(draft_text(d), 50)}"
    return f"{'Reminder: ' if reminder else ''}Approval needed: {s} [mailhub #{n['token']}]"


def queue_mail(user, n, cfg, to, subject, body, reply_to=None):
    """A message about request n, to Thunderbird's send queue."""
    sid = f"{user}-approval-{n['token']}-{len(n['sends']) + 1}"
    rec = {"id": sid, "user": user, "to": to, "subject": subject, "body": body, "kind": "approval",
           "created": now_iso()}
    if reply_to:
        rec["reply_to"] = reply_to
    if cfg.get("approval_from"):
        rec["from"] = cfg["approval_from"]
    write_json(spool("send", f"{sid}.json"), rec)
    n["sends"].append(sid)


def note_text(n, d):
    """Remember the text sent out for approval: quoted back, it is not a change."""
    if draft_text(d) not in n.setdefault("texts", []):
        n["texts"].append(draft_text(d))


def learn_sent(n):
    """The Message-IDs of the hub's messages about the request, once Thunderbird has sent them; True if changed."""
    changed = False
    for sid in n["sends"]:
        if sid in n["checked"]:
            continue
        s = read_json(spool("send", "sent", f"{sid}.json"))
        if isinstance(s, dict):
            mid = str((s.get("sent") or {}).get("headerMessageId") or "").strip().strip("<>")
            if mid:
                n["message_ids"].append(f"<{mid}>")
            n["checked"].append(sid)
            changed = True
            continue
        f = read_json(spool("send", "failed", f"{sid}.json"))
        if isinstance(f, dict):
            write_status(n["user"], f"agent: approval request #{n['token']}: a message about it was not sent: "
                                    f"{one_line(str(f.get('error')), 200)}")
            n["checked"].append(sid)
            changed = True
    return changed


def approvals():
    """Drafts held until a time that has come; requests for approval to send,
    or to send again; the Message-IDs of those sent."""
    drafts = drafts_now()
    t = time.time()
    for d in list(drafts.values()):
        if d.get("post_at") and d["post_at"] <= t and d.get("user") in users():
            line = release_draft(d, f"for {d.get('post_at_local') or 'this time'} by {d.get('scheduled_by')}")
            write_status(d["user"], line)
            log(f"{d['user']}: {line}")
            drafts.pop(d["id"])
    covered = set()
    for n in all_notices():
        if not n.get("closed") and not n["replies"] and len([i for i in n["drafts"] if i in drafts]) > 1:
            # from before each thing had its own message: ask again, one by one (an answer to the old one still counts)
            n["closed"] = n["split"] = t
            save_notice(n)
            write_status(n["user"], f"agent: approval request #{n['token']}: asked again, one message for each thing")
        if not n.get("split"):
            covered |= set(n["drafts"])
        changed = learn_sent(n)
        if n.get("closed"):
            if t - n["closed"] > APPROVAL_KEEP:
                os.unlink(notice_path(n["token"]))
            elif changed:
                save_notice(n)
            continue
        alive = [drafts[i] for i in n["drafts"] if i in drafts]
        cfg = agent_config(n["user"])
        if not alive or not cfg:
            n["closed"] = t
            save_notice(n)
            continue
        waiting = [d for d in alive if not d.get("post_at")]
        if waiting and t - n["last"] > REMIND_AFTER and not n.get("gave_up"):
            if n["reminders"] < REMINDERS:
                n["reminders"] += 1
                n["last"] = t
                note_text(n, waiting[0])
                queue_mail(n["user"], n, cfg, n["to"], notice_subject(n, waiting, True),
                           notice_body(n["user"], n, waiting, cfg, True))
                write_status(n["user"], f"agent: approval request #{n['token']}: no answer; sent again to "
                                        f"{', '.join(n['to'])} ({n['reminders']} of {REMINDERS})")
            else:
                n["gave_up"] = t
                write_status(n["user"], f"agent: approval request #{n['token']}: no answer after {REMINDERS} "
                                        f"reminders; it stays on the Agent page")
            changed = True
        if changed:
            save_notice(n)
    for d in sorted(drafts.values(), key=lambda d: d["id"]):
        user = d.get("user")
        if d["id"] in covered or d.get("post_at") or user not in users():
            continue
        cfg = agent_config(user)
        if not cfg or not cfg.get("approvers"):
            continue
        n = {"token": secrets.token_hex(5), "user": user, "to": list(cfg["approvers"]),
             "drafts": [d["id"]], "created": now_iso(), "created_t": t, "last": t, "reminders": 0,
             "sends": [], "checked": [], "message_ids": [], "replies": 0, "done": []}
        note_text(n, d)
        queue_mail(user, n, cfg, n["to"], notice_subject(n, [d], False), notice_body(user, n, [d], cfg, False))
        save_notice(n)
        write_status(user, f"agent: approval request #{n['token']} for {draft_title(d)} sent to {', '.join(n['to'])}")


# ---------------------------------------------------------------- alerts
# LinkedIn's mail about people (a request to connect, an invitation accepted,
# a message) is told to the user's "alerts" addresses (admin UI: Agent) as it
# comes, through Thunderbird. No Claude, and nothing is answered or accepted;
# the filters take the message as before. Not told: people named in
# "alerts_skip" (the owner), invitations to follow, and old mail.

ALERT_MARK = "alert"


def linkedin_news(msg):
    """(kind, page to open) when LinkedIn's message is about a person getting in touch, else None."""
    frm = [a.lower() for _, a in msg.addresses("From") if "@" in a]
    if len(frm) != 1 or not re.search(r"[@.]linkedin\.com$", frm[0]):
        return None
    if re.search(r"\bdmarc=fail\b", msg.header("Authentication-Results"), re.I):
        return None
    local, s = frm[0].split("@")[0], one_line(msg.subject or "", 300)
    if re.search(r"\binvited you to follow\b", s, re.I):
        return None
    if re.search(r"\baccepted your invitation\b", s, re.I):
        return "invitation accepted", "https://www.linkedin.com/mynetwork/invite-connect/connections/"
    if local.startswith("messaging-digest") or local.endswith("hit-reply") \
            or re.search(r"\b(just messaged you|sent you a (new )?message)\b", s, re.I):
        return "message", "https://www.linkedin.com/messaging/"
    if local == "invitations" or re.search(r"\bnew invitations?\b|\bwants? to connect\b", s, re.I):
        return "connection request", "https://www.linkedin.com/mynetwork/invitation-manager/received/"
    return None


def alert_text(msg):
    """What LinkedIn's message says, without its links (they sign the reader in) and its footer."""
    t = re.split(r"(?m)^\s*-{10,}\s*$|This email was intended for", msg.body, maxsplit=1)[0]
    t = re.sub(r"https?://\S+", "", t)
    lines = [" ".join(x.split()) for x in t.splitlines()]
    return "\n".join(x for x in lines if x)[:1500]


def alert_step(user, uid, msg):
    """Tell the user's alert addresses about a LinkedIn message: the line for the log, or None."""
    cfg = agent_config(user)
    if not cfg or not cfg.get("alerts") or msg.header("X-Mailhub-Backfill").strip().lower() == "yes":
        return None
    news = linkedin_news(msg)
    if not news:
        return None
    kind, page = news
    name = next((n for n, _ in msg.addresses("From")), "") or ""
    who = re.sub(r"\s+via LinkedIn$", "", decode(name)).strip()
    if who.lower() in {str(x).strip().lower() for x in cfg.get("alerts_skip") or []}:
        return None
    subject = one_line(msg.subject or "", 200)
    who = "" if who.lower() == "linkedin" else who
    text = alert_text(msg)
    body = (f"LinkedIn, for {user}: {kind}" + (f" from {who}" if who else "") + f"\n{subject}\n\n"
            + (text + "\n\n" if text else "") + f"Open: {page}\n\n"
            "Nothing was accepted or answered. (Sent by the mail hub; the addresses are on its Agent page.)\n")
    sid = f"{user}-{ALERT_MARK}-{uid}-{int(time.time())}"
    rec = {"id": sid, "user": user, "to": list(cfg["alerts"]), "kind": "alert", "created": now_iso(),
           "subject": f"LinkedIn {kind}: {who + ': ' if who else ''}{subject}", "body": body}
    if cfg.get("approval_from"):
        rec["from"] = cfg["approval_from"]
    write_json(spool("send", f"{sid}.json"), rec)
    return f"uid {uid} {one_line(subject)!r}: LinkedIn {kind}: told {', '.join(cfg['alerts'])}"


def notice_of(msg):
    m = TOKEN_RE.search(msg.subject or "")
    if m:
        return load_notice(m.group(1))
    refs = set(re.findall(r"<[^<>\s]+>", msg.header("In-Reply-To") + " " + msg.header("References")))
    if refs:
        return next((n for n in all_notices() if refs & set(n["message_ids"])), None)
    return None


def approval_reply(user, uid, msg):
    """An approver's answer to a request for approval: queued for the agent;
    the line for the log. None: not one (the filters take it)."""
    n = notice_of(msg)
    if not n or n.get("user") != user:
        return None
    tok = n["token"]
    mid = msg.header("Message-ID").strip()
    seen = ["flags", "add", "-u", user, "\\Seen", "mailbox", "INBOX", "uid", str(uid)]
    if mid and mid in n["message_ids"]:
        doveadm(*seen)
        return f"uid {uid}: the hub's own message about approval request #{tok}; left alone"
    frm = [a.lower() for _, a in msg.addresses("From") if "@" in a]
    if len(frm) != 1 or frm[0] not in {a.lower() for a in n["to"]}:
        return None
    if re.search(r"\bdmarc=fail\b", msg.header("Authentication-Results"), re.I):
        return None
    auto = msg.header("Auto-Submitted").strip().lower()
    if (auto and auto != "no") or msg.header("Precedence").strip().lower() in ("bulk", "list", "junk", "auto_reply") \
            or msg.header("X-Autoreply") or msg.header("X-Autorespond"):
        doveadm(*seen)
        return f"uid {uid}: an automatic answer to approval request #{tok}; left alone"
    cfg = agent_config(user)
    if not cfg:
        return None
    doveadm(*seen)
    subj = one_line(msg.subject)
    if n["replies"] >= APPROVAL_REPLIES:
        return f"uid {uid} {subj!r}: answer from {frm[0]} to approval request #{tok}: more than " \
               f"{APPROVAL_REPLIES} answers; left for you"
    n["replies"] += 1
    n["last"] = time.time()
    n["reminders"] = 0
    n.pop("gave_up", None)
    drafts = drafts_now()
    alive = [i for i in n["drafts"] if i in drafts]
    pend = {"approval": tok, "mailbox": "INBOX", "uid": uid, "message_id": mid, "subject": msg.subject,
            "approver": frm[0], "drafts": alive, "mode": "approval", "when": time.time()}
    if not alive:
        approval_answer(user, n, cfg, pend, "Nothing from this request is waiting any more.", n["done"][-10:])
        save_notice(n)
        return f"uid {uid} {subj!r}: answer from {frm[0]} to approval request #{tok}: nothing waits any more; told them"
    tz = local_tz(cfg)
    edited = returned_text(answer_text(msg), n.get("texts") or [draft_text(drafts[alive[0]])]) if len(alive) == 1 else None
    if edited:
        pend["edited"] = edited
    items = []
    for i, did in enumerate(alive, 1):
        d = drafts[did]
        site = d.get("kind") == "site"
        items.append({"n": i, "what": draft_title(d), "where": d.get("url") if site else d.get("subject"),
                      "text": edited or draft_text(d), "edited": bool(edited),
                      "held_until": local_time(d["post_at"], tz) if d.get("post_at") else None})
    job_id = new_job_id(user, uid)
    job = {"id": job_id, "user": user, "kind": "approval", "model": cfg.get("model"), "created": now_iso(),
           "approver": frm[0], "drafts": items, "now": local_time(time.time(), tz), "timezone": str(tz)}
    os.makedirs(spool("agent", "queue"), exist_ok=True)
    eml = spool("agent", "queue", f"{job_id}.eml")
    with open(eml + ".tmp", "wb") as f:
        f.write(msg.raw)
    os.chmod(eml + ".tmp", 0o644)
    os.replace(eml + ".tmp", eml)
    write_json(spool("agent", "queue", f"{job_id}.json"), job)
    st = load_agent_state(user)
    st["pending"][job_id] = pend
    save_agent_state(user, st)
    save_notice(n)
    return f"uid {uid} {subj!r}: answer from {frm[0]} to approval request #{tok}: agent: asked Claude"


def approval_answer(user, n, cfg, pend, answer, done):
    subject = re_subject(pend.get("subject") or "")
    if f"[mailhub #{n['token']}]" not in subject:
        subject += f" [mailhub #{n['token']}]"
    body = (str(answer or "").strip() + "\n\n" if answer else "") + "What the hub did:\n" \
        + "\n".join(f"- {x}" for x in done or ["nothing"]) + "\n"
    drafts = drafts_now()
    left = [drafts[i] for i in n["drafts"] if i in drafts]
    if len(left) == 1 and not left[0].get("post_at"):
        note_text(n, left[0])
        link = admin_link(left[0])
        body += (f"\nStill waiting: {draft_title(left[0])}\n\n{text_block(left[0])}\nReply to this message to decide "
                 f"(times are {local_tz(cfg)})" + (f", or do it on the mail hub:\n{link}" if link else ".") + "\n")
    elif left:
        tz = local_tz(cfg)
        body += "\nStill waiting:\n" + "\n".join(
            f"- {draft_title(d)}" + (f" (held until {d.get('post_at_local')})" if d.get("post_at") else "")
            for d in left) + "\nReply to this message to decide (times are " + str(tz) + ").\n"
    queue_mail(user, n, cfg, [pend["approver"]], subject, body, reply_to=pend.get("message_id") or None)


def approval_result(user, res, pend):
    """Carry out what Claude read in an approver's answer: the line for the log."""
    tok, who = pend["approval"], pend["approver"]
    n = load_notice(tok)
    cfg = agent_config(user) or {}
    if not n:
        return f"agent: approval request #{tok}: forgotten meanwhile; nothing done"
    if not res.get("ok"):
        err = one_line(str(res.get("error")), 200)
        approval_answer(user, n, cfg, pend, f"Your answer could not be read just now ({err}). Please answer "
                                            "again later, or use the Agent page.", ["nothing"])
        save_notice(n)
        return f"agent: approval request #{tok}: Claude did not read {who}'s answer: {err}; nothing done"
    d = res.get("decision") if isinstance(res.get("decision"), dict) else {}
    tz = local_tz(cfg)
    drafts = drafts_now()
    done, decided = [], set()
    for dec in d.get("decisions") or []:
        if not isinstance(dec, dict):
            continue
        try:
            k = int(dec.get("n"))
        except (TypeError, ValueError):
            continue
        if not 1 <= k <= len(pend["drafts"]) or k in decided:
            continue
        decided.add(k)
        dr = drafts.get(pend["drafts"][k - 1])
        if not dr:
            done.append(f"{k}: already dealt with")
            continue
        title = (f"{k}, " if len(pend["drafts"]) > 1 else "") + draft_title(dr)
        what = dec.get("do")
        field = "text" if dr.get("kind") == "site" else "body"
        text = str(dec.get("text") or "").strip()
        returned = pend.get("edited") or ""
        if returned and (not text or squash(text) in (squash(returned), squash(draft_text(dr)))):
            text = returned             # as the approver changed it, to the letter
        edited = ""
        if text and squash(text) != squash(draft_text(dr)) and what != "discard":
            if len(text) > (SITE_TEXT_MAX if field == "text" else 20000):
                done.append(f"{title}: the changed text is too long; still waiting")
                continue
            dr[field] = text
            edited = " (with the text changed)"
            write_json(spool("drafts", f"{dr['id']}.json"), dr)
        how = f"by email from {who}"
        if what == "schedule":
            at = parse_local(dec.get("at"), tz)
            if at is None:
                done.append(f"{title}: the time {str(dec.get('at'))[:40]!r} could not be read; still waiting")
                continue
            if at > time.time() + SCHEDULE_MAX:
                done.append(f"{title}: {local_time(at, tz)} is more than {SCHEDULE_MAX // 86400} days ahead; "
                            "still waiting")
                continue
            if at > time.time() + 60:
                dr.update(post_at=at, post_at_local=local_time(at, tz), scheduled_by=who)
                write_json(spool("drafts", f"{dr['id']}.json"), dr)
                write_status(user, f"agent: {draft_title(dr)}: held until {dr['post_at_local']} {how}{edited}")
                done.append(f"{title}: to be done {dr['post_at_local']}{edited}; what goes out then:\n\n"
                            f"{draft_text(dr).strip()}\n")
                continue
            what, how = "post", how + " (the time asked for has come)"
        if what == "post":
            write_status(user, release_draft(dr, how) + edited)
            done.append(f"{title}: done now{edited}; what goes out:\n\n{draft_text(dr).strip()}\n")
        elif what == "discard":
            os.unlink(spool("drafts", f"{dr['id']}.json"))
            write_status(user, f"agent: {draft_title(dr)}: discarded {how}")
            done.append(f"{title}: discarded")
        else:
            done.append(f"{title}: still waiting{edited}")
    for k in range(1, len(pend["drafts"]) + 1):
        if k not in decided and pend["drafts"][k - 1] in drafts:
            done.append(f"{draft_title(drafts[pend['drafts'][k - 1]])}: still waiting")
    brief = [x.split("; what goes out", 1)[0] for x in done]
    n["done"] += [f"{now_iso()} {x}" for x in brief]
    approval_answer(user, n, cfg, pend, d.get("answer"), done)
    save_notice(n)
    reason = one_line(str(d.get("reason") or ""), 200)
    return f"agent: approval request #{tok}: {who} answered: " + "; ".join(brief) + (f" — {reason}" if reason else "")


# ---------------------------------------------------------------- expanding links
# A message the filters tag Expand (LinkedIn's "X commented on your post",
# with little more than a link) is queued in SPOOL/expand/queue/ (ID.json,
# ID.eml) for the desktop (mailhub-expand), which opens its links in the
# desktop's browser, signed in to the site, and runs the site's script there.
# What it found comes back in SPOOL/expand/result/ID.json; the message is
# then put back with that at the top and the message as sent attached
# (header X-Mailhub-Expanded: ID; the filters do not run on it again), in the
# folder it is in by then, with its flags. State: /srv/mail/USER/.mailhub-expand.json.

EXPAND_KEEP = 500


def expand_state_path(user):
    return os.path.join(MAIL_ROOT, user, ".mailhub-expand.json")


def load_expand_state(user):
    st = read_json(expand_state_path(user), {}) or {}
    st.setdefault("pending", {})
    st.setdefault("done", [])
    return st


def save_expand_state(user, st):
    st["done"] = st["done"][-EXPAND_KEEP:]
    write_json(expand_state_path(user), st, 0o600)


def is_expanded_copy(user, msg):
    tag = msg.header("X-Mailhub-Expanded").strip()
    return bool(tag) and tag in load_expand_state(user)["done"]


def expand_step(user, mailbox, uid, msg, agent=None):
    """Queue a message the filters tagged Expand: a line for the log. agent: the
    agent's mode, when it is to be asked about the expanded message afterwards."""
    if msg.header("X-Mailhub-Expanded").strip() or not msg.header("Message-ID").strip():
        why = "expanded already" if msg.header("X-Mailhub-Expanded").strip() else \
            "no Message-ID, so it could not be found again"
        if agent:
            return f"expand: {why}; " + agent_step(user, mailbox, uid if mailbox == "INBOX" else None, msg, agent)
        return f"expand: {why}"
    message_id = msg.header("Message-ID").strip()
    st = load_expand_state(user)
    job_id = new_job_id(user, uid)
    os.makedirs(spool("expand", "queue"), exist_ok=True)
    eml = spool("expand", "queue", f"{job_id}.eml")
    with open(eml + ".tmp", "wb") as f:
        f.write(msg.raw)
    os.chmod(eml + ".tmp", 0o644)
    os.replace(eml + ".tmp", eml)
    write_json(spool("expand", "queue", f"{job_id}.json"),
               {"id": job_id, "user": user, "subject": decode(msg.header("Subject")),
                "from": decode(msg.header("From")), "created": now_iso(), "created_t": time.time()})
    st["pending"][job_id] = {"mailbox": mailbox, "message_id": message_id, "when": time.time()}
    if agent:
        st["pending"][job_id]["agent"] = agent
    save_expand_state(user, st)
    return "expand: sent to the desktop" + ("; the agent is asked after" if agent else "")


def locate(user, message_id, mailbox_first=None):
    """(mailbox, uid) of the message as it came (not an expanded copy), wherever it is now."""
    out = doveadm("fetch", "-u", user, "mailbox uid hdr.x-mailhub-expanded", "mailbox", "*",
                  "header", "Message-ID", message_id, check=False).stdout.decode(errors="replace")
    found, cur = [], {}
    for line in out.splitlines() + ["mailbox: "]:
        k, _, v = line.partition(": ")
        if k == "mailbox" and cur:
            found.append(cur)
            cur = {}
        if k in ("mailbox", "uid", "hdr.x-mailhub-expanded"):
            cur[k] = v.strip()
    found = [f for f in found if f.get("uid", "").isdigit() and not f.get("hdr.x-mailhub-expanded")]
    found.sort(key=lambda f: f.get("mailbox") != mailbox_first)
    return (found[0]["mailbox"], int(found[0]["uid"])) if found else (None, None)


IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")
IMAGE_MAX = 3 << 20


def section_images(sec, job_id, n0):
    """[(content id, type, bytes, alt)]: the pictures the desktop brought with a section."""
    import base64
    import binascii
    out = []
    for im in (sec.get("images") or [])[:12]:
        if not isinstance(im, dict) or im.get("type") not in IMAGE_TYPES:
            continue
        try:
            data = base64.b64decode(im.get("data") or "", validate=True)
        except (binascii.Error, ValueError, TypeError):
            continue
        if 0 < len(data) <= IMAGE_MAX:
            cid = f"img{n0 + len(out)}.{job_id}@mailhub"
            out.append((cid, im["type"], data, str(im.get("alt") or "")[:200]))
    return out


def expanded_parts(res, job_id="x"):
    """(plain text, HTML, [(content id, type, bytes, alt)]) for the top of the message."""
    plain, out, pics = [], [], []
    for sec in res.get("sections") or []:
        title, author, body = sec.get("title", ""), sec.get("author", ""), sec.get("text", "")
        plain.append(f"== {title or res.get('site', '')}" + (f" (by {author})" if author else ""))
        plain.append(body)
        out.append(f"<h3 style='margin:0.6em 0 0.2em'>{html.escape(title or res.get('site', ''))}</h3>")
        if author:
            out.append(f"<p style='margin:0;color:#555'>by {html.escape(author)}</p>")
        out.append("<div style='white-space:pre-wrap;margin:0.5em 0'>" + html.escape(body) + "</div>")
        imgs = section_images(sec, job_id, len(pics))
        if imgs:
            plain.append(f"({len(imgs)} picture{'s' if len(imgs) != 1 else ''} in the HTML part)")
            out.append("<div style='margin:0.5em 0'>" + "".join(
                f"<img src=\"cid:{cid}\" alt=\"{html.escape(alt, quote=True)}\" title=\"{html.escape(alt, quote=True)}\""
                " style='max-width:240px;max-height:240px;margin:0 6px 6px 0;vertical-align:top;border-radius:4px'>"
                for cid, _t, _d, alt in imgs) + "</div>")
            pics += imgs
        comments = sec.get("comments") or []
        if comments:
            plain.append("-- comments:")
            out.append("<p style='margin:0.5em 0 0.2em'><b>Comments</b></p><ul>")
            for c in comments:
                plain.append(f"* {c.get('author', '')}: {c.get('text', '')}")
                out.append(f"<li><b>{html.escape(c.get('author', ''))}</b>: "
                           f"<span style='white-space:pre-wrap'>{html.escape(c.get('text', ''))}</span></li>")
            out.append("</ul>")
        url = sec.get("url", "")
        if url.startswith(("https://", "http://")):
            plain.append(f"On the site: {url}")
            out.append(f"<p>On the site: <a href=\"{html.escape(url, quote=True)}\">{html.escape(url)}</a></p>")
        plain.append("")
    note = "Expanded by the mail hub from the link in this message; the message as sent is attached."
    plain.append(note)
    page = ("<div style='font-family:sans-serif'>" + "".join(out) +
            f"<hr><p style='color:#777;font-size:smaller'>{html.escape(note)}</p></div>")
    return "\n".join(plain) + "\n", page, pics


def build_expanded(raw, res, job_id):
    from email.mime.image import MIMEImage
    from email.mime.message import MIMEMessage
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    orig = email.message_from_bytes(raw, policy=email.policy.compat32)
    outer = MIMEMultipart("mixed")
    for k, v in orig.items():
        if k.lower() not in ("content-type", "content-transfer-encoding", "mime-version", "x-mailhub-expanded"):
            outer[k] = v
    outer["X-Mailhub-Expanded"] = job_id
    plain, page, pics = expanded_parts(res, job_id)
    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(plain, "plain", "utf-8"))
    if pics:
        # the pictures inline (multipart/related), so they show without fetching anything
        rel = MIMEMultipart("related")
        rel.attach(MIMEText(page, "html", "utf-8"))
        for i, (cid, typ, data, _alt) in enumerate(pics):
            im = MIMEImage(data, _subtype=typ.split("/", 1)[1])
            im["Content-ID"] = f"<{cid}>"
            im.add_header("Content-Disposition", "inline", filename=f"picture{i + 1}.{typ.split('/', 1)[1].replace('jpeg', 'jpg')}")
            rel.attach(im)
        alt.attach(rel)
    else:
        alt.attach(MIMEText(page, "html", "utf-8"))
    outer.attach(alt)
    att = MIMEMessage(orig)
    att.add_header("Content-Disposition", "attachment", filename="original.eml")
    outer.attach(att)
    return outer.as_bytes()


def replace_message(user, job_id, pend, res):
    mailbox, uid = locate(user, pend["message_id"], pend.get("mailbox"))
    if not uid:
        return "the message is gone (deleted?)", None, None
    raw = fetch(user, mailbox, uid)
    flags = [f for f in flags_of(user, mailbox, uid) if f != "\\Recent"]
    new = build_expanded(raw, res, job_id)
    st = load_expand_state(user)
    st["done"].append(job_id)                 # before it is there: the filters must pass it by
    save_expand_state(user, st)
    r = subprocess.run([DOVEADM, "save", "-u", user, "-m", mailbox], input=new, capture_output=True)
    if r.returncode:
        raise RuntimeError(f"doveadm save: {r.stderr.decode(errors='replace').strip()}")
    out = doveadm("search", "-u", user, "mailbox", mailbox, "header", "X-Mailhub-Expanded", job_id,
                  check=False).stdout.decode(errors="replace")
    got = [l.split()[1] for l in out.splitlines() if len(l.split()) == 2]
    if got and flags:
        doveadm("flags", "add", "-u", user, " ".join(flags), "mailbox", mailbox, "uid", got[-1])
    if got:
        doveadm("expunge", "-u", user, "mailbox", mailbox, "uid", str(uid))
        return f"expanded in {mailbox}", mailbox, int(got[-1])
    return f"expanded in {mailbox}", None, None


def expand_results():
    rdir = spool("expand", "result")
    if not os.path.isdir(rdir):
        return
    known = set(users())
    for n in sorted(os.listdir(rdir)):
        if not n.endswith(".json"):
            continue
        path = os.path.join(rdir, n)
        res = read_json(path)
        job_id = n[:-5]
        user = res.get("user") if isinstance(res, dict) else None
        if user not in known:
            os.unlink(path)
            continue
        st = load_expand_state(user)
        pend = st["pending"].pop(job_id, None)
        if pend:
            save_expand_state(user, st)
            where = (None, None)
            try:
                if res.get("ok"):
                    line, *where = replace_message(user, job_id, pend, res)
                else:
                    line = f"not expanded: {res.get('error', '?')}"
            except RuntimeError as e:
                line = f"not expanded: {e}"
            if res.get("ok") and res.get("errors"):
                line += f" (some links not: {'; '.join(res['errors'])[:200]})"
            if pend.get("agent"):
                line += "; " + agent_after_expanding(user, pend, res if where[1] else None, *where)
            write_status(user, f"expand: {job_id}: {line}")
            log(f"{user}: expand: {job_id}: {line}")
        os.unlink(path)
    for user in known:
        st = load_expand_state(user) if os.path.exists(expand_state_path(user)) else None
        if st and any(time.time() - p.get("when", 0) > 3 * 86400 for p in st["pending"].values()):
            st["pending"] = {k: p for k, p in st["pending"].items() if time.time() - p.get("when", 0) <= 3 * 86400}
            save_expand_state(user, st)


# ------------------------------------------- the filters in the desktop's Thunderbird
# The desktop's Thunderbird shows each user's filters in its own account,
# "Hub filters: USER" (a local account that never gets mail, so Thunderbird
# never runs them itself), for its Message Filters editor. For it this keeps,
# in the spool, filters/USER.dat (the user's filters, their folders pointed at
# that account) and filters/USER.json (the account's name and folders: the
# user's mailboxes here); the desktop (mailhub-tbfilters) puts them in its
# profile, and the admin service copies back what is changed there. Users
# whose filters follow another of the desktop's accounts are left out: that
# account is where they are edited.

EMPTY_FILTERS = 'version="9"\nlogging="no"\n'
URI_VALUE = re.compile(r'^actionValue="((?:imap|imaps|mailbox|owl|ews)://[^"]*)"\s*$')
_folder_cache = {}


def tb_host(user):
    return f"hub-{user}"


def tb_folder_uri(user, folder):
    parts = [p for p in folder.split("/") if p]
    if parts and parts[0].upper() == "INBOX":
        parts[0] = "Inbox"
    return f"mailbox://nobody@{tb_host(user)}/" + "/".join(
        urllib.parse.quote(p, safe="~!$&'()*+,;=:@[]") for p in parts)


def for_desktop(user, text):
    """The user's filter file with its folders in the "Hub filters" account; (text, folders named)."""
    out, named = [], []
    for line in text.splitlines():
        m = URI_VALUE.match(line)
        if m:
            folder = folder_of(m.group(1))
            if folder:
                named.append(folder)
                line = f'actionValue="{tb_folder_uri(user, folder)}"'
        out.append(line)
    return "\n".join(out) + "\n", named


def rules_followed_elsewhere():
    """The users whose filters follow one of the desktop's own accounts (admin UI: Rules, Follow)."""
    try:
        import tomllib
        with open(os.path.join(RULES_DIR, "sources.toml"), "rb") as f:
            src = tomllib.load(f).get("source", {})
    except (OSError, ValueError):
        return set()
    return {u for u, v in src.items() if isinstance(v, dict) and v.get("kind") == "desktop"}


def export_filters(refresh_folders=False):
    """Keep the spool's filters/ in step with the users' filters (and, when asked, their mailboxes)."""
    d = spool("filters")
    os.makedirs(d, mode=0o777, exist_ok=True)
    want = [u for u in users() if u not in rules_followed_elsewhere()]
    for user in want:
        try:
            with open(os.path.join(RULES_DIR, f"{user}.dat"), encoding="utf-8", errors="replace") as f:
                text = f.read()
        except FileNotFoundError:
            text = EMPTY_FILTERS
        data, named = for_desktop(user, text)
        if refresh_folders or user not in _folder_cache:
            # only a mailbox already there is listed: listing would make one
            _folder_cache[user] = (mailbox_names(user)
                                   if os.path.isdir(os.path.join(MAIL_ROOT, user)) else [])
        folders = sorted(set(_folder_cache[user]) | set(named) | {"INBOX"},
                         key=lambda f: (f.upper() != "INBOX", f.lower()))
        meta = {"user": user, "host": tb_host(user), "name": f"Hub filters: {user}",
                "folders": [f if f.upper() != "INBOX" else "Inbox" for f in folders],
                "sha": hashlib.sha256(data.encode()).hexdigest()}
        if read_json(os.path.join(d, f"{user}.json")) != meta:
            tmp = os.path.join(d, f"{user}.dat.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(data)
            os.chmod(tmp, 0o666)
            os.replace(tmp, os.path.join(d, f"{user}.dat"))
            write_json(os.path.join(d, f"{user}.json"), meta)
    for n in os.listdir(d):
        base, ext = os.path.splitext(n)
        if ext in (".json", ".dat") and base not in want:
            os.unlink(os.path.join(d, n))


class Rules:
    """A user's filters, read again when the file changes."""

    def __init__(self):
        self.cache = {}

    def get(self, user):
        path = os.path.join(RULES_DIR, f"{user}.dat")
        try:
            m = os.stat(path).st_mtime
        except FileNotFoundError:
            self.cache.pop(user, None)
            return []
        c = self.cache.get(user)
        if c and c[0] == m:
            return c[1]
        with open(path, encoding="utf-8", errors="replace") as f:
            filters = parse_filters(f.read())
        log(f"{user}: {sum(1 for f in filters if f.enabled and f.incoming)} filters for incoming mail")
        self.cache[user] = (m, filters)
        return filters


def state_path(user):
    return os.path.join(MAIL_ROOT, user, ".mailhub-rules.json")


def write_status(user, line):
    try:
        os.makedirs(RULES_DIR, exist_ok=True)
        p = os.path.join(RULES_DIR, f"{user}.log")
        with open(p, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + line + "\n")
        if os.path.getsize(p) > 200_000:            # keep the last part only
            with open(p, "rb") as f:
                f.seek(-100_000, 2)
                tail = f.read().split(b"\n", 1)[-1]
            with open(p, "wb") as f:
                f.write(tail)
    except OSError as e:
        log(f"cannot write {user}'s rules log: {e}")


def one_line(s, n=80):
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[:n - 1] + "…"


def process_user(user, rules):
    """Run the filters on the user's new INBOX mail (that since the last run).
    A user without filters is not touched at all (not even looked at: that
    would make an INBOX, which a first peer pull must not find)."""
    filters = rules.get(user)
    sp = state_path(user)
    if not os.path.exists(os.path.join(RULES_DIR, f"{user}.dat")):
        try:
            os.unlink(sp)                 # filters given later start from the mail of that time
        except FileNotFoundError:
            pass
        return
    st = load_state(user)
    try:
        now = status(user)
    except RuntimeError:
        return
    if not st or st.get("uidvalidity") != now.get("uidvalidity") or not filters:
        # first sight (or the mailbox was rebuilt): from now on, not the mail already there
        # (nor when the filters run again: what they match now counts as done)
        st = {"uidvalidity": now.get("uidvalidity"), "last": now.get("uidnext", 1) - 1, "hits": {}, "seed": True}
    else:
        if "hits" not in st:                 # a state from before the filters ran again
            st.update(hits={}, seed=True)
        for uid in uids(user, "INBOX", st["last"] + 1):
            try:
                msg = Message(fetch(user, "INBOX", uid), flags_of(user, "INBOX", uid))
                if is_expanded_copy(user, msg):
                    st["last"] = uid             # an expanded message put back: filtered already
                    continue
                line = approval_reply(user, uid, msg)
                if line:                         # an answer to a request for approval: not for the filters
                    log(f"{user}: {line}")
                    write_status(user, line)
                    st["last"] = uid
                    continue
                key = message_key(msg, st, uid)
                p = plan(filters, msg, st["hits"].get(key, ()))
                try:
                    line = alert_step(user, uid, msg)
                except (OSError, ValueError, TypeError) as e:     # never in the filters' way
                    line = f"uid {uid}: alert: error: {e}"
                if line:
                    log(f"{user}: {line}")
                    write_status(user, line)
                if p:
                    line = act(user, uid, msg, p)
                    remember(st, key, p.keys)
                    log(f"{user}: {line}")
                    write_status(user, line)
            except RuntimeError as e:
                log(f"{user}: uid {uid}: {e}")
                write_status(user, f"uid {uid}: error: {e}")
                break                                # try again next time
            st["last"] = uid
    save_state(user, st)


def load_state(user):
    try:
        with open(state_path(user), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def save_state(user, st):
    sp = state_path(user)
    tmp = sp + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, sp)


def act(user, uid, msg, p, again=False):
    """Do what the filters decided for an INBOX message: the line for the log."""
    where = carry_out(user, "INBOX", uid, p)
    line = f"uid {uid} {one_line(msg.subject)!r}: {', '.join(p.hits)} -> {p.describe()}"
    if again:
        line = "again: " + line
    agent = p.agent
    if agent and again and msg.date and time.time() - msg.date.timestamp() > RERUN_AGENT_AGE:
        line += f"; agent: not asked (mail older than {RERUN_AGENT_AGE // 86400} days)"
        agent = None
    if agent and p.expand:
        # the agent is asked once the message is expanded (or could not be)
        line += "; " + expand_step(user, where, uid, msg, agent=agent)
    elif agent:
        line += "; " + agent_step(user, where, uid if where == "INBOX" else None, msg, agent)
    elif p.expand:
        line += "; " + expand_step(user, where, uid, msg)
    return line


# ---------------------------------------------------------------- the filters again
#
# Every RERUN seconds the filters run again on the INBOX mail that is unread or
# tagged To Do (Thunderbird's $label4, or a tag named todo): so a filter added
# or changed later, a tag set by hand, or a condition that comes true with
# time (age in days) still acts on mail that waits for the user. A filter
# acts on a message once: the store remembers which filters acted on which
# message (by Message-ID) and passes those by, so nothing is copied, answered
# or expanded twice, and what the user undid (read, a tag) stays undone. A
# filter given other actions counts as new. Mail that was there when the
# filters came, or before this was added, counts as done for the filters of
# that time. The agent is not asked about mail older than RERUN_AGENT_AGE.

RERUN = float(os.environ.get("MAILHUB_RULES_RERUN", "900"))
RERUN_MAX = 500                       # messages a user's pass looks at (the newest)
RERUN_AGENT_AGE = 2 * 86400
TODO_TAGS = ("$label4", "todo")
HITS_KEEP = 5000


def message_key(msg, st, uid):
    return msg.header("Message-ID").strip() or f"uid {st.get('uidvalidity')}/{uid}"


def remember(st, key, fkeys):
    if not fkeys:
        return
    hits = st.setdefault("hits", {})
    hits[key] = sorted(set(hits.pop(key, [])) | set(fkeys))
    while len(hits) > HITS_KEEP:
        hits.pop(next(iter(hits)))


def waiting(user, last):
    """INBOX uids up to last that are unread or tagged To Do."""
    q = ["("] + ["UNSEEN"] + sum((["OR", "KEYWORD", t] for t in TODO_TAGS), []) + [")"]
    out = doveadm("search", "-u", user, "mailbox", "INBOX", "uid", f"1:{last}", *q, check=False).stdout.decode()
    return sorted({int(l.split()[1]) for l in out.splitlines() if len(l.split()) == 2 and l.split()[1].isdigit()})


def rerun_user(user, rules):
    """Run the filters again on the user's waiting INBOX mail."""
    filters = rules.get(user)
    st = load_state(user)
    if not filters or not st or not st.get("last"):
        return
    try:
        if status(user).get("uidvalidity") != st.get("uidvalidity"):
            return                              # the next process_user starts afresh
    except RuntimeError:
        return
    seed = st.get("seed") or "hits" not in st
    st.setdefault("hits", {})
    for uid in waiting(user, st["last"])[-RERUN_MAX:]:
        try:
            msg = Message(fetch(user, "INBOX", uid), flags_of(user, "INBOX", uid))
            key = message_key(msg, st, uid)
            p = plan(filters, msg, st["hits"].get(key, ()))
            if not p:
                continue
            if seed:
                remember(st, key, p.keys)
                continue
            remember(st, key, p.keys)           # first: if acting fails half-way, it is not repeated
            save_state(user, st)
            line = act(user, uid, msg, p, again=True)
            log(f"{user}: {line}")
            write_status(user, line)
        except RuntimeError as e:
            log(f"{user}: again: uid {uid}: {e}")
            write_status(user, f"again: uid {uid}: error: {e}")
            break
    st.pop("seed", None)
    save_state(user, st)


def inbox_stamp(user):
    d = os.path.join(MAIL_ROOT, user, "Maildir")
    out = []
    for sub in ("new", "cur"):
        try:
            out.append(os.stat(os.path.join(d, sub)).st_mtime_ns)
        except FileNotFoundError:
            out.append(0)
    return tuple(out)


def serve():
    rules = Rules()
    seen, last_full, last_rerun = {}, 0, 0
    log("watching the users' INBOX" + (f"; the filters run again every {RERUN:g} s on unread and To Do mail"
                                         if RERUN > 0 else ""))
    while True:
        full = time.time() - last_full > 60
        again = RERUN > 0 and time.time() - last_rerun > RERUN
        for user in users():
            stamp = inbox_stamp(user)
            if full or again or seen.get(user) != stamp or rules_changed(rules, user):
                try:
                    process_user(user, rules)
                except Exception as e:                # one user's trouble must not stop the rest
                    log(f"{user}: {e!r}")
                seen[user] = stamp
            if again:
                try:
                    rerun_user(user, rules)
                except Exception as e:
                    log(f"{user}: again: {e!r}")
        if again:
            last_rerun = time.time()
        try:
            agent_results()
        except Exception as e:
            log(f"agent results: {e!r}")
        try:
            approvals()
        except Exception as e:
            log(f"approvals: {e!r}")
        try:
            expand_results()
            act_results()
        except Exception as e:
            log(f"expand results: {e!r}")
        try:
            export_filters(refresh_folders=full)
        except Exception as e:
            log(f"filters for the desktop: {e!r}")
        if full:
            last_full = time.time()
        time.sleep(POLL)


def rules_changed(rules, user):
    path = os.path.join(RULES_DIR, f"{user}.dat")
    try:
        m = os.stat(path).st_mtime
    except FileNotFoundError:
        return user in rules.cache
    c = rules.cache.get(user)
    return not c or c[0] != m


# ---------------------------------------------------------------- command line

def cmd_check(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        filters = parse_filters(f.read())
    active = [f for f in filters if f.enabled and f.incoming]
    print(f"{len(filters)} filters, {len(active)} enabled for incoming mail")
    bad = [f for f in filters if f.problems]
    for f in bad:
        print(f"  {f.name}{'' if f.enabled else ' (disabled)'}:")
        for pr in f.problems:
            print(f"    {pr}")
    return 0


def cmd_test(user, mailbox, limit, apply_too, show_all):
    rules = Rules()
    filters = rules.get(user)
    if not filters:
        print(f"no filters for {user} ({os.path.join(RULES_DIR, user + '.dat')})")
        return 1
    found = uids(user, mailbox)
    if limit:
        found = found[-limit:]
    counts = {}
    st = load_state(user) if apply_too else None
    for uid in found:
        msg = Message(fetch(user, mailbox, uid), flags_of(user, mailbox, uid), mailbox)
        p = plan(filters, msg)
        for h in p.hits:
            counts[h] = counts.get(h, 0) + 1
        if p or show_all:
            print(f"uid {uid} {one_line(msg.subject, 60)!r} <{one_line(msg.header('From'), 40)}>: "
                  + (f"{', '.join(p.hits)} -> {p.describe()}" if p else "no filter"))
        if p and apply_too:
            carry_out(user, mailbox, uid, p)
            if st is not None:                  # the filters running again pass it by
                remember(st, message_key(msg, st, uid), p.keys)
    if st is not None:
        save_state(user, st)
    print(f"{len(found)} messages; " + (", ".join(f"{n} x {h}" for h, n in sorted(counts.items(), key=lambda x: -x[1]))
                                         or "no filter hit"))
    return 0


def main():
    ap = argparse.ArgumentParser(prog="mailhub-rules")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("export", help="write the spool's filters/ for the desktop's Thunderbird once")
    c = sub.add_parser("check")
    c.add_argument("file")
    r = sub.add_parser("rerun", help="run the filters again on unread and To Do INBOX mail now")
    r.add_argument("user", nargs="*")
    for name in ("test", "apply"):
        t = sub.add_parser(name)
        t.add_argument("user")
        t.add_argument("mailbox", nargs="?", default="INBOX")
        t.add_argument("--limit", type=int, default=0)
        if name == "test":
            t.add_argument("--all", action="store_true", help="list messages no filter hits, too")
    a = ap.parse_args()
    if a.cmd == "serve":
        serve()
    elif a.cmd == "export":
        export_filters(refresh_folders=True)
    elif a.cmd == "check":
        sys.exit(cmd_check(a.file))
    elif a.cmd == "rerun":
        rules = Rules()
        for user in a.user or users():
            rerun_user(user, rules)
    else:
        sys.exit(cmd_test(a.user, a.mailbox, a.limit, a.cmd == "apply", getattr(a, "all", False)))


if __name__ == "__main__":
    main()
