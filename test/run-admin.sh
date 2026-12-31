#!/bin/bash
# Admin web interface test: a store, the admin UI and the fetcher sharing a
# site directory, plus a fake outside IMAP server. Users and an outside
# account are added through the web forms and mail must flow to the new
# user. Everything is removed afterwards (KEEP=1 leaves it running).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-admin
P=mha
KEEP=${KEEP:-0}

cleanup() {
  podman rm -f -v -t 2 $P-fetch $P-admin $P-store $P-upstream >/dev/null 2>&1
  podman volume rm -f $P-mail $P-state $P-secrets >/dev/null 2>&1
  podman network rm -f $NET >/dev/null 2>&1
  [ -n "${T:-}" ] && rm -rf "$T"
}

echo "== build"
podman build -q -t localhost/mailhub-store:dev "$HERE/store" >/dev/null || exit 1
podman build -q -t localhost/mailhub-fetch:dev "$HERE/fetcher" >/dev/null || exit 1
cleanup
T=$(mktemp -d); chmod 755 "$T"
[ "$KEEP" = 1 ] || trap cleanup EXIT

rnd() { head -c 18 /dev/urandom | base64 | tr -d '/+='; }
export ADMIN_PW=$(rnd) SIM_PW=$(rnd) ALICE_PW=$(rnd) BOB_PW=$(rnd) BOB_PW2=$(rnd) CAROL_PW=$(rnd)
mkdir -p "$T/up" "$T/hub"
echo "alice:{PLAIN}$ALICE_PW:5000:5000::/srv/mail/alice::" > "$T/up/users"
printf 'kc:{PLAIN}%s:5000:5000::/srv/mail/kc::\nsim:{PLAIN}%s:5000:5000::/srv/mail/sim::\n' \
  "$ADMIN_PW" "$SIM_PW" > "$T/hub/users"
cat > "$T/hub/admin.toml" <<EOF
admins = ["kc"]
store_host = "$P-store"
EOF
cat > "$T/hub/fetch.toml" <<EOF
[store]
lmtp_host = "$P-store"
[state]
path = "/state/fetch.sqlite"
[events]
log = "/state/events.jsonl"
EOF
chmod 644 "$T/hub/"*

echo "== start"
podman network create $NET >/dev/null
for v in mail state secrets; do podman volume create $P-$v >/dev/null; done
podman run -d --name $P-upstream --network $NET -v "$T/up:/etc/mailhub:z" localhost/mailhub-store:dev >/dev/null
podman run -d --name $P-store --network $NET -v "$T/hub:/etc/mailhub:z" -v $P-mail:/srv/mail \
  -p 127.0.0.1:10145:143 localhost/mailhub-store:dev >/dev/null
# a desktop home with a Thunderbird profile, for the import page
mkdir -p "$T/dhome/.thunderbird/abc.default"
cat > "$T/dhome/.thunderbird/abc.default/prefs.js" <<'PREFS'
// Mozilla User Preferences
user_pref("mail.account.account1.identities", "id1");
user_pref("mail.account.account1.server", "server1");
user_pref("mail.account.account2.identities", "id2");
user_pref("mail.account.account2.server", "server2");
user_pref("mail.identity.id1.useremail", "me@example.org");
user_pref("mail.identity.id2.useremail", "me.test@gmail.com");
user_pref("mail.server.server1.hostname", "mail.example.org");
user_pref("mail.server.server1.name", "me@example.org");
user_pref("mail.server.server1.port", 993);
user_pref("mail.server.server1.socketType", 3);
user_pref("mail.server.server1.type", "imap");
user_pref("mail.server.server1.userName", "me@example.org");
user_pref("mail.server.server2.authMethod", 10);
user_pref("mail.server.server2.hostname", "imap.gmail.com");
user_pref("mail.server.server2.name", "me.test@gmail.com");
user_pref("mail.server.server2.port", 993);
user_pref("mail.server.server2.socketType", 3);
user_pref("mail.server.server2.type", "imap");
user_pref("mail.server.server2.userName", "me.test@gmail.com");
user_pref("mail.server.server3.hostname", "pop.example.net");
user_pref("mail.server.server3.port", 1995);
user_pref("mail.server.server3.socketType", 3);
user_pref("mail.server.server3.type", "pop3");
user_pref("mail.server.server3.userName", "popper");
user_pref("mail.server.server4.hostname", "Local Folders");
user_pref("mail.server.server4.type", "none");
user_pref("mail.server.server5.hostname", "lan.example.net");
user_pref("mail.server.server5.port", 1143);
user_pref("mail.server.server5.socketType", 2);
user_pref("mail.server.server5.type", "imap");
user_pref("mail.server.server5.userName", "kc");
PREFS
# the filters of server1 (Thunderbird's default place: no directory-rel), for the Rules page
mkdir -p "$T/dhome/.thunderbird/abc.default/ImapMail/mail.example.org"
cat > "$T/dhome/.thunderbird/abc.default/ImapMail/mail.example.org/msgFilterRules.dat" <<'RULES'
version="9"
logging="no"
name="Lists"
enabled="yes"
type="17"
action="Move to folder"
actionValue="imap://me%40example.org@mail.example.org/Lists"
condition="OR (to,contains,list@example.org)"
name="Address book"
enabled="yes"
type="17"
action="JunkScore"
actionValue="0"
condition="AND (cardbook#searchFrom,is in ab,allAddressBooks)"
RULES
chmod -R a+rX "$T/dhome"
mkdir -p "$T/spool/status" "$T/spool/drafts" "$T/spool/send"
podman run -d --name $P-admin --network $NET -v "$T/hub:/etc/mailhub:z" \
  -v "$T/dhome:/var/lib/mailhub/desktop-home:ro,z" -v "$T/spool:/var/spool/mailhub:z" \
  -v $P-secrets:/var/lib/mailhub/secrets -p 127.0.0.1:10180:8080 localhost/mailhub-store:dev admin >/dev/null
