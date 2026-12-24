#!/usr/bin/python3
# mailhub desktop: hand the hub's outgoing messages to Thunderbird.
#   mailhub-tbsend
#
# Runs as tb beside Thunderbird. The hub (its rules and its agent, or an
# admin approving a draft) puts each message to send in the spool shared
# with the desktop, as SPOOL/send/<id>.json:
#
#   {"id": "...", "user": "simguru", "to": ["a@example.com"],
#    "subject": "Re: ...", "body": "plain text", "reply_to": "<message-id>"}
#
# The Mail hub sender add-on in Thunderbird (tbsend/) asks for the next one
# at http://127.0.0.1:8095/next, sends it with Thunderbird's own compose and
# send, from the account mailhub-relay-apply relays to that hub user (the
# first identity of that account, or the identity whose address is "from"),
# and reports back at /done. The job file then moves to send/sent/ or
# send/failed/ with the outcome. Thunderbird files its copy in the account's
# Sent folder, which the relay delivers to the hub like any other message;
# and a copy of each message sent is put in the hub user's own Sent folder
# here (by LMTP, as the relay delivers), unless the relay has brought it
# already: both go by the relay's record of what it delivered
# (~/.mailhub-tbwatch.db), so it is there once, whether or not the account's
# Sent folder is relayed. SPOOL/status/tbsend.json says when the add-on last
# asked and what was sent or failed last; the admin UI shows it.
import email.message
import email.policy
import email.utils
import glob
import http.server
import json
import os
import re
import smtplib
import sqlite3
import sys
import time

HOME = os.path.expanduser("~")
SPOOL = os.environ.get("MAILHUB_SPOOL", "/var/spool/mailhub")
WATCH = os.environ.get("MAILHUB_WATCH", os.path.join(HOME, ".mailhub-watch.json"))
TBDIR = os.environ.get("THUNDERBIRD_DIR", os.path.join(HOME, ".thunderbird"))
PORT = int(os.environ.get("MAILHUB_TBSEND_PORT", "8095"))
DB = os.environ.get("MAILHUB_TBWATCH_DB", os.path.join(HOME, ".mailhub-tbwatch.db"))
LMTP_HOST = os.environ.get("MAILHUB_STORE_HOST", "store")
LMTP_PORT = int(os.environ.get("MAILHUB_LMTP_PORT", "24"))
SENT = "Sent"
ACTIVE_TIMEOUT = 300
KEEP = 200
PREF = re.compile(r'^user_pref\("([^"]+)",\s*(.*)\);\s*$')


def log(*a):
    print("mailhub-tbsend:", *a, file=sys.stderr, flush=True)


def d(*p):
    return os.path.join(SPOOL, "send", *p)


