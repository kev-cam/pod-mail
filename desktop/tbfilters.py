#!/usr/bin/python3
# mailhub desktop: the hub users' filters in the desktop's Thunderbird, for its
# Message Filters editor.
#   mailhub-tbfilters needed    exit 0 if Thunderbird must be stopped to bring them in
#   mailhub-tbfilters apply     bring them in (Thunderbird must not be running)
#
# The store keeps, in the spool, filters/USER.dat (a user's filters, their
# folders pointed at the account below) and filters/USER.json (the account's
# host, name and folders). For each, every profile gets an account
# "Hub filters: USER": a local account (like Local Folders) that never gets
# mail, so Thunderbird never runs these filters itself; its folders are the
# user's mailboxes on the hub (empty here), for the editor's folder lists.
# Its filter file is the hub's copy; what is changed in the editor is copied
# back to the hub by the admin service, which finds the files in
# ~/.mailhub-tbfilters.json ("populated": the copy last put there, so that an
# unchanged file is not copied back). A change on the hub (a file uploaded in
# the admin UI) needs Thunderbird stopped, as it reads its filters at start;
# `needed` says when. An account whose user is no longer listed goes.
# Every profile also gets, once, a local account "Mail hub" at the top of the
# folder list, whose Inbox holds a welcome message: how to reach the admin
# pages, the first steps, and where the rest is (see welcome()). The hub's
# addresses come from deploy/install.sh (MAILHUB_HELP_*). Deleting the
# message or the account is for good: it comes back only with a new
# WELCOME_VERSION.
# Settings only: no password is read or written. Part of pod-mail, GPLv3.
import email.utils
import glob
import time
import hashlib
import json
import os
import re
import shutil
import sys

SPOOL = os.environ.get("MAILHUB_SPOOL", "/var/spool/mailhub")
TBDIR = os.environ.get("MAILHUB_TBDIR", os.path.expanduser("~/.thunderbird"))
STATE = os.environ.get("MAILHUB_TBFILTERS_STATE",
                       os.path.join(os.path.dirname(os.path.abspath(TBDIR)), ".mailhub-tbfilters.json"))
PREF_RE = re.compile(r'^user_pref\("([^"]+)",\s*(.*)\);\s*$')
USER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MARK = "mailhub_filters"            # mail.server.KEY.mailhub_filters = the hub user
WMARK = "mailhub_welcome"           # mail.server.KEY.mailhub_welcome: the "Mail hub" account
WELCOME_VERSION = 1                 # raise when the text changes enough to send it again
WELCOME_HOST = "hub-help"


class Prefs:
    """prefs.js kept line by line, so everything not touched stays as it was."""

    def __init__(self, path):
        self.path = path
        with open(path, encoding="utf-8") as f:
            self.lines = f.read().splitlines()
        self.index, self.values = {}, {}
        for i, line in enumerate(self.lines):
            m = PREF_RE.match(line)
            if m:
                try:
                    self.values[m.group(1)] = json.loads(m.group(2))
                    self.index[m.group(1)] = i
                except ValueError:
                    pass
        self.changed = False

    def get(self, k, default=None):
        return self.values.get(k, default)

    def set(self, k, v):
        if k in self.values and self.values[k] == v and type(self.values[k]) is type(v):
            return
        line = f"user_pref({json.dumps(k)}, {json.dumps(v)});"
        if k in self.index:
            self.lines[self.index[k]] = line
        else:
            self.index[k] = len(self.lines)
            self.lines.append(line)
        self.values[k] = v
        self.changed = True

    def delete(self, k):
        if k in self.index:
            self.lines[self.index.pop(k)] = None
            del self.values[k]
            self.changed = True

    def save(self):
        if not self.changed:
            return False
        tmp = self.path + ".mailhub-tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(l for l in self.lines if l is not None) + "\n")
        os.replace(tmp, self.path)
        return True

    def keys(self, kind):
        """The NAMEs of mail.KIND.NAME.* prefs."""
        out = set()
        for k in self.values:
            m = re.match(rf"^mail\.{kind}\.([A-Za-z0-9_]+)\.", k)
            if m:
                out.add(m.group(1))
        return out

    def accounts(self):
        return [a for a in str(self.get("mail.accountmanager.accounts", "")).split(",") if a]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def exports():
    """{user: (meta, filter file bytes)} from the spool."""
    out = {}
    for j in sorted(glob.glob(os.path.join(SPOOL, "filters", "*.json"))):
        try:
            with open(j, encoding="utf-8") as f:
                meta = json.load(f)
            with open(j[:-5] + ".dat", "rb") as f:
                data = f.read()
        except (OSError, ValueError):
            continue
        user = meta.get("user")
        if (not isinstance(user, str) or not USER_RE.match(user) or meta.get("host") != f"hub-{user}"
                or sha(data) != meta.get("sha")):
            continue                     # half written, or not ours: next time
        out[user] = (meta, data)
    return out