podman run -d --name $P-fetch --network $NET -v "$T/hub:/etc/mailhub:ro,z" -v $P-state:/state:U \
  -v $P-secrets:/var/lib/mailhub/secrets:ro localhost/mailhub-fetch:dev >/dev/null
sleep 3

up_msg() { # id subject
  printf 'Return-Path: <sender@outside.test>\r\nFrom: Outside <sender@outside.test>\r\nTo: alice@outside.test\r\nSubject: %s\r\nMessage-ID: <%s@outside.test>\r\nDate: %s\r\n\r\nbody of %s\r\n' \
    "$2" "$1" "$(date -R)" "$1" | podman exec -i $P-upstream doveadm save -u alice
}
up_msg a1 "waiting before the account exists"
export P T

python3 - <<'PY'
import html, http.client, json, os, re, subprocess, sys, time, urllib.parse, imaplib
P, T = os.environ["P"], os.environ["T"]
fail = 0
def ok(c, what):
    global fail
    print(("PASS  " if c else "FAIL  ") + what)
    if not c:
        fail = 1

class Web:
    def __init__(self):
        self.cookie = None
    def req(self, method, path, form=None, headers=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", 10180, timeout=30)
        h = dict(headers or {})
        if self.cookie:
            h["Cookie"] = self.cookie
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form)
            h["Content-Type"] = "application/x-www-form-urlencoded"
        if raw is not None:
            body = raw
        c.request(method, path, body, h)
        r = c.getresponse()
        data = r.read().decode()
        sc = r.getheader("Set-Cookie")
        if sc:
            v = sc.split(";", 1)[0]
            self.cookie = None if v.endswith("=") else v
        return r.status, r.getheader("Location", ""), data
    def csrf(self):
        s, _, d = self.req("GET", "/users")
        m = re.search(r'name=csrf value="([^"]+)"', d)
        return m.group(1) if m else ""
    def post(self, path, form, follow=True):
        form = dict(form, csrf=self.csrf())
        s, loc, d = self.req("POST", path, form)
        if follow and s == 303:
            s, loc2, d = self.req("GET", loc)
        return s, loc, d

def imap_ok(user, pw):
    try:
        m = imaplib.IMAP4("127.0.0.1", 10145, timeout=10); m.login(user, pw); m.logout(); return True
    except Exception:
        return False

def count(user, box="INBOX"):
    r = subprocess.run(["podman", "exec", f"{P}-store", "doveadm", "-f", "flow", "mailbox", "status",
                        "-u", user, "messages", box], capture_output=True, text=True)
    m = re.search(r"messages=(\d+)", r.stdout)
    return int(m.group(1)) if m else None

def wait(pred, secs):
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.5)
    return False

def users_file():
    return open(os.path.join(T, "hub", "users")).read()

w = Web()
s, loc, _ = w.req("GET", "/users")
ok(s == 303 and loc == "/login", "signed out: /users sends to the sign-in page")
s, _, _ = w.req("POST", "/login", {"user": "kc", "password": "wrong-password"})
ok(s == 403 and w.cookie is None, "wrong password refused")
s, _, _ = w.req("POST", "/login", {"user": "sim", "password": os.environ["SIM_PW"]})
ok(s == 403 and w.cookie is None, "a mail user who is not an admin is refused")
s, loc, _ = w.req("POST", "/login", {"user": "kc", "password": os.environ["ADMIN_PW"]})
ok(s == 303 and w.cookie, "admin signs in with the mail password")