def prefs_of(profile_dir):
    out = {}
    try:
        lines = open(os.path.join(profile_dir, "prefs.js"), encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in lines:
        m = PREF.match(line)
        if m:
            v = m.group(2).strip()
            try:
                out[m.group(1)] = json.loads(v)
            except ValueError:
                out[m.group(1)] = v
    return out


def identity_from(job, ident):
    """The From of the identity a job is sent from: "Name <address>" (or the address)."""
    try:
        watch = json.load(open(WATCH)).get("watch", [])
    except (OSError, ValueError):
        watch = []
    for w in watch:
        if w.get("deliver") != job.get("user"):
            continue
        p = prefs_of(os.path.join(TBDIR, w.get("profile", "")))
        addr = str(p.get(f"mail.identity.{ident}.useremail", "") or "")
        if addr:
            return email.utils.formataddr((str(p.get(f"mail.identity.{ident}.fullName", "") or ""), addr))
    return job.get("from") or ""


def sent_copy(job, sent):
    """The message as sent, for the hub user's Sent folder (bytes), and its Message-ID."""
    mid = str((sent or {}).get("headerMessageId") or "").strip().strip("<>")
    m = email.message.EmailMessage(policy=email.policy.SMTP)
    m["From"] = job.get("sent_from") or job.get("from") or ""
    to = job.get("to") or []
    m["To"] = ", ".join(to if isinstance(to, list) else [to])
    m["Subject"] = job.get("subject", "")
    m["Date"] = email.utils.formatdate(localtime=False)
    m["Message-ID"] = f"<{mid}>" if mid else email.utils.make_msgid(domain="mailhub.invalid")
    rt = (job.get("reply_to") or "").strip().strip("<>")
    if rt:
        m["In-Reply-To"] = f"<{rt}>"
        m["References"] = f"<{rt}>"
    m["X-Mailhub-Sent-Copy"] = f"mailhub-tbsend {job.get('id', '')}"
    m.set_content(job.get("body", "") or "")
    return m.as_bytes(), m["Message-ID"]


def file_in_sent(job, sent):
    """Put a copy of a sent message in the hub user's Sent folder, once: None, or why not."""
    user = job.get("user")
    if not user or not re.match(r"^[A-Za-z0-9._-]+$", user):
        return "no hub user"
    data, mid = sent_copy(job, sent)
    key = "id:" + mid
    db = sqlite3.connect(DB, timeout=30)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS done (user TEXT, folder TEXT, key TEXT, PRIMARY KEY (user, folder, key))")
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM done WHERE user=? AND folder=? AND key=?", (user, SENT, key)).fetchone():
            db.rollback()
            return None                        # the relay brought Thunderbird's own copy already
        frm = email.utils.parseaddr(job.get("sent_from") or "")[1]
        with smtplib.LMTP(LMTP_HOST, LMTP_PORT, timeout=60) as s:
            s.ehlo_or_helo_if_needed()
            code, resp = s.mail(frm)
            if code != 250:
                raise RuntimeError(f"MAIL refused: {code} {resp!r}")
            code, resp = s.docmd("RCPT", f"TO:<{user}+{SENT}>")
            if code not in (250, 251):
                raise RuntimeError(f"the store refused {user}+{SENT}: {code} {resp!r}")
            code, resp = s.data(data)
            if code != 250:
                raise RuntimeError(f"DATA refused: {code} {resp!r}")
        db.execute("INSERT OR IGNORE INTO done VALUES (?,?,?)", (user, SENT, key))
        db.commit()
        return None
    except (OSError, smtplib.SMTPException, RuntimeError, sqlite3.Error) as e:
        try:
            db.rollback()
        except sqlite3.Error:
            pass
        return str(e)[:300]
    finally:
        db.close()


def identity_for(job):
    """(identity id, None) for the job, or (None, why not)."""
    try:
        watch = json.load(open(WATCH)).get("watch", [])
    except (OSError, ValueError):
        watch = []
    entries = [w for w in watch if w.get("deliver") == job.get("user")]
    if not entries:
        return None, f"no Thunderbird account is relayed to hub user {job.get('user')!r}"
    want = (job.get("from") or "").lower()
    for w in entries:
        p = prefs_of(os.path.join(TBDIR, w.get("profile", "")))
        for acct in str(p.get("mail.accountmanager.accounts", "")).split(","):
            acct = acct.strip()
            if not acct or p.get(f"mail.account.{acct}.server") != w.get("server"):
                continue
            ids = [i.strip() for i in str(p.get(f"mail.account.{acct}.identities", "")).split(",") if i.strip()]
            if want:
                for i in ids:
                    if str(p.get(f"mail.identity.{i}.useremail", "")).lower() == want:
                        return i, None
            elif ids:
                return ids[0], None
    if want:
        return None, f"no identity {want!r} in the account relayed to {job.get('user')!r}"
    return None, f"the account relayed to {job.get('user')!r} has no identity"


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1)
    os.chmod(tmp, 0o666)
    os.replace(tmp, path)


def trim(dirname):
    files = sorted(glob.glob(d(dirname, "*.json")), key=os.path.getmtime)
    for f in files[:-KEEP]:
        try:
            os.unlink(f)
        except OSError:
            pass


