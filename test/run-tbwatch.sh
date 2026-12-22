#!/bin/bash
# mailhub-tbwatch and its preload library, without containers: the library
# notes a message renamed from tmp/ into cur/ (and nothing else), the folder
# names map as on the relay page, and the watcher delivers each message once
# per folder to a stand-in LMTP server, falling back to INBOX for a folder
# the server refuses. Needs gcc.
HERE=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
gcc -O2 -Wall -Wextra -Werror -fPIC -shared -o "$T/lib.so" "$HERE/desktop/tbwatch.c" -ldl || { echo "FAIL  build"; exit 1; }
echo "PASS  the preload library builds without warnings"
python3 - "$HERE/desktop/tbwatch.py" "$T" <<'PY'
import importlib.util, json, os, socket, subprocess, sys, threading, time
TBW, T = sys.argv[1], sys.argv[2]
fail = 0
def ok(c, what):
    global fail
    print(("PASS  " if c else "FAIL  ") + what); fail += not c

# --- the preload library
d = os.path.join(T, "m", "INBOX")
for s in ("tmp", "cur"):
    os.makedirs(os.path.join(d, s))
evlog = os.path.join(T, "events.log")
prog = f"""
import os
d = {d!r}
for n in ("a", "b", "c", "e"):
    open(os.path.join(d, "tmp", n), "w").write("x")
os.rename(os.path.join(d, "tmp", "a"), os.path.join(d, "cur", "a"))           # rename()
fd = os.open(d, os.O_RDONLY)
os.rename("tmp/b", "cur/b", src_dir_fd=fd, dst_dir_fd=fd)                     # renameat(), relative
os.chdir(d); os.rename("tmp/e", "cur/e")                                       # relative to the cwd
os.rename(os.path.join(d, "tmp", "c"), os.path.join(d, "tmp", "c2"))           # not a delivery
os.rename(os.path.join(d, "cur", "a"), os.path.join(d, "cur", "a2"))           # not a delivery
try:
    os.rename(os.path.join(d, "tmp", "missing"), os.path.join(d, "cur", "m"))  # fails: not noted
except FileNotFoundError as e:
    assert e.errno == 2
"""
env = dict(os.environ, LD_PRELOAD=os.path.join(T, "lib.so"), MAILHUB_TBWATCH_LOG=evlog)
r = subprocess.run([sys.executable, "-c", prog], env=env, capture_output=True, text=True)
lines = open(evlog).read().splitlines() if os.path.exists(evlog) else []
want = [os.path.join(d, "cur", n) for n in ("a", "b", "e")]
ok(r.returncode == 0 and lines == want, f"renames into cur/ are noted, others not ({lines} {r.stderr.strip()})")
ok(oct(os.stat(evlog).st_mode & 0o777) == "0o600", "the event log is private to tb")
env.pop("MAILHUB_TBWATCH_LOG")
r = subprocess.run([sys.executable, "-c", f"import os; open({d!r}+'/tmp/z','w'); os.rename({d!r}+'/tmp/z', {d!r}+'/cur/z')"],
                   env=env, capture_output=True, text=True)
ok(r.returncode == 0 and open(evlog).read().splitlines() == want, "without MAILHUB_TBWATCH_LOG it only passes calls on")

# --- the watcher's pieces
os.environ.update(MAILHUB_TBWATCH_LOG=evlog, MAILHUB_TBWATCH_DB=os.path.join(T, "db"),
                  MAILHUB_TBWATCH_STATUS=os.path.join(T, "status"), MAILHUB_STORE_HOST="127.0.0.1")
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("tbw", TBW); tbw = importlib.util.module_from_spec(spec)
sys.argv = ["tbw", os.path.join(T, "watch.json")]; spec.loader.exec_module(tbw)
S = "/x/ImapMail/imap.gmail.com"
cases = {f"{S}/INBOX/cur/1": "INBOX", f"{S}/[Gmail].sbd/Sent Mail/cur/1": "Sent",
         f"{S}/[Gmail].sbd/All Mail/cur/1": None, f"{S}/[Gmail].sbd/Spam/cur/1": None,
         f"{S}/[Gmail].sbd/Drafts/cur/1": None, f"{S}/Work.sbd/Projects/cur/1": "Work/Projects",
         f"{S}/My Label/cur/1": "My Label", f"{S}/INBOX/tmp/1": None, f"{S}/INBOX/cur/.x": None,
         f"{S}/INBOX.msf": None}
got = {p: tbw.folder_of(S, p) for p in cases}
ok(got == cases, f"folders map as on the relay page ({[p for p in cases if got[p] != cases[p]]})")
ok(tbw.recipient("simguru", "INBOX") == "simguru" and tbw.recipient("simguru", "Work/Projects") == "simguru+Work/Projects"
   and tbw.recipient("simguru", 'My "Label"') == '"simguru+My \\"Label\\""', "LMTP recipients, quoted when needed")
