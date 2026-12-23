#!/bin/bash
# The welcome message in the desktop's Thunderbird (desktop/tbfilters.py): a
# profile gets a "Mail hub" account at the top whose Inbox holds it, with the
# hub's addresses from install.sh; once only, also after it is deleted; the
# other accounts are left as they were. No containers needed.
HERE=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
python3 - "$HERE" "$T" <<'PY'
import email, os, subprocess, sys
HERE, T = sys.argv[1], sys.argv[2]
fail = 0
def ok(c, what):
    global fail
    print(("PASS  " if c else "FAIL  ") + what); fail += not c
tb = os.path.join(T, "home", ".thunderbird"); prof = os.path.join(tb, "p.default")
os.makedirs(prof); os.makedirs(os.path.join(T, "spool"))
PREFS = ('user_pref("mail.account.account1.server", "server1");\n'
         'user_pref("mail.accountmanager.accounts", "account1");\n'
         'user_pref("mail.accountmanager.localfoldersserver", "server1");\n'
         'user_pref("mail.server.server1.directory-rel", "[ProfD]Mail/Local Folders");\n'
         'user_pref("mail.server.server1.hostname", "Local Folders");\n'
         'user_pref("mail.server.server1.type", "none");\n'
         'user_pref("some.other.pref", 7);\n')
open(os.path.join(prof, "prefs.js"), "w").write(PREFS)
base = dict(os.environ, MAILHUB_SPOOL=os.path.join(T, "spool"), MAILHUB_TBDIR=tb,
            MAILHUB_TBFILTERS_STATE=os.path.join(T, "home", ".mailhub-tbfilters.json"))
env = dict(base, MAILHUB_HELP_NAME="mailhub", MAILHUB_HELP_HOST="box1", MAILHUB_HELP_USER="claude",
           MAILHUB_HELP_ADMIN="127.0.0.1:10180", MAILHUB_HELP_IMAP="192.0.2.5:10143",
           MAILHUB_HELP_DESKTOP="192.0.2.5:2222")
def run(*a, e=env):
    r = subprocess.run([sys.executable, f"{HERE}/desktop/tbfilters.py", *a], env=e, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr
def prefs():
    return open(os.path.join(prof, "prefs.js")).read()
inbox = os.path.join(prof, "Mail", "hub-help", "Inbox")

rc, out = run("needed")
ok(rc == 0 and "welcome message" in out, f"a new profile needs the welcome message ({rc} {out.strip()})")
rc, out = run("apply")
ok(rc == 0 and "welcome message is in Mail hub's Inbox" in out, f"apply puts it there ({out.strip()})")
p = prefs()
ok('user_pref("mail.accountmanager.accounts", "account2,account1");' in p
   and 'user_pref("mail.account.account2.server", "server2");' in p
   and 'user_pref("mail.server.server2.name", "Mail hub");' in p
   and 'user_pref("mail.server.server2.mailhub_welcome", true);' in p
   and 'user_pref("mail.server.server2.directory-rel", "[ProfD]Mail/hub-help");' in p,
   "a Mail hub account, first in the folder list")
ok('user_pref("mail.accountmanager.localfoldersserver", "server1");' in p and 'user_pref("some.other.pref", 7);' in p,
   "the other accounts and prefs are as they were")
data = open(inbox, "rb").read()
ok(data.startswith(b"From - ") and data.count(b"\nFrom ") == 0 and os.path.exists(inbox[:-5] + "Trash"),
   "the Inbox is an mbox with one message, a Trash next to it")
msg = email.message_from_bytes(data.split(b"\n", 1)[1])
body = msg.get_payload(decode=True).decode()
ok(msg["Subject"].startswith("Welcome to your mail hub") and msg["X-Mozilla-Status"] == "0000",
   "it has a subject and is unread")
ok("http://127.0.0.1:8080/" in body and "user admin with the password admin" in body
   and "Password page" in body, "it says how to open the admin pages and sign in the first time")
ok('"mailhub" on box1' in body and "http://127.0.0.1:10180/ too" in body and "not open to the" in body,
   "the hub's own admin address, said to be on its machine only")
ok("IMAP at 192.0.2.5:10143." in body and "at 192.0.2.5:2222." in body and "on box1 only" not in body,
   "the IMAP and desktop addresses, open to the network")
for page in ("Users", "Accounts", "Rules", "Agent", "Desktop keys", "Agent draft", "Expand", "Claude sign-in"):
    if page not in body:
        ok(False, f"the page/tag {page} is described")
ok(all(l.startswith(">From ") or not l.startswith("From ") for l in body.splitlines()), "no bare From lines")

rc, out = run("needed")
ok(rc == 1 and not out.strip(), f"then nothing is needed ({rc} {out.strip()})")
rc, out = run("apply")
ok(open(inbox, "rb").read() == data and "welcome" not in out, "apply again adds nothing")
open(inbox, "w").close()                       # the owner deletes it
rc, out = run("apply")
ok(open(inbox, "rb").read() == b"", "a deleted welcome message does not come back")

# a second profile, made without the account list; an installation without the addresses
prof2 = os.path.join(tb, "q.default"); os.makedirs(prof2)
open(os.path.join(prof2, "prefs.js"), "w").write('user_pref("a.b", 1);\n')
rc, out = run("apply", e=dict(base, MAILHUB_HELP_IMAP=""))
p2 = open(os.path.join(prof2, "prefs.js")).read()
b2 = open(os.path.join(prof2, "Mail", "hub-help", "Inbox"), "rb").read().decode()
ok('user_pref("mail.accountmanager.accounts", "account1");' in p2 and 'user_pref("a.b", 1);' in p2,
   "a profile with no accounts gets the Mail hub one")
ok("IMAP is not published" in b2 and "http://127.0.0.1:10180/ too" in b2,
   "without the addresses: the defaults, and IMAP said not to be published")
ok(open(inbox, "rb").read() == b"", "the first profile is still left alone")
print("ALL PASS" if not fail else f"{fail} FAILED")
sys.exit(1 if fail else 0)
PY