def profiles():
    return sorted(os.path.dirname(p) for p in glob.glob(os.path.join(TBDIR, "*", "prefs.js")))


def hub_servers(prefs):
    """{user: server key} of the "Hub filters" accounts in a profile."""
    return {prefs.get(f"mail.server.{k}.{MARK}"): k for k in prefs.keys("server")
            if isinstance(prefs.get(f"mail.server.{k}.{MARK}"), str)}


def server_dir(profile, prefs, key):
    rel = prefs.get(f"mail.server.{key}.directory-rel", "")
    if isinstance(rel, str) and rel.startswith("[ProfD]"):
        d = os.path.join(profile, rel[len("[ProfD]"):])
        if os.path.realpath(d).startswith(os.path.realpath(profile) + os.sep):
            return d
    return None


def read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
        if not isinstance(st.get("accounts"), dict):
            st = {"accounts": {}}
    except (OSError, ValueError, AttributeError):
        st = {"accounts": {}}
    if not isinstance(st.get("welcome"), dict):
        st["welcome"] = {}
    return st


def save_state(st):
    new = json.dumps(st, indent=1, sort_keys=True) + "\n"
    try:
        with open(STATE, encoding="utf-8") as f:
            if f.read() == new:
                return
    except FileNotFoundError:
        pass
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(new)
    os.chmod(tmp, 0o644)
    os.replace(tmp, STATE)


def filter_file(profile, prefs, key):
    d = server_dir(profile, prefs, key)
    return os.path.join(d, "msgFilterRules.dat") if d else None


def needed():
    """What would need Thunderbird stopped; [] if nothing. Records, on the
    way, a file the editor made equal to the hub's copy as the one put there."""
    ex, st, why = exports(), load_state(), []
    for profile in profiles():
        pname = os.path.basename(profile)
        try:
            prefs = Prefs(os.path.join(profile, "prefs.js"))
        except OSError:
            continue
        have = hub_servers(prefs)
        for user in sorted(set(have) - set(ex)):
            why.append(f"{pname}: {user} is no longer a hub user")
        for user, (meta, data) in ex.items():
            key = have.get(user)
            if not key:
                why.append(f"{pname}: no account for {user} yet")
                continue
            path = filter_file(profile, prefs, key)
            entry = st["accounts"].get(f"{pname}/{user}", {})
            now = read(path) if path else None
            if now is not None and sha(now) == meta["sha"]:
                if entry.get("populated") != meta["sha"]:
                    entry["populated"] = meta["sha"]
                    st["accounts"][f"{pname}/{user}"] = entry
            elif meta["sha"] != entry.get("populated"):
                why.append(f"{pname}: {user}'s filters changed on the hub")
        if st["welcome"].get(pname, 0) < WELCOME_VERSION:
            why.append(f"{pname}: the welcome message is not there yet")
    save_state(st)
    return why


def make_folders(d, folders):
    """Empty local folders (mbox files; NAME.sbd holds the subfolders of NAME)."""
    for f in folders:
        parts = [p for p in f.split("/") if p and p not in (".", "..")]
        if not parts:
            continue
        where = d
        for p in parts[:-1]:
            if not os.path.exists(os.path.join(where, p)):
                open(os.path.join(where, p), "a").close()
            where = os.path.join(where, p + ".sbd")
            os.makedirs(where, exist_ok=True)
        if not os.path.exists(os.path.join(where, parts[-1])):
            open(os.path.join(where, parts[-1]), "a").close()


def add_account(prefs, meta, mark=MARK):
    taken = prefs.keys("server")
    n = 1
    while f"server{n}" in taken:
        n += 1
    key = f"server{n}"
    accounts = prefs.accounts()
    n = 1
    while f"account{n}" in accounts or f"account{n}" in prefs.keys("account"):
        n += 1
    acct = f"account{n}"
    host = meta["host"]
    prefs.set(f"mail.server.{key}.type", "none")
    prefs.set(f"mail.server.{key}.hostname", host)
    prefs.set(f"mail.server.{key}.userName", "nobody")
    prefs.set(f"mail.server.{key}.name", meta["name"])
    prefs.set(f"mail.server.{key}.directory-rel", f"[ProfD]Mail/{host}")
    prefs.set(f"mail.server.{key}.{mark}", meta["user"] if mark == MARK else True)
    prefs.set(f"mail.account.{acct}.server", key)
    prefs.set("mail.accountmanager.accounts", ",".join(accounts + [acct]))
    return key