s, _, _ = w.req("POST", "/users/add", {"user": "x1", "password": "a" * 12, "password2": "a" * 12})
ok(s == 403 and "x1" not in users_file(), "a form without the CSRF token is refused")
s, _, _ = w.req("POST", "/users/add", {"csrf": w.csrf(), "user": "x2", "password": "a" * 12,
                                        "password2": "a" * 12}, {"Origin": "http://evil.example"})
ok(s == 403 and "x2" not in users_file(), "a cross-site form is refused")

bob, bob2 = os.environ["BOB_PW"], os.environ["BOB_PW2"]
s, _, d = w.post("/users/add", {"user": "bob", "password": bob, "password2": bob})
ok("Added bob" in d and re.search(r"^bob:\{SHA512-CRYPT\}\$6\$", users_file(), re.M), "user added with a SHA512-CRYPT hash")
ok(imap_ok("bob", bob), "the new user can sign in over IMAP at once")
s, _, d = w.post("/users/add", {"user": "Bad<name>", "password": bob, "password2": bob})
ok("lower-case letters" in d, "an invalid user name is refused")
s, _, d = w.post("/users/add", {"user": "shorty", "password": "short", "password2": "short"})
ok("at least" in d and "shorty" not in users_file(), "a short password is refused")
s, _, d = w.post("/users/passwd", {"user": "bob", "password": bob2, "password2": bob2})
ok("changed" in d and imap_ok("bob", bob2) and not imap_ok("bob", bob), "password changed: new works, old does not")

alice = os.environ["ALICE_PW"]
acct = {"new": "1", "name": "alice-up", "host": f"{P}-upstream", "tls": "none", "port": "",
        "username": "alice", "password": "", "folders": "INBOX", "deliver": "bob", "after": "keep",
        "initial": "all", "idle": "yes", "poll_seconds": "300", "enabled": "yes", "tls_verify": "yes"}
s, _, d = w.post("/accounts/save", dict(acct, action="test", password="not-it"))
ok("Sign-in failed" in d and "Nothing was saved" in d
   and not os.path.exists(os.path.join(T, "hub", "accounts.d", "alice-up.toml")),
   "Test and save reports a wrong password and saves nothing")
s, _, d = w.post("/accounts/save", dict(acct, action="test", password=alice, folders="INBOX, Nope"))
ok("Not found: Nope" in d and not os.path.exists(os.path.join(T, "hub", "accounts.d", "alice-up.toml")),
   "Test and save with a missing folder saves nothing")
s, _, d = w.post("/accounts/save", dict(acct, action="save"))
ok("needs its password" in d, "a new account without a password is refused")
s, _, d = w.post("/accounts/save", dict(acct, action="test", password=alice))
m = re.search(r"Signed in\. Folders: ([^<.]*)", d)
ok(m and "INBOX" in m.group(1).split(", ") and "Saved alice-up" in d, "Test and save signs in, lists the folders and saves")
ok(wait(lambda: count("bob") == 1, 25), "fetcher reloaded and imported the waiting mail for bob")
st = subprocess.run(["podman", "exec", f"{P}-fetch", "stat", "-c", "%a %u", "/var/lib/mailhub/secrets/alice-up"],
                    capture_output=True, text=True).stdout.strip()
ok(st == "400 5001", f"password file is 0400 and the fetcher's ({st})")
s, _, d = w.post("/accounts/save", dict(acct, action="save", password=alice))
ok("already exists" in d, "adding a second account with the same name is refused")

subprocess.run(f"printf 'Subject: pushed\\r\\nMessage-ID: <a2@outside.test>\\r\\n\\r\\nx\\r\\n' | podman exec -i {P}-upstream doveadm save -u alice", shell=True)
ok(wait(lambda: count("bob") == 2, 20), "new outside mail pushed to bob")

s, _, d = w.post("/accounts/save", dict(acct, new="", action="test", password=""))
ok("Signed in." in d and "Saved alice-up" in d, "Test and save works with the stored password")
off = dict(acct, new="", action="save", password="")
off.pop("enabled")
s, _, d = w.post("/accounts/save", off)
ok("Saved alice-up" in d and "enabled = false" in open(os.path.join(T, "hub", "accounts.d", "alice-up.toml")).read(),
   "account switched off, stored password kept")
time.sleep(6)
subprocess.run(f"printf 'Subject: while off\\r\\nMessage-ID: <a3@outside.test>\\r\\n\\r\\nx\\r\\n' | podman exec -i {P}-upstream doveadm save -u alice", shell=True)
time.sleep(6)
ok(count("bob") == 2, "a switched-off account fetches nothing")

