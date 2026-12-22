#!/bin/bash
# The Thunderbird relay's profile editor (desktop/relay-apply.py) on a sample
# profile: the relayed account is switched to one file per message (its old
# mbox copies removed, its filters kept), 90 days kept offline, listed for
# mailhub-tbwatch; what the earlier version added (the copy filter, the
# "Mail hub" account) is taken away; a second run changes nothing; turning it
# off empties the watch list. No containers needed.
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
gm = os.path.join(prof, "ImapMail", "imap.gmail.com")
hubdir = os.path.join(prof, "ImapMail", "store-simguru")
os.makedirs(os.path.join(gm, "[Gmail].sbd")); os.makedirs(hubdir)
for f in ("INBOX", "INBOX.msf", "[Gmail].sbd/All Mail"):
    open(os.path.join(gm, f), "w").write("From x\n")
open(os.path.join(prof, "folderCache.json"), "w").write("{}")
open(os.path.join(prof, "prefs.js"), "w").write("""// Mozilla User Preferences
user_pref("mail.accountmanager.accounts", "account1,account2,account4,account3");
user_pref("mail.account.account1.server", "server1");
user_pref("mail.account.account2.server", "server2");
user_pref("mail.account.account3.server", "server3");
user_pref("mail.account.account4.server", "server4");
user_pref("mail.server.server1.type", "none");
user_pref("mail.server.server1.hostname", "Local Folders");
user_pref("mail.server.server2.type", "imap");
user_pref("mail.server.server2.hostname", "imap.gmail.com");
user_pref("mail.server.server2.userName", "me@gmail.com");
user_pref("mail.server.server2.name", "me@gmail.com");
user_pref("mail.server.server2.authMethod", 10);
user_pref("mail.server.server2.offline_download", false);
user_pref("mail.server.server2.directory-rel", "[ProfD]ImapMail/imap.gmail.com");
user_pref("mail.server.server2.some_string", "with \\"quotes\\" kept");
user_pref("mail.server.server3.type", "imap");
user_pref("mail.server.server3.hostname", "store");
user_pref("mail.server.server3.userName", "simguru");
user_pref("mail.server.server3.name", "Mail hub (simguru)");
user_pref("mail.server.server3.mailhub_relay", true);
user_pref("mail.server.server3.directory-rel", "[ProfD]ImapMail/store-simguru");
user_pref("mail.server.server4.type", "pop3");
user_pref("mail.server.server4.hostname", "pop.example.com");
user_pref("mail.server.server4.name", "old pop");
""")
filters = os.path.join(gm, "msgFilterRules.dat")
open(filters, "w").write('version="9"\nlogging="no"\nname="mine"\nenabled="yes"\ntype="17"\n'
                         'action="Mark read"\ncondition="ALL"\nname="mailhub relay"\nenabled="yes"\ntype="17"\n'
                         'action="Copy to folder"\nactionValue="imap://simguru@store/INBOX"\ncondition="ALL"\n')
relay = os.path.join(T, "relay.toml")
watch = os.path.join(T, ".mailhub-watch.json")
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

r = subprocess.run([sys.executable, APPLY, "--version"], capture_output=True, text=True)
ok(r.returncode == 0 and r.stdout.strip(), f"--version says {r.stdout.strip()!r}")
open(relay, "w").write('[[relay]]\nprofile = "abc.default"\nserver = "server2"\nlabel = "me"\ndeliver = "simguru"\n'
                       '[[relay]]\nprofile = "abc.default"\nserver = "server4"\nlabel = "pop"\ndeliver = "simguru"\n')
rc, out = run()
p = prefs()
ok(rc == 0 and p.get("mail.server.server2.storeContractID") == "@mozilla.org/msgstore/maildirstore;1",
   f"the relayed account keeps one file per message ({out.strip()})")
ok(p.get("mail.server.server2.offline_download") is True and p.get("mail.server.server2.autosync_max_age_days") == 90,
   "offline copies on, for 90 days")
ok(sorted(os.listdir(gm)) == ["msgFilterRules.dat"] and not os.path.exists(os.path.join(prof, "folderCache.json")),
   f"the mbox copies and the folder cache are removed, the filters kept ({sorted(os.listdir(gm))})")
f = open(filters).read()
ok('name="mine"' in f and "mailhub relay" not in f and 'action="Mark read"' in f, "the old copy filter goes, the others stay")
ok(not any(k.startswith("mail.server.server3.") or k.startswith("mail.account.account3.") for k in p)
   and p["mail.accountmanager.accounts"] == "account1,account2,account4" and not os.path.exists(hubdir),
   "the old Mail hub account is removed")
ok(p.get("mail.server.server2.some_string") == 'with "quotes" kept' and p.get("mail.server.server2.authMethod") == 10
   and p.get("mail.server.server4.name") == "old pop", "other settings untouched")
ok("old pop is POP3" in out and "mail.server.server4.storeContractID" not in p, "a POP3 account is not relayed")
w = json.load(open(watch))["watch"]
ok(len(w) == 1 and w[0]["dir"] == os.path.realpath(gm) and w[0]["deliver"] == "simguru" and w[0]["server"] == "server2"
   and w[0]["label"] == "me", f"listed for mailhub-tbwatch ({w})")
os.makedirs(os.path.join(gm, "INBOX", "cur")); open(os.path.join(gm, "INBOX", "cur", "1"), "w").write("x")
before = (open(os.path.join(prof, "prefs.js")).read(), open(filters).read(), open(watch).read())
rc, out = run()
ok(rc == 0 and before == (open(os.path.join(prof, "prefs.js")).read(), open(filters).read(), open(watch).read())
   and "updated" not in out and os.path.exists(os.path.join(gm, "INBOX", "cur", "1")),
   "a second run changes nothing and keeps Thunderbird's new files")
open(relay, "w").write("# nothing relayed\n")
rc, out = run()
ok(rc == 0 and json.load(open(watch))["watch"] == [] and os.path.exists(os.path.join(gm, "INBOX", "cur", "1")),
   "turned off: nothing is watched, Thunderbird's files stay")
open(relay, "w").write('[[relay]]\nprofile = "abc.default"\nserver = "server2"\nlabel = "me"\ndeliver = "Bad User"\n')
rc, out = run()
ok(rc != 0 and "bad entry" in out, "a bad user name is refused")
print("ALL PASS" if not fail else "SOME FAILED")
sys.exit(fail)
PY
