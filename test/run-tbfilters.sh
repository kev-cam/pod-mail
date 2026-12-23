#!/bin/bash
# The hub users' filters in the desktop's Thunderbird: the store's copy for the
# desktop (mailhub-rules export: folders pointed at the "Hub filters" account,
# the user's mailboxes listed), the desktop's account for it
# (desktop/tbfilters.py: added, folders made, filters put in, nothing to do
# when unchanged, an edit there left alone, a change on the hub brought in
# with the old copy kept, a user gone taken away), and the admin service's
# copy back of an edit (sync_hub_filters). No containers needed.
HERE=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
python3 - "$HERE" "$T" <<'PY'
import hashlib, importlib.machinery, importlib.util, json, os, re, subprocess, sys
HERE, T = sys.argv[1], sys.argv[2]
fail = 0
def ok(c, what):
    global fail
    print(("PASS  " if c else "FAIL  ") + what); fail += not c
site, spool, mail = os.path.join(T, "site"), os.path.join(T, "spool"), os.path.join(T, "mail")
rules = os.path.join(site, "rules")
for d in (rules, spool, os.path.join(mail, "simguru")):
    os.makedirs(d)
open(os.path.join(site, "users"), "w").write("simguru:x\nalice:x\nbob:x\n")
open(os.path.join(rules, "sources.toml"), "w").write(
    '[source."bob"]\nkind = "desktop"\nprofile = "p"\nserver = "server2"\n')
fake = os.path.join(T, "doveadm")
open(fake, "w").write('#!/bin/sh\necho "$@" >> %s/doveadm.log\nprintf "INBOX\\nArchive\\nProjects\\n"\n' % T)
os.chmod(fake, 0o755)
SG = ('version="9"\nlogging="no"\nname="big"\nenabled="yes"\ntype="17"\naction="Move to folder"\n'
      'actionValue="imap://kev@mail.example.com/Projects/Big Deal"\ncondition="AND (subject,contains,big)"\n'
      'name="agent"\nenabled="yes"\ntype="17"\naction="AddTag"\nactionValue="agent-draft"\ncondition="ALL"\n')
open(os.path.join(rules, "simguru.dat"), "w").write(SG)
env = dict(os.environ, MAILHUB_RULES_DIR=rules, MAILHUB_USERS=os.path.join(site, "users"),
           MAILHUB_MAIL_ROOT=mail, MAILHUB_DOVEADM=fake, MAILHUB_SPOOL=spool)