c = tbw.clean(b"From - Mon\r\nX-Mozilla-Status: 0001\r\nX-Mozilla-Keys: \r\n  more\r\nSubject: hi\r\n\r\nbody\r\n")
ok(c == b"Subject: hi\r\n\r\nbody\r\n", f"Thunderbird's own lines are taken off ({c!r})")

# --- delivery, to a stand-in LMTP server
got_msgs, lock = [], threading.Lock()
srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); srv.bind(("127.0.0.1", 0)); srv.listen()
port = srv.getsockname()[1]
def serve():
    while True:
        c, _ = srv.accept()
        f = c.makefile("rwb")
        def say(s): f.write(s.encode() + b"\r\n"); f.flush()
        say("220 fake")
        rcpt = None
        while True:
            line = f.readline().decode().rstrip("\r\n")
            if not line: break
            cmd = line[:4].upper()
            if cmd == "LHLO": say("250-fake"); say("250 PIPELINING")
            elif cmd == "MAIL": say("250 ok")
            elif cmd == "RCPT":
                rcpt = line[8:].strip("<>")
                say("550 no such folder" if "Refused" in rcpt else "250 ok")
            elif cmd == "RSET": rcpt = None; say("250 ok")
            elif cmd == "DATA":
                say("354 go"); body = b""
                while True:
                    l = f.readline()
                    if l in (b".\r\n", b""): break
                    body += l
                with lock: got_msgs.append((rcpt, body))
                say("250 ok")
            elif cmd == "QUIT": say("221 bye"); break
            else: say("500 ?")
        c.close()
threading.Thread(target=serve, daemon=True).start()
tbw.LMTP_PORT = port
srvdir = os.path.join(T, "tb", "ImapMail", "imap.gmail.com")
def msg(folder, name, mid, date="Mon, 01 Jan 2024 10:00:00 +0000"):
    p = os.path.join(srvdir, folder, "cur", name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "wb").write(f"X-Mozilla-Status: 0001\r\nMessage-ID: {mid}\r\nFrom: a@example.com\r\nDate: {date}\r\n"
                        f"Subject: s\r\n\r\nhello\r\n".encode())
    return p
msg("INBOX", "1", "<1@x>", time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime()))
msg("INBOX", "2", "<2@x>", "Mon, 01 Jan 2024 10:00:00 +0000")
msg("[Gmail].sbd/All Mail", "1", "<1@x>")
msg("[Gmail].sbd/Sent Mail", "1", "<3@x>")
msg("Refused", "1", "<4@x>")
json.dump({"watch": [{"profile": "p", "server": "server4", "label": "me@gmail", "dir": srvdir, "deliver": "simguru"}]},
          open(os.path.join(T, "watch.json"), "w"))
w = tbw.Watcher(); w.load_watch()
ok(w.scan(), "the first scan delivers")
rc = sorted((r, b.count(b"X-Mailhub-Backfill"), b"X-Mozilla" in b) for r, b in got_msgs)
ok(rc == [("simguru", 0, False), ("simguru", 1, False), ("simguru", 1, False), ("simguru+Sent", 1, False)],
   f"INBOX and Sent delivered, All Mail left out, the refused folder to INBOX, old mail marked ({rc})")
body = dict((r, b) for r, b in got_msgs if r == "simguru+Sent")["simguru+Sent"]
ok(b"X-Mailhub-Source: thunderbird p/server4" in body and b"X-Mailhub-Folder: [Gmail]/Sent Mail" in body
   and b"X-Mailhub-Recipient: simguru" in body, "X-Mailhub headers added")
n = len(got_msgs)
w.scan()
p2 = msg("INBOX", "1-again", "<1@x>")      # Thunderbird downloads it again
open(evlog, "w").write(p2 + "\n")
w.events()
ok(len(got_msgs) == n and not os.path.exists(evlog), "nothing is delivered twice, a message downloaded again included")
p3 = msg("Work.sbd/Projects", "9", "<9@x>")
open(evlog, "a").write(p3 + "\n/elsewhere/cur/1\n")
w.events()
ok(len(got_msgs) == n + 1 and got_msgs[-1][0] == "simguru+Work/Projects", "an event delivers at once, into the label's folder")
w.status()
st = dict(l.split("=", 1) for l in open(os.path.join(T, "status")).read().splitlines())
ok(st.get("delivered") == str(n + 1) and "simguru/Work/Projects" in st.get("last", ""), f"status written ({st})")
tbw.LMTP_PORT = 1
p4 = msg("INBOX", "10", "<10@x>")
ok(w.handle(p4) is False and w.error, "a delivery that fails is tried again later")
tbw.LMTP_PORT = port
ok(w.handle(p4) and got_msgs[-1][0] == "simguru", "and goes through when the store is back")
print("ALL PASS" if not fail else "SOME FAILED")
sys.exit(fail)
PY
