#!/bin/bash
# Another hub's vault, end to end: two hubs installed with deploy/install.sh
# beside any other (images tagged dev): A (mhbk) and B (mhvt), B with a vault
# published on this machine's address.
#  1. B makes a pairing code; A pairs with it (Backup -> Another hub) and
#     backs up there. B keeps the backups and cannot read them.
#  2. B, still new, makes a mirror code from its first page; A pairs with it
#     as a mirror; B restores A's backup and is its standby, on hold; a newer
#     backup of A is restored too; B is promoted.
# Checks also: a code works once, a code whose host key is not the vault's
# is refused, the vault's users get sftp in their own directory and nothing
# else. Everything is removed afterwards (KEEP=1 leaves it).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
KEEP=${KEEP:-0}
IP=$(ip -4 -o addr show scope global | awk '{print $4}' | cut -d/ -f1 | head -1)
[ -n "$IP" ] || { echo "no address of this machine to publish the vault on"; exit 1; }
export MAILHUB_IMAGE_TAG=dev MAILHUB_DESKTOP_PUBLISH= MAILHUB_LOCAL_KEYS=none MAILHUB_XPRA_HOSTS=
Q=${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd
SD=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
DATA=${XDG_DATA_HOME:-$HOME/.local/share}/pod-mail

uninstall() { # name
  local N=$1
  systemctl --user disable -q --now $N-backup.timer $N-drill.timer $N-ctl.path $N-standby.timer 2>/dev/null
  systemctl --user stop $N-admin $N-fetch $N-store $N-vault 2>/dev/null
  rm -f "$Q"/$N.network "$Q"/$N-*.volume "$Q"/$N-*.container "$SD"/$N-*
  systemctl --user daemon-reload
  podman rm -f -v -t 2 $N-backup-run $N-vault $N-admin $N-fetch $N-store >/dev/null 2>&1
  for v in $(podman volume ls -q | grep "^$N-"); do podman volume rm -f "$v" >/dev/null; done
  podman network rm -f $N >/dev/null 2>&1
  rm -rf "$DATA/$N"
}
cleanup() {
  uninstall mhbk; uninstall mhvt
  [ -n "${T:-}" ] && podman unshare rm -rf "$T"
}
cleanup
T=$(mktemp -d); chmod 755 "$T"
[ "$KEEP" = 1 ] || trap cleanup EXIT
PW=$(head -c 18 /dev/urandom | base64 | tr -d '/+=')
echo "== install A (mhbk) and B (mhvt, its vault on $IP:10122)"
echo "$PW" | MAILHUB_NAME=mhbk MAILHUB_IMAP_PUBLISH=127.0.0.1:10163 MAILHUB_ADMIN_PUBLISH=127.0.0.1:10193 \
  MAILHUB_VAULT_PUBLISH= bash "$HERE/deploy/install.sh" "$T/a" --admin kc > "$T/install-a.log" 2>&1 \
  || { tail -20 "$T/install-a.log"; exit 1; }
echo "$PW" | MAILHUB_NAME=mhvt MAILHUB_IMAP_PUBLISH=127.0.0.1:10164 MAILHUB_ADMIN_PUBLISH=127.0.0.1:10194 \
  MAILHUB_VAULT_PUBLISH=$IP:10122 bash "$HERE/deploy/install.sh" "$T/b" --admin vk > "$T/install-b.log" 2>&1 \
  || { tail -20 "$T/install-b.log"; exit 1; }
grep -q "vault for other hubs' backups: $IP:10122" "$T/install-b.log" && echo "PASS  B's install says where its vault is" \
  || { echo "FAIL  B's install says where its vault is"; grep -i vault "$T/install-b.log"; }
export T PW IP DATA

python3 - <<'PY'
import http.client, imaplib, json, os, re, subprocess, time, urllib.parse, base64
T, PW, IP, DATA = (os.environ[k] for k in ("T", "PW", "IP", "DATA"))
fail = 0
def ok(c, what):
    global fail
    print(("PASS  " if c else "FAIL  ") + what, flush=True)
    fail |= not c

class Admin:
    def __init__(self, port, ctl):
        self.port, self.ctl, self.cookie, self.csrf = port, ctl, "", ""
    def req(self, method, path, form=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        h = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"}
        if self.cookie:
            h["Cookie"] = self.cookie
        body = None
        if form is not None:
            body = urllib.parse.urlencode(dict(form, csrf=self.csrf))
            h["Content-Type"] = "application/x-www-form-urlencoded"
        c.request(method, path, body, h)
        r = c.getresponse()
        d = r.read().decode()
        if r.getheader("Set-Cookie"):
            self.cookie = r.getheader("Set-Cookie").split(";")[0]
        return r.status, r.getheader("Location") or "", d
    def login(self, user, pw, secs=180):
        self.cookie = ""
        end = time.time() + secs
        while time.time() < end:
            try:
                s, loc, d = self.req("POST", "/login", {"user": user, "password": pw})
                if s == 303:
                    _, _, d2 = self.req("GET", "/backup")
                    m = re.search(r'name=csrf value="([^"]+)"', d2)
                    self.csrf = m.group(1) if m else ""
                    return loc
            except OSError:
                pass
            time.sleep(2)
        return None
    def status(self, name):
        try:
            return json.load(open(os.path.join(self.ctl, "status.json")))["destinations"].get(name, {})
        except (OSError, ValueError, KeyError):
            return {}
    def vault(self):
        try:
            return json.load(open(os.path.join(self.ctl, "vault", "status.json")))
        except (OSError, ValueError):
            return {}
def wait(cond, secs=180):
    end = time.time() + secs
    while time.time() < end:
        try:
            if cond():
                return True
        except Exception:
            pass
        time.sleep(1)
    return False
def append_ok(m, msg):
    typ, data = m.append("INBOX", None, None, msg)
    assert typ == "OK", f"IMAP APPEND: {typ} {data}"
def sh(*a, **kw):
    return subprocess.run(list(a), capture_output=True, text=True, **kw)
def code_of(page):
    m = re.search(r"pmpair1:[A-Za-z0-9_-]+", page)
    return m.group(0) if m else ""
def active(u):
    return sh("systemctl", "--user", "is-active", u).stdout.strip()

A = Admin(10193, f"{DATA}/mhbk/ctl")
B = Admin(10194, f"{DATA}/mhvt/ctl")
ok(A.login("kc", PW) is not None and B.login("vk", PW) is not None, "both admins sign in")
ok(wait(lambda: B.vault().get("fingerprint", "").startswith("SHA256:"), 120), "B's vault runs and shows its host key")
s, _, d = B.req("GET", "/backup")
ok("Other hubs' backups" in d and f"{IP}:10122" in d and B.vault()["fingerprint"] in d,
   "B's Backup page shows its vault: the address and the host key")
s, _, d = A.req("GET", "/backup")
ok("no vault" in d or "gives it a vault" in d, "A, with no vault, says how to get one")

# --- 1. space: A's backups kept on B
s, _, d = B.req("POST", "/vault/code", {"mode": "space"})
code = code_of(d)
ok(code.startswith("pmpair1:") and "works once" in d, "B makes a pairing code")
# a tampered code: another host key
j = json.loads(base64.urlsafe_b64decode(code[8:] + "=" * (-len(code) % 4)))
bad = dict(j, f="SHA256:" + "A" * 43)
badcode = "pmpair1:" + base64.urlsafe_b64encode(json.dumps(bad).encode()).decode().rstrip("=")
s, _, d = A.req("POST", "/backup/add", {"kind": "hub", "name": "wrongkey", "code": badcode,
                                       "password": "bk-" + PW, "password2": "bk-" + PW})
ok(wait(lambda: A.status("wrongkey").get("pair_error")) and "not the one in the pairing code" in A.status("wrongkey")["pair_error"],
   f"a code whose host key is not the vault's is refused ({A.status('wrongkey').get('pair_error', '')[:70]})")
ok(os.path.exists(f"{DATA}/mhvt/ctl/vault/token.json"), "and B's code is still unused")
A.req("POST", "/backup/remove", {"name": "wrongkey", "confirm": "yes"})
s, _, d = A.req("POST", "/backup/add", {"kind": "hub", "name": "hubb", "code": code,
                                       "password": "bk-" + PW, "password2": "bk-" + PW})
ok("Saved hubb" in d, "A: Another hub, with the code")
ok(wait(lambda: A.status("hubb").get("paired")), f"A pairs with B's vault ({A.status('hubb').get('pair_error', '')})")
ok(wait(lambda: A.status("hubb").get("last_ok")), f"A backs up to it ({A.status('hubb').get('last_error', '')})")
ok(wait(lambda: any(c["user"] == "c-mhbk" and c["mode"] == "space" and c["snapshots"] >= 1
                    for c in B.vault().get("clients", [])), 60), "B's vault lists A's backups")
s, _, d = B.req("GET", "/backup")
ok("mhbk" in d and "keeps its backups" in d, "B's Backup page lists A")
r = sh("podman", "run", "--rm", "--entrypoint", "ls", "-v", "mhvt-vault:/v:ro", "localhost/mailhub-backup:dev", "/v/mirror")
ok(r.returncode == 0 and r.stdout.strip() == "", "B has no password for A's backups: it cannot read them")
# the code again: once only
s, _, d = A.req("POST", "/backup/add", {"kind": "hub", "name": "again", "code": code,
                                       "password": "bk-" + PW, "password2": "bk-" + PW})
ok(wait(lambda: A.status("again").get("pair_error")), f"the code works once ({A.status('again').get('pair_error', '')[:60]})")
A.req("POST", "/backup/remove", {"name": "again", "confirm": "yes"})
# what A's key gets on B: sftp in its own directory, and nothing else
key = f"{T}/akey"
sh("podman", "run", "--rm", "--entrypoint", "sh", "-v", "mhbk-secrets:/s:ro", "-v", f"{T}:/t", "localhost/mailhub-backup:dev",
   "-c", "cp /s/backup-hubb.ssh-key /t/akey && cp /s/backup-hubb.known_hosts /t/akh && chmod 600 /t/akey")
sh("podman", "unshare", "chown", "0:0", key, f"{T}/akh")
sshargs = ["podman", "run", "--rm", "--entrypoint", "ssh", "-v", f"{T}:/t:ro", "localhost/mailhub-backup:dev",
           "-i", "/t/akey", "-o", "UserKnownHostsFile=/t/akh", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes",
           "-p", "10122"]
r = sh(*sshargs, f"c-mhbk@{IP}", "id")
ok(r.returncode != 0 or "uid=" not in r.stdout, "the vault's user runs no command")
r = sh("podman", "run", "--rm", "--entrypoint", "sh", "-v", f"{T}:/t:ro", "localhost/mailhub-backup:dev", "-c",
       f"printf 'ls /\\nls ../..\\nls /repo\\ncd /vault\\n' | sftp -i /t/akey -o UserKnownHostsFile=/t/akh -o BatchMode=yes -P 10122 c-mhbk@{IP} 2>&1")
ok("/repo" in r.stdout and "config" in r.stdout and "clients" not in r.stdout and "mirror" not in r.stdout
   and "No such file" in r.stdout, "sftp sees its own repository only")
r = sh(*sshargs, "-W", "127.0.0.1:2222", f"c-mhbk@{IP}", timeout=30, stdin=subprocess.DEVNULL)
ok(r.returncode != 0 and "prohibited" in r.stderr, "no forwarding")

# --- 2. a mirror: B (still a new hub) becomes A's standby
loc = B.login("vk", PW)
ok(loc == "/start", f"B is still a new hub ({loc})")
s, _, d = B.req("GET", "/start")
ok("A mirror of another hub" in d and "Make a pairing code for the other hub" in d, "B's first page offers a mirror")
s, _, d = B.req("POST", "/vault/code", {"mode": "mirror", "standby": "yes"})
mcode = code_of(d)
ok(mcode and "standby" in d, "B makes a mirror code")
# while a code is open: a wrong token is refused (the vault's account is then unlocked)
ok(wait(lambda: sh("podman", "exec", "mhvt-vault", "grep", "-c", "^enroll:\\$6", "/etc/shadow").stdout.strip() == "1", 15),
   "the vault takes the new code")
r = sh("podman", "run", "--rm", "--entrypoint", "sh", "-v", f"{T}:/t:ro", "localhost/mailhub-backup:dev", "-c",
       "printf '#!/bin/sh\\necho not-the-token-at-all-xxxxx\\n' > /tmp/ap && chmod 700 /tmp/ap && "
       f"echo '{{}}' | SSH_ASKPASS=/tmp/ap SSH_ASKPASS_REQUIRE=force ssh -T -o UserKnownHostsFile=/t/akh "
       f"-o PubkeyAuthentication=no -o NumberOfPasswordPrompts=1 -p 10122 enroll@{IP}", timeout=60)
ok(r.returncode != 0 and "user" not in r.stdout and wait(lambda: "Failed password for enroll" in sh("podman", "logs", "--since", "1m", "mhvt-vault").stderr, 10), "the pairing user needs the code's token, not another")
m = imaplib.IMAP4("127.0.0.1", 10163); m.login("kc", PW)
for i in range(4):
    append_ok(m, f"From: a@example.com\r\nSubject: a{i}\r\n\r\nbody {i}\r\n".encode())
m.logout()
s, _, d = A.req("POST", "/backup/add", {"kind": "hub", "name": "mirrorb", "code": mcode, "generate": "yes"})
ok(wait(lambda: A.status("mirrorb").get("last_ok")), f"A pairs as a mirror and backs up ({A.status('mirrorb').get('pair_error', '')}"
   f"{A.status('mirrorb').get('last_error', '')})")
s, _, d = A.req("GET", "/backup")
ok("a mirror: the other hub can restore these backups" in d, "A's page says the other hub can restore them")
# (A's second pairing is a vault user of its own: c-mhbk is the first one's)
mirror = ""
def find_mirror():
    global mirror
    mirror = next((c["user"] for c in B.vault().get("clients", []) if c.get("mode") == "mirror"), "")
    return mirror
ok(wait(find_mirror, 60) and mirror != "c-mhbk", f"B's vault keeps A's mirror apart from its first backups ({mirror})")
ok(wait(lambda: json.load(open(f"{DATA}/mhvt/ctl/vault/standby.json")).get("client") == mirror, 30),
   "B is A's standby")
B.req("POST", "/vault/standby", {"client": mirror, "on": "now"})
ok(wait(lambda: json.load(open(f"{T}/b/hold")).get("reason") == "standby", 300), "B restores A's backup, on hold")
ok(wait(lambda: active("mhvt-store") == "active" and active("mhvt-admin") == "active", 120), "B starts again")
def count(port):
    m = imaplib.IMAP4("127.0.0.1", port); m.login("kc", PW)
    n = int(m.select("INBOX")[1][0]); m.logout()
    return n
ok(wait(lambda: count(10164) == 4, 60), "B has A's mail, and A's users")
loc = B.login("kc", PW)
s, _, d = B.req("GET", "/users")
ok("is a standby of hub mhbk" in d and "Promote" in d and "Resume</button>" not in d,
   "B's pages: a standby of A, with Promote (not Resume)")
s, _, d = B.req("GET", "/backup")
ok("no backup for two days" not in d and "need you" not in d, "no backup warnings on a standby")
before = len(open(f"{DATA}/mhvt/ctl/backup.log").read())
B.req("POST", "/backup/run", {})
ok(wait(lambda: "this hub is a standby" in open(f"{DATA}/mhvt/ctl/backup.log").read()[before:], 120),
   "a standby makes no backups (they would be A's)")
ok(wait(lambda: "on hold" in sh("podman", "logs", "mhvt-fetch").stderr + sh("podman", "logs", "mhvt-fetch").stdout, 60),
   "a standby fetches nothing")
# a newer backup of A
m = imaplib.IMAP4("127.0.0.1", 10163); m.login("kc", PW)
append_ok(m, b"From: a@example.com\r\nSubject: newer\r\n\r\nnewer\r\n"); m.logout()
last = A.status("mirrorb").get("last_ok", 0)
A.req("POST", "/backup/run", {"name": "mirrorb"})
ok(wait(lambda: A.status("mirrorb").get("last_ok", 0) > last), "A backs up again")
snap = A.status("mirrorb").get("snapshot")
B.login("kc", PW)
s, loc, d = B.req("POST", "/vault/standby", {"client": mirror, "on": "now"})
ok("Looking for a new snapshot" in urllib.parse.unquote_plus(loc), "Restore its newest now")
ok(wait(lambda: json.load(open(f"{T}/b/hold")).get("snapshot") == snap, 300), "B restores the newer one too")
ok(wait(lambda: count(10164) == 5, 120), "B has the newer mail")
B.login("kc", PW)
s, loc, d = B.req("POST", "/hold/promote", {})
ok(os.path.exists(f"{T}/b/hold"), "Promote without the tick does nothing")
s, loc, d = B.req("POST", "/hold/promote", {"confirm": "yes"})
ok(wait(lambda: not os.path.exists(f"{T}/b/hold"), 60), "Promote: the hold is lifted")
ok(json.load(open(f"{DATA}/mhvt/ctl/vault/standby.json")) == {}, "B is not a standby any more")
s, _, d = B.req("GET", "/users")
ok("standby" not in d.split("<h1")[0], "B's pages say nothing of a standby")
raise SystemExit(fail)
PY
rc=$?
[ $rc = 0 ] && echo "ALL PASS" || echo "SOME FAILED"
exit $rc
