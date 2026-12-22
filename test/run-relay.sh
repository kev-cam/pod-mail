#!/bin/bash
# The Thunderbird relay's profile editor (desktop/relay-apply.py) on a sample
# profile: the hub account and the copy filter are added, offline copies
# turned off, a second run changes nothing, and turning it off removes the
# filter but keeps the other filters. No containers needed.
HERE=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
python3 - "$HERE/desktop/relay-apply.py" "$T" <<'PY'
import json, os, re, subprocess, sys
APPLY, T = sys.argv[1], sys.argv[2]
fail = 0
def ok(c, what):
    global fail
    print(("PASS  " if c else "FAIL  ") + what); fail += not c
tb = os.path.join(T, "tb"); prof = os.path.join(tb, "abc.default")
os.makedirs(os.path.join(prof, "ImapMail", "imap.gmail.com"))
open(os.path.join(prof, "prefs.js"), "w").write("""// Mozilla User Preferences
user_pref("mail.accountmanager.accounts", "account1,account2");
user_pref("mail.account.account1.server", "server1");
user_pref("mail.account.account2.server", "server2");
user_pref("mail.server.server1.type", "none");
user_pref("mail.server.server1.hostname", "Local Folders");
user_pref("mail.server.server2.type", "imap");
user_pref("mail.server.server2.hostname", "imap.gmail.com");
user_pref("mail.server.server2.userName", "me@gmail.com");
user_pref("mail.server.server2.name", "me@gmail.com");
user_pref("mail.server.server2.authMethod", 10);
user_pref("mail.server.server2.directory-rel", "[ProfD]ImapMail/imap.gmail.com");
user_pref("mail.server.server2.some_string", "with \\"quotes\\" kept");
""")
filters = os.path.join(prof, "ImapMail", "imap.gmail.com", "msgFilterRules.dat")
open(filters, "w").write('version="9"\nlogging="no"\nname="mine"\nenabled="yes"\ntype="17"\n'
                         'action="Mark read"\ncondition="ALL"\n')
relay = os.path.join(T, "relay.toml")
def run():
    r = subprocess.run([sys.executable, APPLY, relay, tb], capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr
def prefs():
    out = {}
    for line in open(os.path.join(prof, "prefs.js")):
        m = re.match(r'^user_pref\("([^"]+)",\s*(.*)\);$', line.strip())
        if m:
            out[m.group(1)] = json.loads(m.group(2))
    return out

open(relay, "w").write('[[relay]]\nprofile = "abc.default"\nserver = "server2"\nlabel = "me"\ndeliver = "simguru"\n')
rc, out = run()
p = prefs()
hub = [k.split(".")[2] for k, v in p.items() if k.endswith(".hostname") and v == "store"]
ok(rc == 0 and len(hub) == 1, f"a hub account is added ({out.strip()})")
h = hub[0] if hub else "x"
ok(p.get(f"mail.server.{h}.userName") == "simguru" and p.get(f"mail.server.{h}.port") == 143
   and p.get(f"mail.server.{h}.authMethod") == 3 and p.get(f"mail.server.{h}.socketType") == 0
   and p.get(f"mail.server.{h}.offline_download") is False, "for the hub user, port 143, normal password, no offline copies")
acct = [k.split(".")[2] for k, v in p.items() if k.startswith("mail.account.") and k.endswith(".server") and v == h]
ok(acct and p["mail.accountmanager.accounts"] == "account1,account2," + acct[0], "listed in the account manager")
ok(p.get("mail.server.server2.offline_download") is False, "the relayed account keeps no offline copies")
ok(p.get("mail.server.server2.some_string") == 'with "quotes" kept' and p.get("mail.server.server2.authMethod") == 10,
   "other settings untouched")
f = open(filters).read()
ok('name="mine"' in f and 'name="mailhub relay"' in f and 'actionValue="imap://simguru@store/INBOX"' in f
   and 'action="Copy to folder"' in f and f.count("version=") == 1, "the copy filter is added after the existing one")
before = (open(os.path.join(prof, "prefs.js")).read(), f)
rc, out = run()
ok(rc == 0 and before == (open(os.path.join(prof, "prefs.js")).read(), open(filters).read()) and "updated" not in out,
   "a second run changes nothing")
open(relay, "w").write("# nothing relayed\n")
rc, out = run()
f = open(filters).read()
ok(rc == 0 and 'name="mailhub relay"' not in f and 'name="mine"' in f and 'action="Mark read"' in f,
   "turned off: the relay filter goes, the others stay")
open(relay, "w").write('[[relay]]\nprofile = "abc.default"\nserver = "server2"\nlabel = "me"\ndeliver = "Bad User"\n')
rc, out = run()
ok(rc != 0 and "bad entry" in out, "a bad user name is refused")
print("ALL PASS" if not fail else "SOME FAILED")
sys.exit(fail)
PY