def remove_account(profile, prefs, key):
    d = server_dir(profile, prefs, key)
    accounts = prefs.accounts()
    mine = [a for a in prefs.keys("account") if prefs.get(f"mail.account.{a}.server") == key]
    for k in [k for k in prefs.values if k.startswith(f"mail.server.{key}.")]:
        prefs.delete(k)
    for a in mine:
        for k in [k for k in prefs.values if k.startswith(f"mail.account.{a}.")]:
            prefs.delete(k)
    prefs.set("mail.accountmanager.accounts", ",".join(a for a in accounts if a not in mine))
    if d and os.path.isdir(d):
        shutil.rmtree(d)


def write_file(path, data):
    old = read(path)
    if old == data:
        return False
    if old is not None:
        with open(path + ".mailhub-prev", "wb") as f:   # the copy it replaced, just in case
            f.write(old)
    tmp = path + ".mailhub-tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return True


def where(pub, default):
    """(address, only on the hub's machine?) of a published port."""
    pub = pub if pub is not None else default
    if not pub:
        return None, False
    host = pub.rsplit(":", 1)[0] if ":" in pub else ""
    return pub, host in ("127.0.0.1", "localhost", "[::1]", "::1")


def welcome():
    """The welcome message's text (plain text, for the Inbox of "Mail hub")."""
    env = os.environ.get
    name, machine = env("MAILHUB_HELP_NAME") or "mailhub", env("MAILHUB_HELP_HOST") or "the hub's machine"
    owner = env("MAILHUB_HELP_USER") or "the hub's owner"
    admin, admin_local = where(env("MAILHUB_HELP_ADMIN"), "127.0.0.1:10180")
    imap, imap_local = where(env("MAILHUB_HELP_IMAP"), "127.0.0.1:10143")
    desk, desk_local = where(env("MAILHUB_HELP_DESKTOP"), "127.0.0.1:2222")
    if admin:
        outside = (f"On {machine} itself they are at http://{admin}/ too; they are not open to the\n"
                   f"rest of the network, so from elsewhere use them here, in this desktop."
                   if admin_local else f"From other machines they are at http://{admin}/")
    else:
        outside = "This hub was installed without the admin pages (MAILHUB_ADMIN_PUBLISH empty)."
    if imap:
        imap_text = (f"Other mail programs read the hub's mailboxes over IMAP at {imap}"
                     + (f",\nwhich is open on {machine} only." if imap_local else ".")
                     + "\nThere is no encryption on it yet, so keep it to machines you trust.\n"
                     "The login is the hub user's name and password (Users page).")
    else:
        imap_text = "IMAP is not published outside the hub on this installation."
    desk_text = (f"This desktop is reached with Xpra over ssh as user tb at {desk}"
                 + (f" (on {machine} only)." if desk_local else ".") if desk else "")
    return f"""\
Welcome to your mail hub.

This Thunderbird runs inside the pod-mail hub "{name}" on {machine}
(installed for {owner}). This message lives only in the "Mail hub" folders
here; delete it whenever you like, it does not come back.


THE ADMIN PAGES

Open them with this link:  http://127.0.0.1:8080/
(it opens Firefox, in this desktop), or with "Mail hub admin" in the
session's menu. Chromium, the desktop's other browser, has them as its home
page. {outside}

On a new hub, sign in as user admin with the password admin, then change the
password on the Password page: no outside account fetches until you do.


FIRST STEPS (the links along the top of the admin pages)

Users         the hub's mail users and their passwords. Each has a mailbox on
              the hub. They are not accounts on the machine.
Accounts      the outside mailboxes the hub collects from. "Import from
              Thunderbird" copies the settings (never the passwords) from a
              Thunderbird; "Thunderbird relay" has this Thunderbird fetch an
              account and hand each message to the hub instead.
Rules         each user's filters, in Thunderbird's own format (FiltaQuilla's
              conditions and actions included). Edit them here in Thunderbird
              too: Tools > Message Filters, account "Hub filters: USER".
Agent         the mail agent (Claude) for a user: its instructions, who
              approves its replies (on the page or by email), the time zone.
              Sign Claude in with "Claude sign-in" in the session's menu.
Desktop keys  the ssh keys that may open this desktop.
Password      your own admin password.


TAGS THE HUB ACTS ON (set by filters, or by hand)

Agent         the agent may answer the message.
Agent draft   the agent drafts an answer that waits for approval.
Agent sort    the agent only files and tags the message (and records the job it
              offers, with Track job offers): it never answers it.
Expand        the hub opens the message's links in Chromium and puts what it
              finds into the message. Sign in to the site in Chromium first.


READING THE MAIL ELSEWHERE

{imap_text}
{desk_text}


MORE

The admin pages say what each part is doing (fetching, sending, the agent).
The full description: https://github.com/kev-cam/pod-mail#readme
"""