s, _, d = w.post("/users/delete", {"user": "bob", "confirm": "yes"})
ok("change them first" in d and "bob:" in users_file(), "a user that an account delivers to cannot be deleted")
s, _, d = w.post("/users/delete", {"user": "kc", "confirm": "yes"})
ok("signed in as" in d, "the signed-in admin cannot delete themselves")
s, _, d = w.post("/accounts/delete", {"name": "alice-up", "confirm": "yes"})
gone = not os.path.exists(os.path.join(T, "hub", "accounts.d", "alice-up.toml"))
sec = subprocess.run(["podman", "exec", f"{P}-fetch", "ls", "/var/lib/mailhub/secrets"], capture_output=True, text=True).stdout
ok("Deleted alice-up" in d and gone and "alice-up" not in sec, "account deleted with its password")
s, _, d = w.post("/users/delete", {"user": "bob", "confirm": "yes"})
ok("Deleted bob" in d and "bob:" not in users_file() and not imap_ok("bob", bob2), "user deleted, login gone")

r = subprocess.run(["podman", "exec", "-i", f"{P}-admin", "mailhub-admin", "passwd", "carol", "--stdin"],
                   input=os.environ["CAROL_PW"] + "\n", capture_output=True, text=True)
ok(r.returncode == 0 and imap_ok("carol", os.environ["CAROL_PW"]), "command line: passwd adds a user")

logs = "".join(subprocess.run(["podman", "logs", f"{P}-{c}"], capture_output=True, text=True).stdout +
               subprocess.run(["podman", "logs", f"{P}-{c}"], capture_output=True, text=True).stderr
               for c in ("admin", "fetch", "store"))
files = subprocess.run(["grep", "-rl", "-e", alice, "-e", bob2, os.path.join(T, "hub")], capture_output=True, text=True).stdout
ok(alice not in logs and bob2 not in logs and not files, "no password in the logs or the site files")

# --- desktop keys
kd = os.path.join(T, "hub", "desktop-keys")
def kgen(name, *args):
    subprocess.run(["ssh-keygen", "-q", "-N", "", "-C", name, "-f", os.path.join(T, name), *args], check=True)
    return open(os.path.join(T, name + ".pub")).read().strip()
def kfp(name):
    return subprocess.run(["ssh-keygen", "-lf", os.path.join(T, name + ".pub")], capture_output=True, text=True).stdout.split()[1]
ed = kgen("k-ed", "-t", "ed25519")
rsa = kgen("k-rsa", "-t", "rsa", "-b", "3072")
weak = kgen("k-weak", "-t", "rsa", "-b", "1024")
s, _, d = w.req("GET", "/keys")
ok(s == 200 and "No keys" in d, "Desktop keys page, empty")
s, _, d = w.post("/keys/add", {"keys": ed + "\n\n" + rsa + "\n"})
ak = lambda: open(os.path.join(kd, "authorized_keys")).read()
ok("Added 2 keys." in d and ed in ak() and rsa in ak() and kfp("k-ed") in d and kfp("k-rsa") in d,
   "two keys added in one paste; fingerprints match ssh-keygen")
s, _, d = w.post("/keys/add", {"keys": ed})
ok("Added 0 keys. 1 already there." in d and ak().count(ed.split()[1]) == 1, "a key already there is not added twice")
before = ak()
for bad_text, what in ((open(os.path.join(T, "k-ed")).read(), "a private key"),
                       ('from="1.2.3.4" ' + ed, "a key with options"),
                       (weak, "a 1024-bit RSA key"),
                       ("ssh-ed25519 AAAAnotbase64!!", "bad key data"),
                       ("ssh-ed25519 " + rsa.split()[1], "a key of the wrong type")):
    s, _, d = w.post("/keys/add", {"keys": bad_text})
    ok("class=\"msg err\"" in d or "msg err" in d, f"refused: {what}")
ok(ak() == before, "nothing written by a refused paste")
k3 = kgen("k-x", "-t", "ed25519")
s, _, d = w.post("/keys/add", {"keys": k3.rsplit(" ", 1)[0] + " <script>x</script>"})
ok("<script>x" not in d and "&lt;script&gt;" in d, "a key comment is shown escaped")
s, _, d = w.post("/keys/delete", {"fp": kfp("k-rsa")})
ok("tick" in d and rsa in ak(), "removing a key needs 'sure'")
s, _, d = w.post("/keys/delete", {"fp": kfp("k-rsa"), "confirm": "yes"})
rem = open(os.path.join(kd, "removed")).read()
ok("Removed " + kfp("k-rsa") in d and rsa.split()[1] not in ak() and rsa.split()[1] in rem,
   "key removed, and remembered so install.sh does not copy it in again")