def export():
    r = subprocess.run([sys.executable, f"{HERE}/store/mailhub_rules.py", "export"], env=env,
                       capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr
rc, out = export()
F = os.path.join(spool, "filters")
names = sorted(os.listdir(F)) if os.path.isdir(F) else []
ok(rc == 0 and names == ["alice.dat", "alice.json", "simguru.dat", "simguru.json"],
   f"a copy for each user, none for one who follows another account ({names} {out.strip()})")
sg = open(os.path.join(F, "simguru.dat")).read()
meta = json.load(open(os.path.join(F, "simguru.json")))
ok('actionValue="mailbox://nobody@hub-simguru/Projects/Big%20Deal"' in sg and 'actionValue="agent-draft"' in sg
   and 'condition="AND (subject,contains,big)"' in sg, "the folder points at the Hub filters account, the rest kept")
ok(meta["folders"] == ["Inbox", "Archive", "Projects", "Projects/Big Deal"] and meta["name"] == "Hub filters: simguru"
   and meta["sha"] == hashlib.sha256(sg.encode()).hexdigest(), f"its folders are the user's mailboxes ({meta['folders']})")
log = open(os.path.join(T, "doveadm.log")).read()
ok("alice" not in log and json.load(open(os.path.join(F, "alice.json")))["folders"] == ["Inbox"],
   "a user with no mailbox yet is not listed (that would make one)")
loader = importlib.machinery.SourceFileLoader("mr", f"{HERE}/store/mailhub_rules.py")
mr = importlib.util.module_from_spec(importlib.util.spec_from_loader("mr", loader)); loader.exec_module(mr)
ok(mr.folder_of("mailbox://nobody@hub-simguru/Inbox/sub") == "INBOX/sub"
   and mr.folder_of("mailbox://nobody@hub-simguru/Projects/Big%20Deal") == "Projects/Big Deal",
   "the account's folder names map back to the mailboxes here")
ok(mr.for_desktop("simguru", sg)[0] == sg, "making the copy again from the copy changes nothing")

# --- the desktop
tb = os.path.join(T, "home", ".thunderbird"); prof = os.path.join(tb, "p.default")
os.makedirs(prof)
open(os.path.join(prof, "prefs.js"), "w").write("""// Mozilla User Preferences
user_pref("mail.accountmanager.accounts", "account1,account2");
user_pref("mail.account.account1.server", "server1");
user_pref("mail.account.account2.server", "server2");
user_pref("mail.server.server1.type", "none");
user_pref("mail.server.server1.hostname", "Local Folders");
user_pref("mail.server.server2.type", "imap");
user_pref("mail.server.server2.hostname", "imap.gmail.com");
""")
denv = dict(os.environ, MAILHUB_SPOOL=spool, MAILHUB_TBDIR=tb)
STATE = os.path.join(T, "home", ".mailhub-tbfilters.json")
def tbf(cmd):
    r = subprocess.run([sys.executable, f"{HERE}/desktop/tbfilters.py", cmd], env=denv, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr
def prefs():
    out = {}
    for line in open(os.path.join(prof, "prefs.js")):
        m = re.match(r'^user_pref\("([^"]+)",\s*(.*)\);$', line.strip())
        if m:
            out[m.group(1)] = json.loads(m.group(2))
    return out
rc, out = tbf("needed")
ok(rc == 0 and "no account for simguru" in out, f"needed: the accounts are not there yet ({out.strip()})")
rc, out = tbf("apply")
p = prefs()
key = [k.split(".")[2] for k, v in p.items() if k.endswith(".mailhub_filters") and v == "simguru"]
key = key[0] if key else "?"
ok(rc == 0 and p.get(f"mail.server.{key}.type") == "none" and p.get(f"mail.server.{key}.hostname") == "hub-simguru"
   and p.get(f"mail.server.{key}.name") == "Hub filters: simguru"
   and len(p["mail.accountmanager.accounts"].split(",")) == 5      # with the welcome's "Mail hub" first
   and p["mail.accountmanager.accounts"].split(",")[1:3] == ["account1", "account2"]
   and p.get(f'mail.server.{p["mail.account." + p["mail.accountmanager.accounts"].split(",")[0] + ".server"]}.name') == "Mail hub",
   f"the accounts are added ({out.strip()})")
d = os.path.join(prof, "Mail", "hub-simguru")
ok(all(os.path.isfile(os.path.join(d, f)) for f in ("Inbox", "Archive", "Projects", "Projects.sbd/Big Deal")),
   "its folders are made (empty)")
tbfile = os.path.join(d, "msgFilterRules.dat")
ok(open(tbfile).read() == sg, "its filters are the hub's")
st = json.load(open(STATE))
ok(st["accounts"]["p.default/simguru"]["populated"] == meta["sha"]
   and st["accounts"]["p.default/simguru"]["file"] == "p.default/Mail/hub-simguru/msgFilterRules.dat",
   "the state names the file and the copy put there")
before = open(os.path.join(prof, "prefs.js")).read()
rc, out = tbf("needed")
ok(rc == 1 and not out.strip(), "needed: nothing more")
tbf("apply")
ok(open(os.path.join(prof, "prefs.js")).read() == before, "applying again changes nothing")

# an edit in the editor: left alone by the desktop, copied back by the admin service
edited = sg.replace('condition="AND (subject,contains,big)"', 'condition="AND (subject,contains,huge)"')
open(tbfile, "w").write(edited)
rc, out = tbf("needed")
ok(rc == 1, "needed: an edit in Thunderbird does not need it stopped")
os.environ.update(MAILHUB_DESKTOP_HOME=os.path.join(T, "home"), MAILHUB_SPOOL=spool)
loader = importlib.machinery.SourceFileLoader("ma", f"{HERE}/store/mailhub_admin.py")
ma = importlib.util.module_from_spec(importlib.util.spec_from_loader("ma", loader)); loader.exec_module(ma)
class Site:
    def __init__(self): self.src = {"simguru": {"kind": "upload", "name": "x"}, "bob": {"kind": "desktop"}}
    def rules_sources(self): return self.src
    def users(self): return ["simguru", "alice", "bob"]
    def write_rules(self, user, data):
        path = os.path.join(rules, f"{user}.dat")
        if os.path.exists(path) and open(path, "rb").read() == data:
            return False
        open(path, "wb").write(data); return True
    def save_rules_source(self, user, s): self.src[user] = s
s = Site()
ma.sync_hub_filters(s)
ok(open(os.path.join(rules, "simguru.dat")).read() == edited and s.src["simguru"]["kind"] == "thunderbird",
   "the admin service copies the edit to the hub")
alice_before = os.path.exists(os.path.join(rules, "alice.dat"))
ok(not alice_before, "an account not edited is not copied")
export()
rc, out = tbf("needed")
ok(rc == 1 and json.load(open(STATE))["accounts"]["p.default/simguru"]["populated"]
   == hashlib.sha256(edited.encode()).hexdigest(), "the hub's new copy is the edit: nothing to bring in")
ma.sync_hub_filters(s)
ok(open(os.path.join(rules, "simguru.dat")).read() == edited, "and nothing is copied back again")

# a change on the hub (a file uploaded): brought in, the old copy kept
new = edited + 'name="more"\nenabled="yes"\ntype="17"\naction="Mark read"\ncondition="ALL"\n'
open(os.path.join(rules, "simguru.dat"), "w").write(new)
export()
rc, out = tbf("needed")
ok(rc == 0 and "simguru's filters changed on the hub" in out, f"needed: a change on the hub ({out.strip()})")
ma.sync_hub_filters(s)
ok(open(os.path.join(rules, "simguru.dat")).read() == new, "the hub's change is not overwritten by the old copy")
tbf("apply")
ok(open(tbfile).read() == new and open(tbfile + ".mailhub-prev").read() == edited, "brought in; the old copy kept")

# a user gone
open(os.path.join(site, "users"), "w").write("simguru:x\nbob:x\n")
export()
rc, out = tbf("needed")
ok(rc == 0 and "alice is no longer a hub user" in out, "needed: a user gone")
tbf("apply")
p = prefs()
ok(not any(v == "alice" for k, v in p.items() if k.endswith(".mailhub_filters"))
   and not os.path.exists(os.path.join(prof, "Mail", "hub-alice"))
   and len(p["mail.accountmanager.accounts"].split(",")) == 4, "its account is taken away")
# the relay's profile editor leaves the accounts alone
relay = os.path.join(T, "relay.toml"); open(relay, "w").write("# none\n")
r = subprocess.run([sys.executable, f"{HERE}/desktop/relay-apply.py", relay, tb, os.path.join(T, "w.json")],
                   capture_output=True, text=True)
ok(r.returncode == 0 and open(tbfile).read() == new and prefs().get(f"mail.server.{key}.hostname") == "hub-simguru",
   "the relay's profile editor leaves them alone")
print("ALL PASS" if not fail else "SOME FAILED")
sys.exit(fail)
PY