class State:
    def __init__(self):
        self.polled = None
        self.last = None
        self.sent = 0
        self.failed = 0

    def status(self):
        os.makedirs(os.path.join(SPOOL, "status"), exist_ok=True)
        write_json(os.path.join(SPOOL, "status", "tbsend.json"),
                   {"addon_polled": self.polled, "sent": self.sent, "failed": self.failed,
                    "last": self.last, "queued": len(glob.glob(d("*.json")))})

    def finish(self, name, job, ok, extra):
        job = dict(job, **extra, finished=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        sub = "sent" if ok else "failed"
        write_json(d(sub, name), job)
        try:
            os.unlink(d("active", name))
        except OSError:
            pass
        if ok:
            self.sent += 1
        else:
            self.failed += 1
        self.last = {"id": job.get("id"), "ok": ok, "to": job.get("to"), "subject": job.get("subject"),
                     "error": job.get("error"), "when": job["finished"]}
        log(("sent" if ok else "FAILED"), job.get("id"), job.get("to"), job.get("subject"), job.get("error") or "")
        trim(sub)

    def expire(self):
        for f in glob.glob(d("active", "*.json")):
            if time.time() - os.path.getmtime(f) > ACTIVE_TIMEOUT:
                try:
                    job = json.load(open(f))
                except (OSError, ValueError):
                    job = {}
                at = f" (it was {job['step']})" if job.get("step") else ""
                self.finish(os.path.basename(f), job, False,
                            {"error": f"Thunderbird did not report back within 5 minutes{at}"})

    def next_job(self):
        self.polled = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.expire()
        if glob.glob(d("active", "*.json")):
            return None           # one at a time
        for f in sorted(glob.glob(d("*.json")), key=os.path.getmtime):
            name = os.path.basename(f)
            try:
                job = json.load(open(f))
            except (OSError, ValueError) as e:
                try:
                    os.replace(f, d("failed", name))
                except OSError:
                    pass
                log("unreadable job", name, e)
                continue
            # the job is written again, as tb's own file (the hub's are root's)
            write_json(d("active", name), job)
            os.unlink(f)
            ident, why = identity_for(job)
            if not ident:
                self.finish(name, job, False, {"error": why})
                continue
            job["sent_from"] = identity_from(job, ident)       # for the copy in the hub's Sent
            write_json(d("active", name), job)
            to = job.get("to") or []
            return {"id": job.get("id") or name[:-5], "identity": ident,
                    "to": to if isinstance(to, list) else [to],
                    "subject": job.get("subject", ""), "body": job.get("body", ""),
                    "reply_to": (job.get("reply_to") or "").strip().strip("<>") or None}
        return None

    def step(self, result):
        for f in glob.glob(d("active", "*.json")):
            try:
                job = json.load(open(f))
            except (OSError, ValueError):
                continue
            if (job.get("id") or os.path.basename(f)[:-5]) == result.get("id"):
                job["step"] = str(result.get("step"))[:200]
                write_json(f, job)
                return True
        return False

    def done(self, result):
        name = None
        for f in glob.glob(d("active", "*.json")):
            try:
                job = json.load(open(f))
            except (OSError, ValueError):
                continue
            if (job.get("id") or os.path.basename(f)[:-5]) == result.get("id"):
                name = os.path.basename(f)
                break
        if not name:
            return False
        extra = {"sent": result.get("sent")} if result.get("ok") else {"error": str(result.get("error"))[:500]}
        if result.get("ok"):
            why = file_in_sent(job, result.get("sent"))
            extra["copy_in_sent"] = why or "yes"
            if why:
                log("no copy in Sent for", job.get("id"), why)
        self.finish(name, job, bool(result.get("ok")), extra)
        return True


STATE = State()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, obj=None):
        body = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        # only the add-on: a web page in the session's Firefox cannot add
        # this header without the server agreeing (CORS preflight), and
        # this server agrees to none
        return self.headers.get("X-Mailhub-Sender") == "1"

    def do_GET(self):
        if not self.allowed():
            return self.reply(403)
        if self.path.split("?")[0] != "/next":
            return self.reply(404)
        job = STATE.next_job()
        STATE.status()
        return self.reply(200, job) if job else self.reply(204)

    def do_POST(self):
        if not self.allowed():
            return self.reply(403)
        if self.path not in ("/done", "/step"):
            return self.reply(404)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            result = json.loads(self.rfile.read(min(n, 1 << 20)) or b"{}")
        except ValueError:
            return self.reply(400)
        if self.path == "/step":
            return self.reply(200 if STATE.step(result) else 404, {})
        ok = STATE.done(result)
        STATE.status()
        return self.reply(200 if ok else 404, {"ok": ok})


def main():
    for sub in ("", "active", "sent", "failed"):
        os.makedirs(d(sub), exist_ok=True)
    STATE.status()
    srv = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
    log(f"waiting for the Mail hub sender add-on at 127.0.0.1:{PORT}; queue {d()}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