def welcome_server(prefs):
    for k in prefs.keys("server"):
        if prefs.get(f"mail.server.{k}.{WMARK}"):
            return k
    return None


def mbox_message(text):
    now = time.time()
    body = "\n".join((">" + l) if re.match(r"^>*From ", l) else l for l in text.splitlines())
    head = [f"From - {time.strftime('%a %b %d %H:%M:%S %Y', time.gmtime(now))}",
            "X-Mozilla-Status: 0000", "X-Mozilla-Status2: 00000000",
            f"Date: {email.utils.formatdate(now, localtime=False)}",
            f"From: Mail hub <mailhub@{WELCOME_HOST}.invalid>",
            "To: you",
            "Subject: Welcome to your mail hub: the admin pages and first steps",
            f"Message-ID: <welcome-{WELCOME_VERSION}-{int(now)}@{WELCOME_HOST}.invalid>",
            "MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8",
            "Content-Transfer-Encoding: 8bit"]
    return ("\n".join(head) + "\n\n" + body + "\n\n").encode("utf-8")


def add_welcome(profile, prefs, st):
    """Put the welcome message in the profile's "Mail hub" Inbox, making the
    account (first in the folder list) if need be; once per version."""
    pname = os.path.basename(profile)
    if st["welcome"].get(pname, 0) >= WELCOME_VERSION:
        return None
    key = welcome_server(prefs)
    if not key:
        key = add_account(prefs, {"host": WELCOME_HOST, "name": "Mail hub", "user": None}, mark=WMARK)
        accounts = prefs.accounts()          # the new one goes to the top
        prefs.set("mail.accountmanager.accounts", ",".join([accounts[-1]] + accounts[:-1]))
    d = server_dir(profile, prefs, key)
    if not d:
        return f"{pname}: Mail hub: its folder is outside the profile; left alone"
    os.makedirs(d, exist_ok=True)
    make_folders(d, ["Inbox", "Trash"])
    inbox = os.path.join(d, "Inbox")
    with open(inbox, "ab") as f:
        if f.tell():
            f.write(b"\n")
        f.write(mbox_message(welcome()))
    try:
        os.unlink(inbox + ".msf")           # Thunderbird reads the folder again
    except FileNotFoundError:
        pass
    st["welcome"][pname] = WELCOME_VERSION
    return f"{pname}: the welcome message is in Mail hub's Inbox"


def apply():
    ex, st, report = exports(), load_state(), []
    seen = set()
    for profile in profiles():
        pname = os.path.basename(profile)
        prefs = Prefs(os.path.join(profile, "prefs.js"))
        have = hub_servers(prefs)
        for user in sorted(set(have) - set(ex)):
            remove_account(profile, prefs, have.pop(user))
            st["accounts"].pop(f"{pname}/{user}", None)
            report.append(f"{pname}: removed Hub filters: {user}")
        for user, (meta, data) in sorted(ex.items()):
            key = have.get(user)
            new = not key
            if new:
                key = add_account(prefs, meta)
                report.append(f"{pname}: added {meta['name']}")
            prefs.set(f"mail.server.{key}.name", meta["name"])
            d = server_dir(profile, prefs, key)
            if not d:
                report.append(f"{pname}: {meta['name']}: its folder is outside the profile; left alone")
                continue
            os.makedirs(d, exist_ok=True)
            make_folders(d, meta.get("folders") or [])
            path = os.path.join(d, "msgFilterRules.dat")
            entry = st["accounts"].setdefault(f"{pname}/{user}", {})
            if new or entry.get("populated") != meta["sha"]:
                if write_file(path, data):
                    report.append(f"{pname}: {user}'s filters brought in from the hub")
                entry["populated"] = meta["sha"]
            entry.update({"user": user, "profile": pname, "server": key,
                          "file": os.path.relpath(path, TBDIR)})
            seen.add(f"{pname}/{user}")
        line = add_welcome(profile, prefs, st)
        if line:
            report.append(line)
        prefs.save()
    for k in [k for k in st["accounts"] if k not in seen]:
        del st["accounts"][k]
    save_state(st)
    return report


def main():
    cmd = sys.argv[1:2]
    if cmd == ["needed"]:
        why = needed()
        for w in why:
            print(w)
        sys.exit(0 if why else 1)
    if cmd == ["apply"]:
        for line in apply():
            print(line)
        return
    sys.exit("usage: mailhub-tbfilters needed|apply")


if __name__ == "__main__":
    main()