s, _, d = w.post("/keys/add", {"keys": rsa})
ok("Added 1 key." in d and rsa.split()[1] not in open(os.path.join(kd, "removed")).read(), "adding it back clears the removal")

# --- import from Thunderbird
with open(os.path.join(T, "hub", "accounts.d", "lan.toml"), "w") as fh:
    fh.write('[[account]]\nname = "lan"\nenabled = false\nhost = "lan.example.net"\nusername = "kc"\ndeliver = "kc"\n')
s, _, d = w.req("GET", "/accounts")
ok("/accounts/import" in d, "the Accounts page links to the import")
s, _, d = w.req("GET", "/accounts/import")
ok(s == 200 and "profile abc.default" in d and "me@example.org @ mail.example.org" in d,
   "the desktop's Thunderbird profile is read")
ok("POP3" in d and "Local Folders" not in d, "POP3 is listed as not imported; Local Folders left out")
ok(d.count("already here") == 1, "an account already on the hub is marked")
links = re.findall(r'href="(/accounts/edit\?import[^"]+)"', d)
ok(len(links) == 2, f"two accounts to add ({len(links)})")
gm = [l for l in links if "gmail" in l]
s, _, d = w.req("GET", html.unescape(gm[0]) if gm else "/")
ok(s == 200 and 'value="imap.gmail.com"' in d and 'value="me.test@gmail.com"' in d and "app password" in d
   and "Add an account" in d, "Add… fills in the new-account form, with the app-password note for OAuth")
ok(re.search(r"name=name value='me\.test-at-gmail\.com'", d) is not None, "a name is suggested from the address")
s, _, d = w.req("GET", "/accounts/edit?import=1&name=x&host=h&note=<b>evil</b>")
ok("evil" not in d, "the form's note is the hub's own, not taken from the link")
# an uploaded prefs.js
pj = open(os.path.join(T, "dhome", ".thunderbird", "abc.default", "prefs.js"), "rb").read()
def upload(data, csrf):
    b = "----mhtest"
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"csrf\"\r\n\r\n{csrf}\r\n"
            f"--{b}\r\nContent-Disposition: form-data; name=\"prefs\"; filename=\"prefs.js\"\r\n"
            f"Content-Type: application/javascript\r\n\r\n").encode() + data + f"\r\n--{b}--\r\n".encode()
    return w.req("POST", "/accounts/import", None, {"Content-Type": f"multipart/form-data; boundary={b}",
                 "Content-Length": str(len(body)), "Origin": "http://127.0.0.1:10180"}, body)
s, _, d = upload(pj, w.csrf())
ok(s == 200 and "uploaded file" in d and "lan.example.net:1143" in d, "an uploaded prefs.js is read")
s, _, d = upload(b"not prefs", w.csrf())
ok("no mail accounts in that file" in d, "a file with no accounts is reported")
s, _, d = upload(pj, "wrong")
ok(s == 403, "an upload without the CSRF token is refused")
os.unlink(os.path.join(T, "hub", "accounts.d", "lan.toml"))

# --- the Thunderbird relay
s, _, d = w.req("GET", "/accounts")
ok('href="/relay"' in d, "the Accounts page links to the relay")
s, _, d = w.req("GET", "/relay")
ok(s == 200 and "me.test@gmail.com @ imap.gmail.com" in d and "<select name=d1>" in d
   and "value='abc.default/server2'" in d, "the relay page lists the desktop's Thunderbird accounts")
s, _, d = w.post("/relay/save", {"n": "4", "s1": "abc.default/server2", "d1": "sim", "s0": "abc.default/server1", "d0": ""})
rp = os.path.join(T, "hub", "relay", "relay.toml")
rt = open(rp).read() if os.path.exists(rp) else ""
ok("Saved." in d and 'server = "server2"' in rt and 'deliver = "sim"' in rt and "server1" not in rt,
   "saving writes relay.toml with the relayed account only")
ok("<option value='sim' selected>" in d and "Waiting for the desktop" in d, "the page shows the choice, waiting for the desktop")
import hashlib
want = hashlib.sha256(open(rp, "rb").read()).hexdigest()[:16]
with open(os.path.join(T, "dhome", ".mailhub-relay-status"), "w") as fh:
    fh.write(f"applied={want}\nwhen=2026-12-21T12:00:00Z\nok=1\nversion=2 (Maildir cache)\n"
             "abc.default: me.test@gmail.com -> sim\n")
