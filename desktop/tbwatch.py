#!/usr/bin/python3
# mailhub desktop: deliver the mail the desktop's Thunderbird keeps into the hub.
#   mailhub-tbwatch [WATCH_JSON]
#
# Runs as tb beside Thunderbird. mailhub-relay-apply sets each relayed
# account to keep its messages on this computer, one file each (Maildir),
# and writes WATCH_JSON (default ~/.mailhub-watch.json):
#
#   {"watch": [{"profile": "...", "server": "server4", "label": "...",
#               "dir": "/home/tb/.thunderbird/x/ImapMail/imap.gmail.com",
#               "deliver": "simguru"}]}
#
# Each message file in one of those folders is delivered once, by LMTP, to
# the hub user, into the folder of the same name (Gmail's INBOX to INBOX,
# Sent Mail to Sent, labels to folders of the same name; All Mail, Important,
# Starred, Spam, Trash and Drafts are left out). New messages are seen at
# once through the event log that Thunderbird's preloaded libmailhub-tbwatch
# writes (MAILHUB_TBWATCH_LOG); the folders are also scanned at start and
# every few minutes, so nothing is missed while this was not running.
# A message is delivered once per folder (by Message-ID, or by its contents
# when it has none), however often Thunderbird downloads it again. Messages
# dated more than a day before they are delivered (the history Thunderbird
# fetches first) carry X-Mailhub-Backfill: yes, so an auto-responder can
# leave them alone.
import email.parser
import email.policy
import email.utils
import hashlib
import json
import os
import re
import smtplib
import sqlite3
import sys
import time

HOME = os.path.expanduser("~")
WATCH = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HOME, ".mailhub-watch.json")
LOG = os.environ.get("MAILHUB_TBWATCH_LOG", os.path.join(HOME, ".mailhub-tbwatch.log"))
DB = os.environ.get("MAILHUB_TBWATCH_DB", os.path.join(HOME, ".mailhub-tbwatch.db"))
STATUS = os.environ.get("MAILHUB_TBWATCH_STATUS", os.path.join(HOME, ".mailhub-tbwatch-status"))
LMTP_HOST = os.environ.get("MAILHUB_STORE_HOST", "store")
LMTP_PORT = int(os.environ.get("MAILHUB_LMTP_PORT", "24"))
SCAN_EVERY = int(os.environ.get("MAILHUB_TBWATCH_SCAN", "300"))
POLL = float(os.environ.get("MAILHUB_TBWATCH_POLL", "2"))
BACKFILL_AGE = 86400

GMAIL_TOPS = ("[Gmail]", "[Google Mail]")
GMAIL_SENT = ("Sent Mail",)
GMAIL_SKIP = ("All Mail", "Important", "Starred", "Spam", "Trash", "Bin", "Drafts", "Chats")
ATEXT = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+$")


def log(*a):
    print("mailhub-tbwatch:", *a, file=sys.stderr, flush=True)


def folder_of(server_dir, path):
    """The hub folder for a message file, or None to leave it out."""
    rel = os.path.relpath(path, server_dir)
    parts = rel.split(os.sep)
    if len(parts) < 3 or parts[-2] not in ("cur", "new") or parts[0] == ".." or parts[-1].startswith("."):
        return None
    names = []
    for p in parts[:-2]:
        names.append(p[:-4] if p.endswith(".sbd") else p)
    if names[0].upper() == "INBOX" and len(names) == 1:
        return "INBOX"
    if names[0] in GMAIL_TOPS:
        if len(names) == 2 and names[1] in GMAIL_SENT:
            return "Sent"
        if len(names) == 2 and names[1] in GMAIL_SKIP:
            return None
        names = names[1:] or names
    return "/".join(names)


def recipient(user, folder):
    if folder == "INBOX":
        return user
    local = f"{user}+{folder}"
    if ATEXT.match(local) and ".." not in local and not local.endswith("."):
        return local
    return '"' + local.replace("\\", "\\\\").replace('"', '\\"') + '"'


