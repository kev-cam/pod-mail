#!/bin/bash
# First-admin setup in the browser: while no admin can sign in, the admin
# service keeps a one-time key and serves /setup?token=KEY. Two hubs: one
# whose admin.toml names the admin (kc) who has no password yet, one with
# no admins listed (the name is chosen on the page and added to
# admin.toml). Everything is removed afterwards (KEEP=1 leaves it running).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-setup
P=mhs
KEEP=${KEEP:-0}

cleanup() {
  podman rm -f -v -t 2 $P-store $P-admin >/dev/null 2>&1
  podman network rm -f $NET >/dev/null 2>&1
  [ -n "${T:-}" ] && rm -rf "$T"
}

echo "== build"
podman build -q -t localhost/mailhub-store:dev "$HERE/store" >/dev/null || exit 1
cleanup
T=$(mktemp -d); chmod 755 "$T"
[ "$KEEP" = 1 ] || trap cleanup EXIT
podman network create $NET >/dev/null

for s in listed open fresh; do mkdir -p "$T/$s"; : > "$T/$s/users"; chmod 644 "$T/$s/users"; done
printf '# admins\nadmins = ["kc"]\ndefault_admin = false\nstore_host = "%s-store"\n' $P > "$T/listed/admin.toml"
printf 'admins = []\ndefault_admin = false\nstore_host = "%s-store"\n' $P > "$T/open/admin.toml"
printf 'admins = []\nstore_host = "%s-store"\n' $P > "$T/fresh/admin.toml"
chmod 644 "$T"/*/admin.toml
export P T

python3 - <<'PY'
import http.client, imaplib, os, re, subprocess, sys, time, urllib.parse
P, T = os.environ["P"], os.environ["T"]
fail = 0
def ok(c, what):
    global fail
    print(("PASS  " if c else "FAIL  ") + what)
    fail |= not c

def start(site):
    subprocess.run(["bash", "-c", f"""
      podman rm -f -v -t 2 {P}-store {P}-admin >/dev/null 2>&1
      podman run -d --name {P}-store --network mailhub-setup -v {T}/{site}:/etc/mailhub:z -p 127.0.0.1:10146:143 localhost/mailhub-store:dev >/dev/null
      podman run -d --name {P}-admin --network mailhub-setup -v {T}/{site}:/etc/mailhub:z -p 127.0.0.1:10181:8080 localhost/mailhub-store:dev admin >/dev/null
      sleep 4"""], check=True)

def req(method, path, form=None, cookie=None, origin=True):
    c = http.client.HTTPConnection("127.0.0.1", 10181, timeout=30)
    h = {"Host": "127.0.0.1:10181"}
    if origin == "browser":
        # what a browser sends for a same-site form POST from a page
        # whose referrer policy hides the origin
        h["Origin"] = "null"
        h["Sec-Fetch-Site"] = "same-origin"
    elif origin:
        h["Origin"] = "http://127.0.0.1:10181"
    if cookie:
        h["Cookie"] = cookie
    body = None
    if form is not None:
        body = urllib.parse.urlencode(form)
        h["Content-Type"] = "application/x-www-form-urlencoded"
    c.request(method, path, body, h)
    r = c.getresponse()
    d = r.read().decode()
    sc = r.getheader("Set-Cookie") or ""
    return r.status, r.getheader("Location") or "", d, sc.split(";")[0]

def imap_ok(u, pw):
    try:
        m = imaplib.IMAP4("127.0.0.1", 10146); m.login(u, pw); m.logout(); return True
    except Exception:
        return False

PW = "correct horse battery"
# --- hub 1: kc is listed in admin.toml but has no password
start("listed")
tokf = os.path.join(T, "listed", "setup", "token")
ok(os.path.exists(tokf) and oct(os.stat(tokf).st_mode)[-3:] == "600", "a one-time key is made, mode 600")
tok = open(tokf).read().strip()
logs = subprocess.run(["podman", "logs", f"{P}-admin"], capture_output=True, text=True)
ok(f"/setup?token={tok}" in logs.stdout + logs.stderr, "the setup link is in the admin service's log")
s, _, d, _ = req("GET", "/login")
ok("setup link" in d, "the sign-in page points to the setup link")
s, _, d, _ = req("GET", "/setup")
ok(s == 403, "/setup without the key is refused")
s, _, d, _ = req("GET", "/setup?token=wrong")
ok(s == 403, "/setup with a wrong key is refused")
s, _, d, _ = req("GET", f"/setup?token={tok}")
ok(s == 200 and "<option>kc</option>" in d, "the setup page offers the listed admin")
s, _, d, _ = req("POST", "/setup", {"token": "wrong", "user": "kc", "password": PW, "password2": PW})
ok(s == 403 and "kc:" not in open(os.path.join(T, "listed", "users")).read(), "a wrong key sets nothing")
c = http.client.HTTPConnection("127.0.0.1", 10181, timeout=30)
c.request("POST", "/setup", urllib.parse.urlencode({"token": tok, "user": "kc", "password": PW, "password2": PW}),
          {"Origin": "http://evil.example", "Content-Type": "application/x-www-form-urlencoded"})
r = c.getresponse(); r.read()
ok(r.status == 403 and "kc:" not in open(os.path.join(T, "listed", "users")).read(), "a cross-site setup form is refused")
for hd, what in (({"Origin": "null"}, "a null origin with no fetch metadata"),
                 ({"Origin": "null", "Sec-Fetch-Site": "cross-site"}, "a cross-site null origin"),
                 ({"Sec-Fetch-Site": "cross-site"}, "a cross-site form with no Origin")):
    c = http.client.HTTPConnection("127.0.0.1", 10181, timeout=30)
    c.request("POST", "/setup", urllib.parse.urlencode({"token": tok, "user": "kc", "password": PW, "password2": PW}),
              dict(hd, **{"Content-Type": "application/x-www-form-urlencoded"}))
    r = c.getresponse(); r.read()
    ok(r.status == 403 and "kc:" not in open(os.path.join(T, "listed", "users")).read(), what + " is refused")
s, _, d, _ = req("POST", "/setup", {"token": tok, "user": "eve", "password": PW, "password2": PW}, origin="browser")
ok(s == 400 and "not listed" in d, "a browser's same-site form (Origin null) gets through the origin check")
s, _, d, _ = req("POST", "/setup", {"token": tok, "user": "eve", "password": PW, "password2": PW})
ok(s == 400 and "not listed" in d, "a name not listed in admin.toml is refused")
s, _, d, _ = req("POST", "/setup", {"token": tok, "user": "kc", "password": "short", "password2": "short"})
ok(s == 400 and "at least" in d, "a short password is refused")
s, loc, d, ck = req("POST", "/setup", {"token": tok, "user": "kc", "password": PW, "password2": PW}, origin="browser")
ok(s == 303 and loc.split("?")[0] in ("/users", "/start") and ck.startswith("mhadmin="),
   "set up: signed in at once (a new hub: its first page)")
s, _, d, _ = req("GET", loc, cookie=ck)
ok(s == 200 and "Welcome, kc" in d, "the users page welcomes the new admin")
ok(imap_ok("kc", PW), "the admin's mail login works")
ok(not os.path.exists(tokf), "the key is gone")
s, loc, _, _ = req("GET", f"/setup?token={tok}")
ok(s == 303 and loc == "/login", "the link no longer works: sign in instead")
s, loc, _, _ = req("POST", "/login", {"user": "kc", "password": PW})
ok(s == 303 and loc in ("/users", "/start"), "signs in with the new password")
s, _, d, _ = req("POST", "/setup", {"token": tok, "user": "kc", "password": "x" * 12, "password2": "x" * 12})
ok(imap_ok("kc", PW), "a used key cannot reset the password")

# --- hub 2: no admins listed: the name is chosen on the page
start("open")
tok = open(os.path.join(T, "open", "setup", "token")).read().strip()
s, _, d, _ = req("GET", f"/setup?token={tok}")
ok(s == 200 and 'name=user required' in d, "no admins listed: the page asks for a name")
s, _, d, _ = req("POST", "/setup", {"token": tok, "user": "Bad Name", "password": PW, "password2": PW})
ok(s == 400, "a bad name is refused")
s, loc, d, ck = req("POST", "/setup", {"token": tok, "user": "boss", "password": PW, "password2": PW})
at = open(os.path.join(T, "open", "admin.toml")).read()
ok(s == 303 and 'admins = ["boss"]' in at and 'store_host' in at, "the name is added to admin.toml, the rest kept")
ok(imap_ok("boss", PW), "the new admin's mail login works")
logs = subprocess.run(["podman", "logs", f"{P}-admin"], capture_output=True, text=True)
ok(PW not in logs.stdout + logs.stderr, "no password in the log")
# a restart with an admin in place makes no key
start("open")
ok(not os.path.exists(os.path.join(T, "open", "setup", "token")), "with an admin, a restart makes no key")

# --- hub 3: fresh, default admin: admin / admin, forced change once accounts fetch
start("fresh")
F = os.path.join(T, "fresh")
at = open(os.path.join(F, "admin.toml")).read()
ok('admins = ["admin"]' in at and imap_ok("admin", "admin"), "a fresh hub gets admin / admin")
ok(os.path.exists(os.path.join(F, "setup", "default-admin")) and not os.path.exists(os.path.join(F, "setup", "token")),
   "the default admin is marked; no setup key")
s, _, d, _ = req("GET", "/login")
ok("sign in as admin, password admin" in d, "the sign-in page says how to sign in")
ok("<script src='/show-password.js' defer>" in d and "type=password" in d, "the sign-in page loads the show-password script")
c = http.client.HTTPConnection("127.0.0.1", 10181, timeout=30); c.request("GET", "/show-password.js")
r = c.getresponse(); js = r.read().decode()
ok(r.status == 200 and r.getheader("Content-Type", "").startswith("text/javascript") and "pwtoggle" in js,
   "show-password script served, signed out too")
csp = r.getheader("Content-Security-Policy", "")
ok("script-src 'self'" in csp and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0],
   "scripts only from the hub itself, none inline")
s, loc, _, ck = req("POST", "/login", {"user": "admin", "password": "admin"})
ok(s == 303 and ck.startswith("mhadmin="), "signs in with the default password")
s, loc, d, _ = req("GET", "/users", cookie=ck)
ok(s == 200 and "default password" in d, "no accounts fetching: pages open, with a warning")
csrf = re.search(r'name=csrf value="([^"]+)"', d).group(1)
s, loc, _, _ = req("POST", "/accounts/save", {"csrf": csrf, "name": "gm", "host": "imap.example.com", "tls": "ssl",
                                              "username": "u", "password": "p", "deliver": "admin", "enabled": "yes"}, cookie=ck)
ok(s == 303 and loc.startswith("/password") and not os.path.exists(os.path.join(F, "accounts.d", "gm.toml")),
   "turning fetching on is refused while the password is the default")
os.makedirs(os.path.join(F, "accounts.d"), exist_ok=True)
with open(os.path.join(F, "accounts.d", "gm.toml"), "w") as fh:
    fh.write('[[account]]\nname = "gm"\nhost = "imap.example.com"\nusername = "u"\ndeliver = "admin"\n')
os.chmod(os.path.join(F, "accounts.d", "gm.toml"), 0o644)
for path in ("/users", "/accounts", "/keys", "/"):
    s, loc, _, _ = req("GET", path, cookie=ck)
    ok(s == 303 and loc == "/password", f"an account fetching: {path} goes to the password page")
s, loc, _, _ = req("POST", "/users/add", {"csrf": csrf, "user": "x", "password": PW, "password2": PW}, cookie=ck)
ok(s == 303 and loc == "/password" and "x:" not in open(os.path.join(F, "users")).read(), "other forms are refused until it is changed")
s, _, d, _ = req("GET", "/password", cookie=ck)
ok(s == 200 and "gm" in d, "the password page names the fetching account")
s, _, d, _ = req("POST", "/password", {"csrf": csrf, "password": "admin", "password2": "admin"}, cookie=ck)
ok(s == 400 and imap_ok("admin", "admin"), "the default is not accepted as the new password")
s, loc, _, _ = req("POST", "/password", {"csrf": csrf, "password": PW, "password2": PW}, cookie=ck)
ok(s == 303 and loc.startswith("/users") and imap_ok("admin", PW) and not imap_ok("admin", "admin"), "password changed")
ok(not os.path.exists(os.path.join(F, "setup", "default-admin")), "the default-admin mark is gone")
s, _, d, _ = req("GET", "/users", cookie=ck)
ok(s == 200 and "default password" not in d, "the same session goes on, no warning")
s, _, d, _ = req("GET", "/login")
ok("password admin" not in d, "the sign-in page no longer offers admin / admin")
start("fresh")
ok(imap_ok("admin", PW), "a restart does not reset the admin's password")
print("ALL PASS" if not fail else "SOME FAILED")
sys.exit(fail)
PY
rc=$?
[ $rc = 0 ] || { echo "== admin log"; podman logs $P-admin 2>&1 | tail -15; }
exit $rc