os.chmod(os.path.join(T, "dhome", ".mailhub-relay-status"), 0o644)
with open(os.path.join(T, "dhome", ".mailhub-tbwatch-status"), "w") as fh:
    fh.write("when=x\nwatching=1\ndelivered=42\nlast=2026-12-21T12:05:00Z sim/INBOX\nerror=Sent: refused\n")
os.chmod(os.path.join(T, "dhome", ".mailhub-tbwatch-status"), 0o644)
s, _, d = w.req("GET", "/relay")
ok("Applied in the desktop at 2026-12-21T12:00:00Z" in d and "-&gt; sim" in d and "version=" not in d,
   "the desktop's result is shown")
ok("so far: 42 messages; the last at 2026-12-21T12:05:00Z sim/INBOX" in d and "Last delivery failed: Sent: refused" in d,
   "the delivery count and the last error are shown")
s, _, d = w.post("/relay/save", {"n": "4", "s1": "abc.default/server9", "d1": "sim"})
ok("not known" in d and 'server = "server2"' in open(rp).read(), "an unknown account is refused")
s, _, d = w.post("/relay/save", {"n": "4", "s1": "abc.default/server2", "d1": "nobody"})
ok("not known" in d, "an unknown user is refused")
s, _, d = w.post("/relay/save", {"n": "4"})
ok("Nothing is relayed." in d and "[[relay]]" not in open(rp).read(), "all off: nothing relayed")

# --- the users' filters (Rules)
s, _, d = w.req("GET", "/rules")
ok(s == 200 and "<h2>sim</h2>" in d and "value='abc.default/server1'" in d and "Filters: none" in d,
   "the Rules page lists the users and the desktop's Thunderbird accounts")
s, _, d = w.post("/rules/follow", {"user": "sim", "src": "abc.default/server1"})
dfile = os.path.join(T, "dhome", ".thunderbird", "abc.default", "ImapMail", "mail.example.org", "msgFilterRules.dat")
hfile = os.path.join(T, "hub", "rules", "sim.dat")
ok("now follow" in d and os.path.exists(hfile) and open(hfile, "rb").read() == open(dfile, "rb").read(),
   "Follow copies the account's filters for the user at once")
ok("followed from the desktop" in d and "2 filters, 2 of them run on new mail" in d and "1 cannot run here" in d
   and "cardbook" in d, "the page says what the filters hold and what cannot run here")
with open(dfile, "a") as fh:
    fh.write('name="More"\nenabled="yes"\ntype="17"\naction="Mark read"\ncondition="ALL"\n')
for _ in range(30):
    if b'name="More"' in open(hfile, "rb").read():
        break
    time.sleep(1)
ok(b'name="More"' in open(hfile, "rb").read(), "a change in Thunderbird is copied in within seconds")
with open(os.path.join(T, "hub", "rules", "sim.log"), "w") as fh:
    fh.write("2026-12-22T10:00:00Z uid 7 'hi': Lists -> move to Lists\n")
s, _, d = w.req("GET", "/rules")
ok("Last done" in d and "move to Lists" in d, "what the filters did is shown")
def upload_rules(user, data):
    b = "----mhrules"
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"csrf\"\r\n\r\n{w.csrf()}\r\n"
            f"--{b}\r\nContent-Disposition: form-data; name=\"user\"\r\n\r\n{user}\r\n"
            f"--{b}\r\nContent-Disposition: form-data; name=\"rules\"; filename=\"msgFilterRules.dat\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{b}--\r\n".encode()
    s, loc, _ = w.req("POST", "/rules/upload", None, {"Content-Type": f"multipart/form-data; boundary={b}",
                      "Content-Length": str(len(body)), "Origin": "http://127.0.0.1:10180"}, body)
    return w.req("GET", loc) if loc else (s, loc, "")
s, _, d = upload_rules("sim", b'version="9"\nname="Up"\nenabled="yes"\ntype="17"\naction="Mark read"\ncondition="ALL"\n')
ok("uploaded; they run on new mail" in d and b'name="Up"' in open(hfile, "rb").read() and "uploaded (" in d,
   "a msgFilterRules.dat is uploaded for a user")
time.sleep(12)
ok(b'name="Up"' in open(hfile, "rb").read(), "an uploaded file is not replaced from the desktop")
s, _, d = upload_rules("sim", b"not filters at all")
ok("no filters in that file" in d and b'name="Up"' in open(hfile, "rb").read(), "a file without filters is refused")
s, _, d = upload_rules("nobody", b'name="x"\n')
ok("not known" in d, "an unknown user is refused")
s, _, d = w.post("/rules/remove", {"user": "sim"})
ok("sure" in d and os.path.exists(hfile), "removing needs sure")
s, _, d = w.post("/rules/remove", {"user": "sim", "confirm": "yes"})
ok("no filters now" in d and not os.path.exists(hfile) and "Filters: none" in d, "the user's filters removed")

