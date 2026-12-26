#!/bin/bash
# Admin sign-in without a password: the trusted desktop (trust_desktop) and
# one-time links made over ssh by the desktop's "signin" login (ssh_signin),
# and both turned off and on again on the Desktop keys page. A store, the
# admin service and the real desktop image on a private network. Everything
# is removed afterwards (KEEP=1 leaves it running). Also the Mail setup page
# and the store's IMAP over TLS.
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-signin
P=mhs
KEEP=${KEEP:-0}

cleanup() {
  podman rm -f -v -t 2 $P-desktop $P-admin $P-store >/dev/null 2>&1
  podman volume rm -f $P-home $P-hostkeys $P-mail >/dev/null 2>&1
  podman network rm -f $NET >/dev/null 2>&1
  [ -n "${T:-}" ] && rm -rf "$T"
}

echo "== build"
podman build -q -t localhost/mailhub-store:dev "$HERE/store" >/dev/null || exit 1
podman build -q -t localhost/mailhub-desktop:dev "$HERE/desktop" >/dev/null || exit 1
cleanup
T=$(mktemp -d); chmod 755 "$T"
[ "$KEEP" = 1 ] || trap cleanup EXIT

export ADMIN_PW=$(head -c 18 /dev/urandom | base64 | tr -d '/+=')
mkdir -p "$T/hub" "$T/keys" "$T/relay"
mkdir -p -m 700 "$T/hub/setup"
printf 'kc:{PLAIN}%s:5000:5000::/srv/mail/kc::\n' "$ADMIN_PW" > "$T/hub/users"
cat > "$T/hub/admin.toml" <<EOF
admins = ["kc"]
store_host = "$P-store"
EOF
chmod 644 "$T/hub/users" "$T/hub/admin.toml"
for k in key other; do ssh-keygen -q -t ed25519 -N '' -C "test-$k@laptop" -f "$T/$k"; done
{ echo "# test keys"; cat "$T/key.pub"; } > "$T/keys/authorized_keys"; chmod 644 "$T/keys/authorized_keys"

echo "== start"
podman network create $NET >/dev/null
podman volume create $P-mail >/dev/null
podman run -d --name $P-store --network $NET --network-alias store -v "$T/hub:/etc/mailhub:z" \
  -e MAILHUB_TLS_SAN=DNS:hubhost,DNS:hubhost.example,IP:192.0.2.7 -p 127.0.0.1:10996:993 \
  -v $P-mail:/srv/mail localhost/mailhub-store:dev >/dev/null
podman run -d --name $P-admin --network $NET --network-alias admin -v "$T/hub:/etc/mailhub:z" \
  -v "$T/keys:/etc/mailhub/desktop-keys:z" -e MAILHUB_DESKTOP=127.0.0.1:12224 \
  -e MAILHUB_IMAP=127.0.0.1:10146 -e MAILHUB_HOST=hubhost -e MAILHUB_FQDN=hubhost.example \
  -e MAILHUB_IMAPS=192.0.2.7:10996 \
  -p 127.0.0.1:10181:8080 localhost/mailhub-store:dev admin >/dev/null
sleep 2
podman run -d --name $P-desktop --network $NET --network-alias desktop -v "$T/keys:/etc/mailhub-ssh:ro,z" \
  -v "$T/hub/setup:/etc/mailhub-setup:ro,z" -v "$T/relay:/etc/mailhub-relay:ro,z" \
  -v $P-home:/home/tb -v $P-hostkeys:/etc/ssh/keys -p 127.0.0.1:12224:22 localhost/mailhub-desktop:dev >/dev/null
sleep 6
export P T

python3 - <<'PY'
import base64, hashlib, hmac, http.client, imaplib, os, re, secrets, ssl, subprocess, sys, time, urllib.parse
P, T = os.environ["P"], os.environ["T"]
fail = 0
def ok(c, what):
    global fail
    print(("PASS  " if c else "FAIL  ") + what)
    if not c:
        fail = 1

