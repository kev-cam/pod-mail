#!/bin/bash
# Google sign-in (OAuth) for an outside account, end to end against fakes:
# a token endpoint standing in for Google's and an IMAP server that takes
# only XOAUTH2. The admin UI sets up the client, sends the browser to the
# (fake) consent page with PKCE, takes the code back, keeps the refresh
# token for the fetcher; the fetcher signs in to IMAP with an access token.
# Everything is removed afterwards (KEEP=1 leaves it running).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-google
P=mhg
KEEP=${KEEP:-0}

cleanup() {
  podman rm -f -v -t 2 $P-store $P-admin $P-fake $P-fetch >/dev/null 2>&1
  podman volume rm -f $P-secrets $P-mail $P-state >/dev/null 2>&1
  podman network rm -f $NET >/dev/null 2>&1
  [ -n "${T:-}" ] && rm -rf "$T"
}

echo "== build"
podman build -q -t localhost/mailhub-store:dev "$HERE/store" >/dev/null || exit 1
podman build -q -t localhost/mailhub-fetch:dev "$HERE/fetcher" >/dev/null || exit 1
cleanup
T=$(mktemp -d); chmod 755 "$T"
[ "$KEEP" = 1 ] || trap cleanup EXIT
podman network create $NET >/dev/null
for v in secrets mail state; do podman volume create $P-$v >/dev/null; done