# --- the mail agent (Agent)
SP = os.path.join(T, "spool")
def put(path, obj):
    with open(os.path.join(SP, *path.split("/")), "w") as fh:
        json.dump(obj, fh)
w.post("/relay/save", {"n": "4", "s1": "abc.default/server2", "d1": "sim"})
s, _, d = w.req("GET", "/agent")
ok(s == 200 and "has not reported on the agent" in d and 'value="me.test@gmail.com"' in d,
   "the Agent page: no report from the desktop yet; the relayed account's address is suggested")
s, _, d = w.post("/agent/save", {"user": "sim", "enabled": "yes", "instructions": "Answer for Sim.\r\nSign as Sim.",
                                 "addresses": "me.test@gmail.com, Other@X.org", "hourly_limit": "5", "model": "sonnet"})
cfg = json.load(open(os.path.join(T, "hub", "agent", "sim.json")))
ok("The agent answers sim" in d and cfg == {"enabled": True, "instructions": "Answer for Sim.\nSign as Sim.",
   "addresses": ["me.test@gmail.com", "other@x.org"], "hourly_limit": 5, "model": "sonnet", "approvers": [],
   "timezone": "UTC", "sort_hourly_limit": 60, "jobs": False}, "the agent's settings are saved")
s, _, d = w.post("/agent/save", {"user": "sim", "enabled": "yes", "instructions": "x", "addresses": "", "hourly_limit": "5",
                                 "model": "sonnet", "approvers": "Boss@Example.com", "timezone": "America/Los_Angeles"})
cfg = json.load(open(os.path.join(T, "hub", "agent", "sim.json")))
ok(cfg.get("approvers") == ["boss@example.com"] and cfg.get("timezone") == "America/Los_Angeles"
   and 'value="boss@example.com"' in w.req("GET", "/agent")[2], "approvers for approval by email and their time zone are saved")
s, _, d = w.post("/agent/save", {"user": "sim", "enabled": "yes", "instructions": "x", "addresses": "", "hourly_limit": "5",
                                 "model": "sonnet", "approvers": "boss@example.com", "timezone": "Mars/Olympus"})
ok("not a time zone" in d and json.load(open(os.path.join(T, "hub", "agent", "sim.json"))).get("timezone") == "America/Los_Angeles",
   "a time zone that does not exist is refused")
s, _, d = w.post("/agent/save", {"user": "sim", "enabled": "yes", "instructions": "x", "addresses": "", "hourly_limit": "5",
                                 "model": "sonnet", "alerts": "Boss@Example.com", "alerts_skip": "Kevin  Boss, Ann Other"})
cfg = json.load(open(os.path.join(T, "hub", "agent", "sim.json")))
ok(cfg.get("alerts") == ["boss@example.com"] and cfg.get("alerts_skip") == ["Kevin Boss", "Ann Other"]
   and 'value="Kevin Boss, Ann Other"' in w.req("GET", "/agent")[2], "LinkedIn alerts: the addresses and who to leave out are saved")
s, _, d = w.post("/agent/save", {"user": "sim", "addresses": "not-an-address", "hourly_limit": "5", "model": "sonnet"})
ok("not an address" in d and json.load(open(os.path.join(T, "hub", "agent", "sim.json")))["enabled"], "a bad address is refused")
put("status/agent.json", {"signed_in": True, "auth": {"email": "owner@example.com", "subscriptionType": "max"},
                          "version": "9.9.9 (Claude Code)", "answered": 2, "failed": 0, "queued": 0,
                          "last": {"ok": True, "action": "reply", "reason": "a question", "when": "2026-12-22T10:00:00Z"}})
put("status/tbsend.json", {"addon_polled": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "sent": 1, "failed": 0,
                           "queued": 0, "last": None})
s, _, d = w.req("GET", "/agent")
ok("signed in as owner@example.com (max)" in d and "Thunderbird is sending" in d, "the page shows the desktop's reports")
s, _, d = w.post("/agent/login", {})
ok("sign-in window opens" in d and os.path.exists(os.path.join(SP, "status", "claude-login-request")),
   "Sign in Claude asks the desktop for the sign-in window")
draft = {"id": "sim-7-1", "user": "sim", "to": ["a@example.com"], "subject": "Re: Hello", "body": "Draft text",
         "reply_to": "<h@x>", "reason": "needs you", "original": {"from": "A <a@example.com>", "subject": "Hello"}}