def get(path, port=10181, cookie=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", path, headers={"Cookie": cookie} if cookie else {})
    r = c.getresponse()
    return r.status, dict(r.getheaders()), r.read().decode()

class Web:
    def __init__(self):
        self.cookie = ""
    def req(self, method, path, form=None):
        c = http.client.HTTPConnection("127.0.0.1", 10181, timeout=20)
        body = urllib.parse.urlencode(form) if form is not None else None
        h = {"Cookie": self.cookie, "Content-Type": "application/x-www-form-urlencoded"}
        c.request(method, path, body, h)
        r = c.getresponse()
        sc = r.getheader("Set-Cookie")
        if sc:
            self.cookie = sc.split(";")[0]
        loc, d = r.getheader("Location"), r.read().decode()
        if r.status == 303 and loc:
            return self.req("GET", loc)
        return r.status, d
    def csrf(self):
        return re.search(r'name=csrf value="([^"]+)"', self.req("GET", "/keys")[1]).group(1)

DESK = r'''
import http.client, sys
c = http.client.HTTPConnection("127.0.0.1", 8080, timeout=10)
c.request("GET", sys.argv[1], headers={"Cookie": sys.argv[2]} if len(sys.argv) > 2 else {})
r = c.getresponse()
print(r.status); print(r.getheader("Location") or ""); print((r.getheader("Set-Cookie") or "").split(";")[0])
print(r.read().decode())
'''
def desk(path, cookie=None):
    out = subprocess.run(["podman", "exec", f"{P}-desktop", "python3", "-c", DESK, path] + ([cookie] if cookie else []),
                         capture_output=True, text=True, timeout=30).stdout.split("\n", 3)
    out += [""] * (4 - len(out))
    return int(out[0] or 0), out[1], out[2], out[3]

SSH = ["ssh", "-p", "12224", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
       "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=10", "-o", "IdentitiesOnly=yes"]
def signin(key="key", fwd="18081:admin:8080", user="signin", cmd=()):
    """Start the ssh login; -> (process, its printed text up to the link, the link or None)."""
    p = subprocess.Popen(SSH + ["-i", f"{T}/{key}", "-L", fwd, f"{user}@127.0.0.1", *cmd],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    text, link, end = "", None, time.time() + 20
    while time.time() < end:
        line = p.stdout.readline()
        if not line:
            break
        text += line
        m = re.search(r"(http://127\.0\.0\.1:8080/ssh-signin\?t=\S+)", line)
        if m:
            link = m.group(1)
        if "Ctrl-C" in line:
            break
    return p, text, link
def stop(p):
    try:
        p.stdin.close()
    except Exception:
        pass
    p.terminate(); p.wait(10)
def via_tunnel(link, port=18081):
    path = link.split("8080", 1)[1]
    for _ in range(10):
        try:
            return get(path, port)
        except OSError:
            time.sleep(0.5)
    return 0, {}, ""

# --- from outside the desktop: a password as before
s, h, d = get("/users")
ok(s == 303 and h.get("Location") == "/login", "outside the desktop: not signed in")
s, h, d = get("/login")
ok("ssh -p 12224 -L 8080:admin:8080 signin@127.0.0.1" in d, "the sign-in page says how to get a link over ssh")

# --- the trusted desktop
s, loc, cookie, d = desk("/")
ok(s == 303 and loc in ("/users", "/start") and cookie.startswith("mhadmin="),
   "in the desktop: signed in at once (trust_desktop)")
s, loc, _, d = desk("/users", cookie)
ok(s == 200 and "kc" in d and "Sign out" in d, "the desktop's session is the admin kc's")
s, loc, cookie2, d = desk("/accounts")
ok(s == 303 and loc == "/accounts" and cookie2, "a deep page in the desktop signs in and comes back to it")
s, loc, c3, d = desk("/login?out=1")
ok(s == 200 and not c3 and "sign in again" in d, "signed out in the desktop: stays out, with a way back in")

# --- the signin ssh login
p, text, link = signin()
ok(link is not None and "SHA256:" in text, "ssh signin@ prints a one-time link")
if link:
    s, h, d = via_tunnel(link)
    ok(s == 303 and h.get("Location", "").startswith("/users") and "mhadmin=" in h.get("Set-Cookie", ""),
       "the link, through the -L tunnel, signs in")
    s, h, d = via_tunnel(link)
    ok(s == 403 and "used already" in d, "a link works once")
    bad = link[:-3] + ("AAA" if not link.endswith("AAA") else "BBB")
    s, h, d = via_tunnel(bad)
    ok(s == 403 and "not a sign-in link" in d, "a changed link is refused")
stop(p)
p, text, link = signin(cmd=("id",))
ok("Admin sign-in" in text and "uid=" not in text, "signin runs only the link maker, whatever the command")
stop(p)
def banner(port):
    try:
        c = __import__("socket").create_connection(("127.0.0.1", port), timeout=3)
        c.settimeout(3)
        got = c.recv(100); c.close()
        return got
    except OSError:
        return b""
p, text, _ = signin(fwd="18083:store:143")
time.sleep(1)
ok(banner(18083).startswith(b"* OK"), "signin forwards to the hub's IMAP (for a mail client)")
stop(p)
p, text, _ = signin(fwd="18084:desktop:22")
time.sleep(1)
ok(b"SSH" not in banner(18084), "signin forwards nowhere else")
stop(p)
p = subprocess.Popen(SSH + ["-i", f"{T}/key", "-N", "-L", "18082:admin:8080", "tb@127.0.0.1"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(3)
try:
    s, _, _ = get("/login", 18082)
except OSError:
    s = 0
ok(s != 200, "the desktop's tb login forwards nothing")
p.terminate(); p.wait(10)
p, text, link = signin(key="other")
ok(link is None, "a key that is not a desktop key gets no link")
stop(p)
r = subprocess.run(["podman", "exec", "-u", "tb", f"{P}-desktop", "cat", "/run/mailhub-signin/key"], capture_output=True)
ok(r.returncode != 0, "Thunderbird's user tb cannot read the link key")

# links made with the hub's key but out of date, or by a key no longer listed
key = open(f"{T}/hub/setup/ssh-link.key").read().strip()
def token(fp, exp):
    fpb = fp.replace("+", "-").replace("/", "_")
    payload = f"{secrets.token_urlsafe(16)}.{exp}.{fpb}"
    mac = hmac.new(key.encode(), b"mailhub-signin\0" + payload.encode(), hashlib.sha256).digest()
    return payload + "." + base64.urlsafe_b64encode(mac).decode().rstrip("=")
def fp_of(pub):
    return base64.b64encode(hashlib.sha256(base64.b64decode(open(pub).read().split()[1])).digest()).decode().rstrip("=")
s, _, d = get("/ssh-signin?t=" + token(fp_of(f"{T}/key.pub"), int(time.time()) - 5))
ok(s == 403 and "expired" in d, "an expired link is refused")
s, _, d = get("/ssh-signin?t=" + token(fp_of(f"{T}/other.pub"), int(time.time()) + 60))
ok(s == 403 and "no longer a desktop key" in d, "a link from a key not listed is refused")
s, h, d = get("/ssh-signin?t=" + token(fp_of(f"{T}/key.pub"), int(time.time()) + 60))
ok(s == 303, "a good link works from the hub's host too")

# --- the Desktop keys page: known users and the switches
w = Web()
s, d = w.req("POST", "/login", {"user": "kc", "password": os.environ["ADMIN_PW"]})
s, d = w.req("GET", "/users")
ok('<a href="/users/setup?user=kc">Mail setup</a>' in d, "Users has a Mail setup link per user")
s, d = w.req("GET", "/users/setup?user=kc")
ok(s == 200 and "<code>store</code>" in d and "<code>143</code>" in d and "<code>kc</code>" in d
   and "On hubhost itself" in d and "<code>10146</code>" in d
   and "ssh -p 12224 -L 1143:store:143 signin@localhost" in d and "no outgoing (SMTP) server" in d,
   "Mail setup: desktop, host and ssh-tunnel settings")
net = re.search(r"From any machine on the network</h2>(.*?)<h2>", d, re.S)
net = net.group(1) if net else ""
ok("<code>hubhost.example</code>" in net and "<code>192.0.2.7</code>" in net and "<code>10996</code>" in net
   and "SSL/TLS" in net and "127.0.0.1" not in net and "localhost" not in net,
   "Mail setup: the network section gives the host's name and address, not localhost")
ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
try:
    m = imaplib.IMAP4_SSL("127.0.0.1", 10996, ssl_context=ctx, timeout=10)
    der = m.sock.getpeercert(True)
    m.login("kc", os.environ["ADMIN_PW"]); m.select("INBOX"); m.logout()
    tls_ok = True
except Exception as e:
    print("   ", e); tls_ok, der = False, b""
ok(tls_ok, "the store's IMAP over TLS signs in")
fp = hashlib.sha256(der).hexdigest().upper()
fp = ":".join(fp[i:i + 2] for i in range(0, len(fp), 2))
ok(der and fp in net, "Mail setup shows the fingerprint of the certificate the store serves")
pem = open(f"{T}/hub/tls/cert.pem").read()
txt = subprocess.run(["openssl", "x509", "-noout", "-ext", "subjectAltName"], input=pem,
                     capture_output=True, text=True).stdout
ok("DNS:hubhost" in txt and "DNS:hubhost.example" in txt and "IP Address:192.0.2.7" in txt,
   "the certificate names the host and its address")
ok(oct(os.stat(f"{T}/hub/tls/key.pem").st_mode & 0o777) == "0o600", "the certificate's key is private")
nb = subprocess.run(["openssl", "x509", "-noout", "-startdate"], input=pem, capture_output=True, text=True).stdout
nb = time.mktime(time.strptime(nb.strip().split("=", 1)[1], "%b %d %H:%M:%S %Y GMT")) - time.timezone
ok(time.time() - nb > 20 * 3600, "the certificate is valid from a day back (clients' clocks may be behind)")
s, d = w.req("GET", "/users/setup?user=nobody")
ok("no such user" in d, "Mail setup for an unknown user is refused")
s, d = w.req("GET", "/keys")
row = re.search(r"<tr><td>test-key@laptop</td>.*?</tr>", d, re.S)
ok(row and re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d", row.group(0)), "Desktop keys lists the key's user and its last sign-in")
ok("Known ssh users" in d and "ssh -p 12224 -L 8080:admin:8080 signin@127.0.0.1" in d
   and "name=trust_desktop value=yes checked" in d and "name=ssh_signin value=yes checked" in d,
   "Desktop keys shows how to get a link, both switches on")
s, d = w.req("POST", "/keys/signin", {"csrf": w.csrf()})
ok("not trusted" in d and "off." in d, "both turned off")
cfg = open(f"{T}/hub/admin.toml").read()
ok("trust_desktop = false" in cfg and "ssh_signin = false" in cfg and 'admins = ["kc"]' in cfg,
   "admin.toml has them, the rest kept")
ok(not os.path.exists(f"{T}/hub/setup/ssh-link.key"), "the link key is dropped")
s, loc, cookie, d = desk("/")
ok(s == 303 and loc == "/login" and not cookie, "the desktop is no longer signed in at once")
s, loc, _, d = desk("/users", cookie2)
ok(s == 303 and loc == "/login", "the desktop's sessions ended")
time.sleep(5)
p, text, link = signin()
ok(link is None, "no signin login while the links are off")
stop(p)
s, _, d = get("/ssh-signin?t=" + token(fp_of(f"{T}/key.pub"), int(time.time()) + 60))
ok(s == 403 and "turned off" in d, "an old link is refused while off")
s, d = w.req("POST", "/keys/signin", {"csrf": w.csrf(), "trust_desktop": "yes", "ssh_signin": "yes"})
ok("trusted" in d and "on." in d and os.path.exists(f"{T}/hub/setup/ssh-link.key"), "both on again, a new link key")
s, _, d = get("/ssh-signin?t=" + token(fp_of(f"{T}/key.pub"), int(time.time()) + 60))
ok(s == 403, "links signed with the old key are not valid any more")
time.sleep(5)
p, text, link = signin()
ok(link is not None and via_tunnel(link)[0] == 303, "a new link works")
stop(p)
s, loc, cookie, d = desk("/")
ok(s == 303 and cookie, "the desktop is trusted again")
sys.exit(fail)
PY
rc=$?
[ $rc = 0 ] && echo "ALL PASS" || { echo "FAILED"; podman logs --tail 30 $P-admin; }
exit $rc