mkdir -p "$T/hub" "$T/out"; : > "$T/hub/users"; chmod 644 "$T/hub/users"
printf 'admins = []\nstore_host = "%s-store"\n' $P > "$T/hub/admin.toml"
# the fake endpoints (the admin UI keeps these when the client is saved)
printf 'client_id = "placeholder.apps"\nauth_uri = "http://%s-fake:8099/auth"\ntoken_uri = "http://%s-fake:8099/token"\n' $P $P > "$T/hub/google.toml"
chmod 644 "$T/hub"/*.toml
echo me.test@gmail.com > "$T/out/email"; echo rt-1 > "$T/out/valid"; chmod -R a+rwX "$T/out"

cat > "$T/fake.py" <<'PY'
# fake Google token endpoint (:8099) and an XOAUTH2-only IMAP server (:1143)
import base64, http.server, json, socketserver, threading, urllib.parse
OUT = "/out"
CID, SEC = "cid-123.apps.googleusercontent.com", "sec-xyz"
def log(name, line):
    with open(f"{OUT}/{name}.log", "a") as f:
        f.write(line + "\n")
def jwt(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return enc({"alg": "none"}) + "." + enc(claims) + ".sig"
class Token(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        f = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
        log("token", json.dumps(f))
        if f.get("client_id") != CID or f.get("client_secret") != SEC:
            return self.reply(401, {"error": "invalid_client"})
        if f.get("grant_type") == "authorization_code":
            if f.get("code") != "code-1":
                return self.reply(400, {"error": "invalid_grant"})
            email = open(f"{OUT}/email").read().strip()
            return self.reply(200, {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600,
                                    "id_token": jwt({"email": email, "email_verified": True})})
        if f.get("grant_type") == "refresh_token":
            if f.get("refresh_token") not in open(f"{OUT}/valid").read().split():
                return self.reply(400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
            return self.reply(200, {"access_token": "at-2", "expires_in": 3600})
        self.reply(400, {"error": "unsupported_grant_type"})
class Imap(socketserver.StreamRequestHandler):
    def w(self, s): self.wfile.write(s.encode() + b"\r\n"); self.wfile.flush()
    def handle(self):
        self.w("* OK fake IMAP ready")
        while True:
            line = self.rfile.readline().decode().rstrip("\r\n")
            if not line:
                return
            tag, _, rest = line.partition(" ")
            cmd = rest.split(" ")[0].upper()
            if cmd == "UID":
                cmd = "UID " + rest.split(" ")[1].upper()
            if cmd == "CAPABILITY":
                self.w("* CAPABILITY IMAP4rev1 AUTH=XOAUTH2"); self.w(f"{tag} OK done")
            elif cmd == "AUTHENTICATE":
                self.w("+ ")
                s = base64.b64decode(self.rfile.readline().strip()).decode()
                parts = dict(p.split("=", 1) for p in s.split("\x01") if "=" in p)
                good = parts.get("auth") in ("Bearer at-1", "Bearer at-2")
                log("imap", f"AUTH {parts.get('user')} {parts.get('auth')} {'ok' if good else 'refused'}")
                self.w(f"{tag} OK signed in" if good else f"{tag} NO [AUTHENTICATIONFAILED] bad token")
            elif cmd == "LOGIN":
                log("imap", "LOGIN refused"); self.w(f"{tag} NO use XOAUTH2")
            elif cmd in ("SELECT", "EXAMINE"):
                self.w("* 0 EXISTS"); self.w("* OK [UIDVALIDITY 7] ok"); self.w("* OK [UIDNEXT 1] ok")
                self.w(f"{tag} OK [READ-ONLY] selected"); log("imap", "SELECT")
            elif cmd == "UID SEARCH":
                self.w("* SEARCH"); self.w(f"{tag} OK done")
            elif cmd == "LIST":
                self.w('* LIST () "/" INBOX'); self.w('* LIST () "/" "[Gmail]/All Mail"'); self.w(f"{tag} OK done")
            elif cmd == "NOOP":
                self.w(f"{tag} OK done")
            elif cmd == "LOGOUT":
                self.w("* BYE"); self.w(f"{tag} OK bye"); return
            else:
                self.w(f"{tag} BAD unknown")
class TS(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = daemon_threads = True
threading.Thread(target=TS(("0.0.0.0", 1143), Imap).serve_forever, daemon=True).start()
http.server.ThreadingHTTPServer(("0.0.0.0", 8099), Token).serve_forever()
PY
chmod 644 "$T/fake.py"

podman run -d --name $P-fake --network $NET -v "$T/fake.py:/fake.py:ro,z" -v "$T/out:/out:z" \
  --entrypoint python3 localhost/mailhub-store:dev /fake.py >/dev/null
podman run -d --name $P-store --network $NET -v "$T/hub:/etc/mailhub:z" -v $P-mail:/srv/mail \
  localhost/mailhub-store:dev >/dev/null
podman run -d --name $P-admin --network $NET -v "$T/hub:/etc/mailhub:z" \
  -v $P-secrets:/var/lib/mailhub/secrets -p 127.0.0.1:10190:8080 localhost/mailhub-store:dev admin >/dev/null
sleep 4
export P T

python3 - <<'PY'
import base64, hashlib, http.client, os, re, subprocess, sys, time, urllib.parse
P, T = os.environ["P"], os.environ["T"]
fail = 0
def ok(c, what):
    global fail
    print(("PASS  " if c else "FAIL  ") + what)
    fail |= not c
ck = None
def req(method, path, form=None, host="127.0.0.1:10190"):
    global ck
    c = http.client.HTTPConnection("127.0.0.1", 10190, timeout=60)
    h = {"Host": host, "Origin": f"http://{host}"}
    if ck:
        h["Cookie"] = ck
    body = None
    if form is not None:
        body = urllib.parse.urlencode(form); h["Content-Type"] = "application/x-www-form-urlencoded"
    c.request(method, path, body, h)
    r = c.getresponse(); d = r.read().decode()
    sc = r.getheader("Set-Cookie") or ""
    if sc.startswith("mhadmin="):
        ck = sc.split(";")[0]
    global CSP
    CSP = r.getheader("Content-Security-Policy") or ""
    return r.status, r.getheader("Location") or "", d, sc
def follow(s, loc, d):
    return req("GET", loc) if s == 303 and loc.startswith("/") else (s, loc, d, "")
def csrf():
    d = req("GET", "/users")[2]
    return re.search(r'name=csrf value="([^"]+)"', d).group(1)
def acct_form(**kw):
    f = {"name": "gm", "host": f"{P}-fake", "port": "1143", "tls": "none", "auth": "google",
         "username": "me.test@gmail.com", "deliver": "admin", "folders": "INBOX", "after": "keep",
         "initial": "new", "poll_seconds": "30", "enabled": "yes", "tls_verify": "yes", "action": "save"}
    f.update(kw); f["csrf"] = csrf()
    return f
PW = "correct horse battery"
s, _, _, sc = req("POST", "/login", {"user": "admin", "password": "admin"})
ok(s == 303 and "SameSite=Lax" in sc, "signed in; the session cookie is SameSite=Lax (the return from Google is a top-level visit)")
req("POST", "/password", {"csrf": csrf(), "password": PW, "password2": PW})

# --- client set up in the UI
s, _, d, _ = req("GET", "/accounts/google")
ok(s == 200 and "Desktop app" in d and "Test users" in d, "the Google sign-in page explains the client to make")
s, loc, d, _ = follow(*req("POST", "/accounts/google/save", {"csrf": csrf(), "client_id": "cid-123.apps.googleusercontent.com",
                                                              "client_secret": "sec-xyz"})[:3])
g = open(os.path.join(T, "hub", "google.toml")).read()
ok('client_id = "cid-123.apps.googleusercontent.com"' in g and "token_uri" in g and "sec-xyz" not in g,
   "client ID saved to google.toml (endpoints kept, no secret there)")
st = subprocess.run(["podman", "exec", f"{P}-admin", "stat", "-c", "%a %u", "/var/lib/mailhub/secrets/.google-client-secret"],
                    capture_output=True, text=True).stdout.split()
ok(st == ["400", "5001"], f"client secret kept for the fetcher only ({' '.join(st)})")

# --- the account: as in Thunderbird, Save on an OAuth2 account opens Google's sign-in
s, _, d, _ = req("GET", "/accounts/edit")
ok("Normal password" in d and "OAuth2 (Google)" in d and "Save and sign in" not in d and "class=steps" not in d,
   "the form offers Thunderbird's choices, with one Save button")
s, loc, d, _ = req("POST", "/accounts/save", acct_form())
a = open(os.path.join(T, "hub", "accounts.d", "gm.toml")).read()
ok(s == 303 and loc.startswith(f"http://{P}-fake:8099/auth?") and 'auth = "google"' in a and "enabled = false" in a,
   "Save goes to Google's sign-in, the settings kept with fetching off until signed in")
s, _, d, _ = req("GET", "/accounts/edit?name=gm")
ok(f"form-action 'self' http://{P}-fake:8099;" in CSP, "the account page lets its form go on to Google's sign-in page")
s, _, d, _ = req("GET", "/users")
ok("form-action 'self';" in CSP, "other pages keep form-action 'self' only")
s, _, d, _ = req("GET", "/accounts/edit?name=gm")
ok("Save opens Google's sign-in page" in d and "data-auth=google>Test sign-in" not in d,
   "before sign-in: one line says Save signs in, and there is no Google Test button")
s, _, d, _ = req("POST", "/accounts/save", acct_form(action="test"))
ok("Not signed in to Google yet: click Save" in d, "Test before sign-in says what to do")
s, _, d, _ = req("POST", "/accounts/save", acct_form(password="x"))
ok("leave the password empty" in d, "a password with Google sign-in is refused")
s, _, d, _ = req("POST", "/accounts/save", acct_form(action="google"), host="hub.example:10190")
ok(s == 200 and "own address" in d, "not on a loopback address: told where to sign in from")

def start():
    s, loc, _, _ = req("POST", "/accounts/save", acct_form(action="google"))
    return s, loc, dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(loc).query))
s, loc, q = start()
ok(s == 303 and loc.startswith(f"http://{P}-fake:8099/auth?"), "Sign in again goes to the consent page")
ok(q.get("redirect_uri") == "http://127.0.0.1:10190/oauth/google/callback" and q.get("code_challenge_method") == "S256"
   and "https://mail.google.com/" in q.get("scope", "") and q.get("access_type") == "offline"
   and q.get("login_hint") == "me.test@gmail.com" and len(q.get("state", "")) > 20,
   "with a loopback redirect, PKCE, Gmail scope, offline access, the login as hint")
s, loc, d, _ = follow(*req("GET", "/oauth/google/callback?state=forged&code=code-1")[:3])
ok("not started here" in d and not os.path.exists("/nonexistent"), "a forged state is refused")
# Google returns as another address
s, loc, q = start()
open(os.path.join(T, "out", "email"), "w").write("other@gmail.com\n")
s, loc, d, _ = follow(*req("GET", "/oauth/google/callback?" + urllib.parse.urlencode({"state": q["state"], "code": "code-1"}))[:3])
ok("as other@gmail.com" in d and "nothing saved" in d and "Account gm" in d,
   "signed in to Google as another address: nothing saved, back on the account page")
open(os.path.join(T, "out", "email"), "w").write("me.test@gmail.com\n")
s, loc, q = start()
s, loc, d, _ = follow(*req("GET", "/oauth/google/callback?" + urllib.parse.urlencode({"state": "x" + q["state"], "code": "code-1"}))[:3])
s, loc, q = start()
s, loc, d, _ = follow(*req("GET", "/oauth/google/callback?" + urllib.parse.urlencode({"state": q["state"], "error": "access_denied"}))[:3])
ok("not done: access_denied" in d, "consent refused at Google: reported")
s, loc, q = start()
s, loc, d, _ = follow(*req("GET", "/oauth/google/callback?" + urllib.parse.urlencode({"state": q["state"], "code": "code-1"}))[:3])
ok("Signed in with Google and tested" in d and "Folders: INBOX, [Gmail]/All Mail" in d and "Account gm" in d,
   "back from Google: signed in, tested at once, on the account page")
toklog = open(os.path.join(T, "out", "token.log")).read().splitlines()
import json
last = json.loads([l for l in toklog if '"authorization_code"' in l][-1])
chal = base64.urlsafe_b64encode(hashlib.sha256(last["code_verifier"].encode()).digest()).rstrip(b"=").decode()
ok(chal == q["code_challenge"] and last["redirect_uri"] == q["redirect_uri"], "the code is exchanged with the PKCE verifier")
a = open(os.path.join(T, "hub", "accounts.d", "gm.toml")).read()
rt = subprocess.run(["podman", "exec", f"{P}-admin", "cat", "/var/lib/mailhub/secrets/gm"], capture_output=True, text=True).stdout
ok("enabled = true" in a and rt.strip() == "rt-1", "refresh token kept for the fetcher; fetching on")
s, _, d, _ = req("GET", "/accounts/edit?name=gm")
ok("Signed in with Google." in d and "Sign in again" in d and "<option value='google' selected>" in d
   and "<div data-auth=password hidden>" in d and "data-auth=google>Test sign-in" in d,
   "the account page shows it is signed in, with Sign in again and Test, password field hidden")
s, loc, d, _ = req("POST", "/accounts/save", acct_form())
ok(s == 303 and loc == "/accounts?k=ok&m=Saved+gm.", "once signed in, Save just saves")
s, _, d, _ = req("POST", "/accounts/save", acct_form(action="test"))
ok(f"me.test@gmail.com reached {P}-fake. Folders: INBOX, [Gmail]/All Mail" in d, "Test sign-in uses XOAUTH2")

# --- the fetcher signs in with an access token
subprocess.run(["bash", "-c", f"""podman run -d --name {P}-fetch --network mailhub-google -v {T}/hub:/etc/mailhub:ro,z \
  -v {P}-state:/state:U -v {P}-secrets:/var/lib/mailhub/secrets:ro localhost/mailhub-fetch:dev >/dev/null"""], check=True)
end = time.time() + 40
while time.time() < end:
    il = open(os.path.join(T, "out", "imap.log")).read() if os.path.exists(os.path.join(T, "out", "imap.log")) else ""
    if il.count("SELECT") >= 2:
        break
    time.sleep(1)
ok(re.search(r"AUTH me.test@gmail.com Bearer at-\d+ ok", il) is not None and "SELECT" in il and "LOGIN" not in il,
   "the fetcher signs in with XOAUTH2 (a refreshed access token) and opens INBOX")
fl = subprocess.run(["podman", "logs", f"{P}-fetch"], capture_output=True, text=True)
ok("rt-1" not in fl.stdout + fl.stderr and not re.search(r"\bat-\d", fl.stdout + fl.stderr), "no tokens in the fetcher's log")

# --- the sign-in withdrawn at Google
open(os.path.join(T, "out", "valid"), "w").write("\n")
s, _, d, _ = req("POST", "/accounts/save", acct_form(action="test"))
ok("invalid_grant" in d, "a withdrawn sign-in shows in Test sign-in")
al = subprocess.run(["podman", "logs", f"{P}-admin"], capture_output=True, text=True)
ok(not any(t in al.stdout + al.stderr for t in ("rt-1", "sec-xyz", "code-1")) and not re.search(r"\bat-\d", al.stdout + al.stderr),
   "no tokens or secret in the admin log")

# --- imported from Thunderbird with OAuth: Google sign-in chosen
s, _, d, _ = req("GET", "/accounts/edit?" + urllib.parse.urlencode({"import": 1, "name": "g2", "host": "imap.gmail.com",
                                                                     "tls": "ssl", "username": "x@gmail.com", "oauth": 1}))
ok("<option value='google' selected>" in d and "then Save to sign in with Google" in d,
   "an imported OAuth account gets OAuth2")
s, _, d, _ = req("GET", "/accounts/edit?" + urllib.parse.urlencode({"import": 1, "name": "g3", "host": "imap.gmail.com",
                                                                     "tls": "ssl", "username": "y@gmail.com"}))
ok("<option value='password' selected>" in d and "apppasswords" in d,
   "imported with a normal password: kept, with the Gmail app-password link")

# --- the client forgotten in the UI: OAuth2 is no longer offered
s, loc, d, _ = follow(*req("POST", "/accounts/google/remove", {"csrf": csrf()})[:3])
ok("tick sure" in d and os.path.exists(os.path.join(T, "hub", "google.toml")), "removing needs sure")
s, loc, d, _ = follow(*req("POST", "/accounts/google/remove", {"csrf": csrf(), "confirm": "yes"})[:3])
left = subprocess.run(["podman", "exec", f"{P}-admin", "ls", "/var/lib/mailhub/secrets"], capture_output=True, text=True).stdout
ok("client forgotten" in d and not os.path.exists(os.path.join(T, "hub", "google.toml"))
   and ".google-client-secret" not in left, "Forget this client removes google.toml and its secret")
ok('href="/accounts/google"' not in d, "the Accounts page no longer links the Google page")
s, _, d, _ = req("GET", "/accounts/edit")
ok("<label hidden><span>Authentication</span>" in d, "a new account has no Authentication choice")
s, _, d, _ = req("GET", "/accounts/edit?name=gm")
ok("<label><span>Authentication</span>" in d and "No Google client is set up" in d,
   "an account still on OAuth2 shows the choice and says to switch")
s, loc, d, _ = follow(*req("POST", "/accounts/save", acct_form(name="g4", new="1"))[:3])
ok("no Google client" in d and "Account g4" in d, "saving OAuth2 without a client stays on the account page")
s, _, d, _ = req("GET", "/accounts/edit?" + urllib.parse.urlencode({"import": 1, "name": "g5", "host": "imap.gmail.com",
                                                                     "tls": "ssl", "username": "z@gmail.com", "oauth": 1}))
ok("<option value='password' selected>" in d and "relay it" in d, "an imported OAuth account: app password or relay")
print("ALL PASS" if not fail else "SOME FAILED")
sys.exit(fail)
PY
rc=$?
[ $rc = 0 ] || { echo "== admin log"; podman logs $P-admin 2>&1 | tail -15; echo "== fetch log"; podman logs $P-fetch 2>&1 | tail -15; }
exit $rc