put("drafts/sim-7-1.json", draft)
put("drafts/sim-8-1.json", dict(draft, id="sim-8-1", subject="Re: Other"))
s, _, d = w.req("GET", "/agent")
ok("Re: Hello" in d and ">Draft text</textarea>" in d and "Re: Other" in d, "drafts waiting for approval are listed")
s, _, d = w.req("GET", "/agent?draft=sim-8-1")
ok(s == 200 and d.index("Waiting for approval") < d.index("The mail agent answers mail") and d.index("Re: Other") < d.index("Re: Hello"),
   "the link in a request for approval: that draft first, at the top of the page")
s, _, d = w.req("GET", "/agent?draft=sim-9-9")
ok("not waiting any more" in d and "Re: Hello" in d, "a link to a draft that is done says so")
s, _, d = w.post("/agent/draft", {"id": "sim-7-1", "op": "send", "body": "Edited text\r\n"})
sent = json.load(open(os.path.join(SP, "send", "sim-7-1.json")))
ok("Sent to Thunderbird" in d and sent["body"] == "Edited text" and sent["to"] == ["a@example.com"]
   and not os.path.exists(os.path.join(SP, "drafts", "sim-7-1.json")), "an approved draft, as edited, goes to the send queue")
s, _, d = w.post("/agent/draft", {"id": "sim-8-1", "op": "discard"})
ok("Discarded" in d and not os.path.exists(os.path.join(SP, "drafts", "sim-8-1.json"))
   and not os.path.exists(os.path.join(SP, "send", "sim-8-1.json")), "a discarded draft is gone, not sent")
s, _, d = w.post("/agent/draft", {"id": "../x", "op": "send"})
ok("unknown draft" in d, "a bad draft id is refused")
lg = open(os.path.join(T, "hub", "rules", "sim.log")).read()
ok("approved and sent to Thunderbird" in lg and "discarded" in lg, "approvals go in the user's log")
rules = [{"name": "Invoices", "match": "all", "action": "no reply", "hits": 3,
          "conditions": [{"field": "subject", "op": "contains", "value": "Invoice"}]},
         {"name": "FAQ", "match": "all", "action": "canned reply", "reply_text": "See the FAQ.",
          "conditions": [{"field": "subject", "op": "contains", "value": "how do I"}]}]
with open(os.path.join(T, "hub", "rules", "sim.agent.json"), "w") as fh:
    json.dump({"rules": rules}, fh)
s, _, d = w.req("GET", "/agent")
ok("Invoices" in d and "fixed reply" in d and "See the FAQ." in d, "the agent's rules are listed")
s, _, d = w.post("/agent/rule-delete", {"user": "sim", "n": "0", "name": "Invoices"})
left = json.load(open(os.path.join(T, "hub", "rules", "sim.agent.json")))["rules"]
ok("deleted" in d and [r["name"] for r in left] == ["FAQ"], "an agent rule is deleted")
s, _, d = w.post("/agent/rule-delete", {"user": "sim", "n": "0", "name": "Invoices"})
ok("changed meanwhile" in d and len(json.load(open(os.path.join(T, "hub", "rules", "sim.agent.json")))["rules"]) == 1,
   "a delete of a rule that moved is refused")

s, _, _ = w.post("/logout", {})
s, loc, _ = w.req("GET", "/users")
ok(loc == "/login", "signed out")
s, loc, _ = w.req("GET", "/agent?draft=sim-7-1")
s2, _, d = w.req("GET", loc)
ok(loc == "/login?draft=sim-7-1" and "name=draft value=\"sim-7-1\"" in d, "a link to a draft, signed out: the sign-in page keeps it")
s, loc, _ = w.req("POST", "/login", {"user": "kc", "password": os.environ["ADMIN_PW"], "draft": "sim-7-1"})
s2, loc2, _ = w.req("POST", "/login", {"user": "kc", "password": os.environ["ADMIN_PW"], "draft": "//evil.example/x"})
ok(loc == "/agent?draft=sim-7-1" and loc2 == "/users", "(and goes there after signing in; nothing else is followed)")
fl = subprocess.run(["podman", "logs", f"{P}-fetch"], capture_output=True, text=True).stderr
ok(fl.count("configuration changed; restarting") >= 3, "fetcher restarted on each account change")
print("ALL PASS" if not fail else "SOME FAILED")
sys.exit(fail)
PY
rc=$?
[ $rc = 0 ] || { echo "== admin log"; podman logs $P-admin 2>&1 | tail -15; echo "== fetch log"; podman logs $P-fetch 2>&1 | tail -15; }
exit $rc
