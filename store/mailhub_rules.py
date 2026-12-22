#!/usr/bin/python3
# mailhub store: run Thunderbird message filters (with FiltaQuilla's
# conditions) on the hub, on each user's new mail.
#
#   mailhub-rules serve              watch every user's INBOX (the store runs this)
#   mailhub-rules check FILE         what a msgFilterRules.dat holds, and what cannot run here
#   mailhub-rules test USER [MAILBOX] [--limit N] [--all]
#                                    which filter each message would hit; nothing is changed
#   mailhub-rules apply USER [MAILBOX] [--limit N]
#                                    run the filters on mail already there (as Thunderbird's
#                                    Run Filters on Folder)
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
# markUnread, markReplied, copyAsRead. A filter with anything else (Reply and
# Forward are next; JavaScript never) is listed by `check`, and a condition
# that cannot run here never matches.
#
# Part of pod-mail, GPLv3 (see LICENSE). The FiltaQuilla conditions follow
# FiltaQuilla (GPLv3, github.com/RealRaven2000/FiltaQuilla).
import argparse
import datetime
import email
import email.header
import email.policy
import email.utils
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse

RULES_DIR = os.environ.get("MAILHUB_RULES_DIR", "/etc/mailhub/rules")
USERS_FILE = os.environ.get("MAILHUB_USERS", "/etc/mailhub/users")
MAIL_ROOT = os.environ.get("MAILHUB_MAIL_ROOT", "/srv/mail")
DOVEADM = os.environ.get("MAILHUB_DOVEADM", "doveadm")
POLL = float(os.environ.get("MAILHUB_RULES_POLL", "2"))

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
    return path or None


class Plan:
    """What the filters decided for one message."""

    def __init__(self):
        self.hits = []             # filter names
        self.add, self.remove = set(), set()
        self.copies = []           # (folder, extra flags)
        self.move = None
        self.skipped = []          # actions that do not run here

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
        return "; ".join(out) or "nothing"


ORDER = {"move": 2, "delete": 2}


def plan(filters, msg):
    p = Plan()
    for f in filters:
        if not f.enabled or not f.incoming or not matches(f, msg):
            continue
        p.hits.append(f.name)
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
    try:
        with open(sp, encoding="utf-8") as f:
            st = json.load(f)
    except (FileNotFoundError, ValueError):
        st = None
    try:
        now = status(user)
    except RuntimeError:
        return
    if not st or st.get("uidvalidity") != now.get("uidvalidity") or not filters:
        # first sight (or the mailbox was rebuilt): from now on, not the mail already there
        st = {"uidvalidity": now.get("uidvalidity"), "last": now.get("uidnext", 1) - 1}
    else:
        for uid in uids(user, "INBOX", st["last"] + 1):
            try:
                msg = Message(fetch(user, "INBOX", uid), flags_of(user, "INBOX", uid))
                p = plan(filters, msg)
                if p:
                    carry_out(user, "INBOX", uid, p)
                    line = f"uid {uid} {one_line(msg.subject)!r}: {', '.join(p.hits)} -> {p.describe()}"
                    log(f"{user}: {line}")
                    write_status(user, line)
            except RuntimeError as e:
                log(f"{user}: uid {uid}: {e}")
                write_status(user, f"uid {uid}: error: {e}")
                break                                # try again next time
            st["last"] = uid
    tmp = sp + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, sp)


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
    seen, last_full = {}, 0
    log("watching the users' INBOX")
    while True:
        full = time.time() - last_full > 60
        for user in users():
            stamp = inbox_stamp(user)
            if full or seen.get(user) != stamp or rules_changed(rules, user):
                try:
                    process_user(user, rules)
                except Exception as e:                # one user's trouble must not stop the rest
                    log(f"{user}: {e!r}")
                seen[user] = stamp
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
    print(f"{len(found)} messages; " + (", ".join(f"{n} x {h}" for h, n in sorted(counts.items(), key=lambda x: -x[1]))
                                         or "no filter hit"))
    return 0


def main():
    ap = argparse.ArgumentParser(prog="mailhub-rules")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    c = sub.add_parser("check")
    c.add_argument("file")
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
    elif a.cmd == "check":
        sys.exit(cmd_check(a.file))
    else:
        sys.exit(cmd_test(a.user, a.mailbox, a.limit, a.cmd == "apply", getattr(a, "all", False)))


if __name__ == "__main__":
    main()