class Watcher:
    def __init__(self):
        self.db = sqlite3.connect(DB)
        self.db.execute("CREATE TABLE IF NOT EXISTS done (user TEXT, folder TEXT, key TEXT, "
                        "PRIMARY KEY (user, folder, key))")
        self.db.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY)")
        self.db.commit()
        self.watch, self.watch_mtime = [], None
        self.delivered = int(self.db.execute("SELECT count(*) FROM done").fetchone()[0])
        self.last, self.error = "", ""

    def load_watch(self):
        try:
            m = os.stat(WATCH).st_mtime
        except FileNotFoundError:
            m = None
        if m == self.watch_mtime:
            return False
        self.watch_mtime = m
        try:
            with open(WATCH, encoding="utf-8") as f:
                w = json.load(f).get("watch", [])
            self.watch = [x for x in w if isinstance(x.get("dir"), str) and isinstance(x.get("deliver"), str)]
        except (FileNotFoundError, ValueError) as e:
            if m is not None:
                log(f"cannot read {WATCH}: {e}")
            self.watch = []
        log("watching " + (", ".join(f"{x.get('label', x['dir'])} -> {x['deliver']}" for x in self.watch) or "nothing"))
        return True

    def entry_for(self, path):
        for w in self.watch:
            d = w["dir"].rstrip("/") + "/"
            if path.startswith(d):
                return w
        return None

    def status(self):
        tmp = STATUS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(f"when={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
                    f"watching={len(self.watch)}\ndelivered={self.delivered}\n"
                    f"last={self.last}\nerror={self.error}\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, STATUS)

    def handle(self, path):
        """Deliver one message file if it is new. False if delivery failed (try again later)."""
        if self.db.execute("SELECT 1 FROM files WHERE path=?", (path,)).fetchone():
            return True
        w = self.entry_for(path)
        if not w:
            return True
        folder = folder_of(w["dir"], path)
        if folder is None:
            self.remember(path)
            return True
        try:
            with open(path, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            return True                    # gone again (moved or deleted)
        data = clean(data)
        head = email.parser.BytesHeaderParser(policy=email.policy.compat32).parsebytes(data)
        mid = (head.get("Message-ID") or "").strip()
        key = "id:" + mid if mid else "sha256:" + hashlib.sha256(data).hexdigest()
        user = w["deliver"]
        if self.db.execute("SELECT 1 FROM done WHERE user=? AND folder=? AND key=?", (user, folder, key)).fetchone():
            self.remember(path)
            return True
        extra = [f"X-Mailhub-Source: thunderbird {w.get('profile', '')}/{w.get('server', '')}",
                 f"X-Mailhub-Account: {one_line(w.get('label', ''))}",
                 f"X-Mailhub-Folder: {one_line(os.path.relpath(os.path.dirname(os.path.dirname(path)), w['dir']).replace('.sbd', ''))}",
                 f"X-Mailhub-Recipient: {user}"]
        if is_old(head.get("Date")):
            extra.append("X-Mailhub-Backfill: yes")
        msg = ("\r\n".join(extra) + "\r\n").encode() + data
        sender = email.utils.parseaddr(head.get("Return-Path") or head.get("From") or "")[1]
        try:
            where = lmtp_deliver(user, folder, sender, msg)
        except (OSError, smtplib.SMTPException, RuntimeError) as e:
            self.error = f"{folder}: {e}"
            log(f"delivery of {path} failed: {e}")
            return False
        self.db.execute("INSERT OR IGNORE INTO done VALUES (?,?,?)", (user, folder, key))
        self.remember(path)
        self.delivered += 1
        self.last = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {user}/{where}"
        self.error = ""
        return True

    def remember(self, path):
        self.db.execute("INSERT OR IGNORE INTO files VALUES (?)", (path,))
        self.db.commit()

    def scan(self):
        ok = True
        for w in self.watch:
            for root, dirs, files in os.walk(w["dir"]):
                dirs.sort()
                if os.path.basename(root) not in ("cur", "new"):
                    continue
                for name in sorted(files):
                    ok = self.handle(os.path.join(root, name)) and ok
        return ok

    def events(self):
        """Paths from the event log; the log is moved aside first, so lines
        written meanwhile go to a new one."""
        work = LOG + ".work"
        if not os.path.exists(work):
            try:
                if os.path.getsize(LOG) == 0:
                    return True
                os.replace(LOG, work)
            except FileNotFoundError:
                return True
        with open(work, encoding="utf-8", errors="surrogateescape") as f:
            paths = [l.rstrip("\n") for l in f if l.strip()]
        ok = True
        for p in paths:
            ok = self.handle(p) and ok
        os.unlink(work)
        return ok

    def run(self):
        next_scan = 0
        while True:
            changed = self.load_watch()
            now = time.time()
            if changed or now >= next_scan:
                ok = self.scan()
                next_scan = now + (SCAN_EVERY if ok else 30)
                self.status()
            elif os.path.exists(LOG) or os.path.exists(LOG + ".work"):
                before = self.delivered
                if not self.events():
                    next_scan = min(next_scan, now + 30)
                if self.delivered != before or self.error:
                    self.status()
            time.sleep(POLL)


def one_line(s):
    return re.sub(r"[\r\n]+", " ", str(s))


def clean(data):
    """The message as sent: without a leading mbox From line or Thunderbird's
    own status headers."""
    if data.startswith(b"From "):
        data = data.split(b"\n", 1)[1] if b"\n" in data else b""
    end = re.search(rb"\r?\n\r?\n", data)
    head, body = (data[:end.start()], data[end.start():]) if end else (data, b"")
    lines = re.split(rb"\r?\n", head)
    out, skip = [], False
    for line in lines:
        if line[:1] in (b" ", b"\t"):
            if not skip:
                out.append(line)
            continue
        skip = line.lower().startswith((b"x-mozilla-status:", b"x-mozilla-status2:", b"x-mozilla-keys:"))
        if not skip:
            out.append(line)
    return b"\r\n".join(out) + body


def is_old(date):
    try:
        t = email.utils.parsedate_to_datetime(date).timestamp()
    except (TypeError, ValueError, IndexError):
        return False
    return time.time() - t > BACKFILL_AGE


def lmtp_deliver(user, folder, sender, data):
    """Deliver into user's folder; a folder the store refuses gets INBOX."""
    with smtplib.LMTP(LMTP_HOST, LMTP_PORT, timeout=60) as s:
        s.ehlo_or_helo_if_needed()
        for rcpt in ([recipient(user, folder), user] if folder != "INBOX" else [user]):
            code, resp = s.mail(sender)
            if code != 250:
                raise RuntimeError(f"MAIL refused: {code} {resp!r}")
            code, resp = s.docmd("RCPT", f"TO:<{rcpt}>")
            if code in (250, 251):
                code, resp = s.data(data)
                if code != 250:
                    raise RuntimeError(f"DATA refused: {code} {resp!r}")
                return folder if rcpt != user or folder == "INBOX" else "INBOX"
            log(f"store refused {rcpt}: {code} {resp!r}")
            s.rset()
        raise RuntimeError(f"store refused {user}: {code} {resp!r}")


def main():
    w = Watcher()
    w.load_watch()
    w.run()


if __name__ == "__main__":
    main()
