#!/bin/bash
# Backups, end to end: a hub installed with deploy/install.sh beside any
# other (MAILHUB_NAME=mhbk, ports of its own, images tagged dev), with mail
# in it; then, through its admin pages, a local destination and an S3 one
# (rclone's S3 server, with a certificate of a CA of its own), Back up now, Snapshots,
# Check, Remove. Checks: the repository is made, the snapshot holds the
# mail, the site and what was installed but not the caches or the setup key,
# the desktop runs again afterwards, the requests are checked (bad ones
# refused), passwords appear in no log, status or site file, the secrets are
# 0400 and root's, the admins are told about a stale backup by mail and on
# every page, the timer is set. MHBK_DESKTOP= (empty) leaves the desktop
# out. Everything is removed afterwards (KEEP=1 leaves it).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
N=mhbk
KEEP=${KEEP:-0}
export MAILHUB_NAME=$N MAILHUB_IMAGE_TAG=dev MAILHUB_IMAP_PUBLISH=127.0.0.1:10163 \
  MAILHUB_ADMIN_PUBLISH=127.0.0.1:10193 MAILHUB_DESKTOP_PUBLISH=${MHBK_DESKTOP-127.0.0.1:2294} \
  MAILHUB_LOCAL_KEYS=none MAILHUB_XPRA_HOSTS=
SHARE=${XDG_DATA_HOME:-$HOME/.local/share}/pod-mail/$N
Q=${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd
SD=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user

cleanup() {
  systemctl --user disable -q --now $N-backup.timer $N-drill.timer $N-ctl.path 2>/dev/null
  systemctl --user stop $N-desktop $N-admin $N-fetch $N-store 2>/dev/null
  rm -f "$Q"/$N.network "$Q"/$N-*.volume "$Q"/$N-*.container "$SD"/$N-*
  systemctl --user daemon-reload
  podman rm -f -v -t 2 $N-s3 $N-desktop $N-admin $N-fetch $N-store >/dev/null 2>&1
  for v in $(podman volume ls -q | grep "^$N-"); do podman volume rm -f "$v" >/dev/null; done
  podman network rm -f $N >/dev/null 2>&1
  rm -rf "$SHARE" "${XDG_CONFIG_HOME:-$HOME/.config}/find-xpra/hosts.d/$N.xpra"
  [ -n "${T:-}" ] && podman unshare rm -rf "$T"
}

cleanup
T=$(mktemp -d); chmod 755 "$T"
[ "$KEEP" = 1 ] || trap cleanup EXIT
mkdir -p "$T/bk"
export MAILHUB_BACKUP_DIRS=$T/bk
PW=$(head -c 18 /dev/urandom | base64 | tr -d '/+=')
echo "== install $N (deploy/install.sh; the desktop image's first build takes a while)"
echo "$PW" | bash "$HERE/deploy/install.sh" "$T/site" --admin kc > "$T/install.log" 2>&1 \
  || { tail -20 "$T/install.log"; exit 1; }

# an S3 server for the S3 destination (rclone serve s3), its certificate
# signed by a CA of its own
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=test-ca -keyout "$T/ca.key" -out "$T/ca.pem" 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj /CN=s3server -keyout "$T/private.key" -out "$T/s3.csr" 2>/dev/null
printf 'subjectAltName=DNS:s3server\n' > "$T/san"
openssl x509 -req -in "$T/s3.csr" -CA "$T/ca.pem" -CAkey "$T/ca.key" -CAcreateserial -days 2 \
  -extfile "$T/san" -out "$T/public.crt" 2>/dev/null
mkdir -p "$T/certs" "$T/s3data"; cp "$T/public.crt" "$T/private.key" "$T/certs/"; chmod 644 "$T/certs"/*
S3=1
podman run -d --name $N-s3 --network $N --network-alias s3server -v "$T/certs:/certs:ro,z" -v "$T/s3data:/data:z" \
  docker.io/rclone/rclone:latest serve s3 --auth-key "pmtestkey,pmtest-secret-$PW" \
  --addr :9000 --cert /certs/public.crt --key /certs/private.key /data >/dev/null 2>&1 || S3=0

export N T PW SHARE S3
python3 - <<'PY'
import http.client, imaplib, json, os, re, subprocess, time, urllib.parse
N, T, PW, SHARE, S3 = (os.environ[k] for k in ("N", "T", "PW", "SHARE", "S3"))
CTL = os.path.join(SHARE, "ctl")
BPW = "backup-pass-" + PW
fail = 0
def ok(c, what):
    global fail
    print(("PASS  " if c else "FAIL  ") + what, flush=True)
    fail |= not c
cookie = csrf = ""
def req(method, path, form=None):
    global cookie
    c = http.client.HTTPConnection("127.0.0.1", 10193, timeout=60)
    h = {"Host": "127.0.0.1:10193", "Origin": "http://127.0.0.1:10193"}
    if cookie:
        h["Cookie"] = cookie
    body = None
    if form is not None:
        form = dict(form, csrf=csrf)
        body = urllib.parse.urlencode(form)
        h["Content-Type"] = "application/x-www-form-urlencoded"
    c.request(method, path, body, h)
    r = c.getresponse()
    d = r.read().decode()
    if r.getheader("Set-Cookie"):
        cookie = r.getheader("Set-Cookie").split(";")[0]
    return r.status, r.getheader("Location") or "", d
def status(name):
    try:
        return json.load(open(os.path.join(CTL, "status.json")))["destinations"].get(name, {})
    except (OSError, ValueError, KeyError):
        return {}
def wait(cond, secs=120):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(1)
    return False
def sh(*a, **kw):
    return subprocess.run(list(a), capture_output=True, text=True, **kw)

for _ in range(30):
    try:
        s, loc, d = req("POST", "/login", {"user": "kc", "password": PW})
        if s == 303:
            break
    except OSError:
        pass
    time.sleep(1)
s, _, d = req("GET", "/backup")
m = re.search(r'name=csrf value="([^"]+)"', d)
csrf = m.group(1) if m else ""
ok(s == 200 and "No backups yet" in d and csrf, "signed in; the Backup page says there are no backups yet")
ok(os.environ["T"] + "/bk" in d, "the page offers the directory MAILHUB_BACKUP_DIRS names")

m = imaplib.IMAP4("127.0.0.1", 10163); m.login("kc", PW)
for i in range(3):
    m.append("INBOX", None, None, f"From: a@example.com\r\nTo: kc@example.com\r\nSubject: keep {i}\r\n\r\nbody {i}\r\n".encode())
m.logout()

s, _, d = req("POST", "/backup/add", {"kind": "local", "name": "disk", "dir": T + "/bk", "sub": "pm",
                                      "password": BPW, "password2": BPW})
ok("Saved disk" in d, "a local destination is saved")
ok(wait(lambda: status("disk").get("verified")), "it is checked: the repository is made")
ok(os.path.exists(f"{T}/bk/pm/config"), "the repository is in the directory chosen")
s, _, d = req("POST", "/backup/add", {"kind": "local", "name": "disk", "dir": T + "/bk", "sub": "pm2",
                                      "password": BPW, "password2": BPW})
ok("already" in d, "a second destination of the same name is refused")
s, _, d = req("POST", "/backup/add", {"kind": "local", "name": "bad", "dir": "/etc", "sub": "x",
                                      "password": BPW, "password2": BPW})
ok("not a directory backups may use" in d, "a directory MAILHUB_BACKUP_DIRS does not name is refused")
s, _, d = req("POST", "/backup/add", {"kind": "local", "name": "short", "dir": T + "/bk", "sub": "x",
                                      "password": "short", "password2": "short"})
ok("12 characters" in d, "a short password is refused")

desktop = sh("podman", "inspect", "-f", "{{.State.Status}}", f"{N}-desktop").stdout.strip() == "running"
if desktop:
    sh("podman", "exec", f"{N}-desktop", "sh", "-c",
       "mkdir -p /home/tb/.cache/junk /home/tb/.mozilla/x/cache2 && echo junk > /home/tb/.cache/junk/f && echo c > /home/tb/.mozilla/x/cache2/f && echo keep > /home/tb/keep.txt")
s, _, d = req("POST", "/backup/run", {"name": "disk"})
ok(wait(lambda: status("disk").get("last_ok")), "Back up now: the backup is made")
st = status("disk")
ok(st.get("files", 0) > 3 and st.get("snapshot"), f"it reports files and a snapshot ({st.get('files')} files, {st.get('snapshot')})")
if desktop:
    ok(wait(lambda: sh("podman", "inspect", "-f", "{{.State.Status}}", f"{N}-desktop").stdout.strip() == "running", 30),
       "the desktop runs again after the backup")

env = dict(os.environ, RESTIC_PASSWORD=BPW)
r = sh("podman", "run", "--rm", "-e", "RESTIC_PASSWORD", "-v", f"{T}/bk:/b:z", "--entrypoint", "restic",
       f"localhost/mailhub-backup:dev", "-r", "/b/pm", "ls", "latest", env=env)
files = r.stdout
ok("/vol/mail/kc" in files and "/site/users" in files and "/meta/manifest.json" in files,
   "the snapshot holds the mail, the site directory and what was installed")
ok("/site/setup/token" not in files, "but not the one-time setup key")
if desktop:
    ok("/vol/desktop-home/keep.txt" in files and "/vol/desktop-home/.cache/junk" not in files
       and "cache2/f" not in files, "the desktop's home without its caches")
ok(re.search(r"/vol/mail/kc/.*Maildir/cur/|/vol/mail/kc/.*Maildir/new/", files) is not None, "the messages are in it")
r = sh("podman", "run", "--rm", "-e", "RESTIC_PASSWORD", "-v", f"{T}/bk:/b:z", "--entrypoint", "restic",
       f"localhost/mailhub-backup:dev", "-r", "/b/pm", "dump", "latest", "/meta/manifest.json", env=env)
try:
    man = json.loads(r.stdout)
except ValueError:
    man = {}
ok(man.get("hub") == N and man.get("pod_mail_commit") and "MAILHUB_IMAP_PUBLISH" in man.get("settings", {}),
   "the manifest names the hub, the commit and its settings")
r = sh("podman", "run", "--rm", "-e", "RESTIC_PASSWORD", "-v", f"{T}/bk:/b:z", "--entrypoint", "restic",
       f"localhost/mailhub-backup:dev", "-r", "/b/pm", "cat", "config", env=dict(os.environ, RESTIC_PASSWORD="wrong password 123"))
ok(r.returncode != 0, "the repository cannot be read without its password")

req("POST", "/backup/run", {"name": "disk"})
time.sleep(2)
s, _, d = req("POST", "/backup/snapshots", {"name": "disk"})
ok(wait(lambda: os.path.exists(os.path.join(CTL, "snapshots-disk.json")) and
        len(json.load(open(os.path.join(CTL, "snapshots-disk.json")))["snapshots"]) == 2),
   "Snapshots: both backups are listed")
s, _, d = req("GET", "/backup?show=disk")
snap = json.load(open(os.path.join(CTL, "snapshots-disk.json")))["snapshots"][0]["id"]
ok(snap in d, "the page shows them")
req("POST", "/backup/check", {"name": "disk"})
ok(wait(lambda: status("disk").get("last_check_ok")), "Check: no errors")

# requests are checked before anything is done
os.makedirs(os.path.join(CTL, "requests"), exist_ok=True)
for i, bad in enumerate([{"action": "restore", "destination": "disk", "snapshot": "; rm -rf /"},
                         {"action": "rm", "destination": "disk"}, {"action": "backup", "destination": "../x"}, "junk"]):
    with open(os.path.join(CTL, "requests", f"0-bad{i}.json"), "w") as f:
        f.write(json.dumps(bad) if not isinstance(bad, str) else bad)
# (each is moved aside before it is looked at: wait for the refusals themselves)
ok(wait(lambda: not [x for x in os.listdir(os.path.join(CTL, "requests")) if x.endswith(".json")]
        and open(os.path.join(CTL, "backup.log")).read().count("refused") >= 4, 90), "bad requests are refused")

if S3 == "1":
    ca = open(f"{T}/ca.pem").read()
    s, _, d = req("POST", "/backup/add", {"kind": "s3", "name": "s3", "url": "https://s3server:9000", "bucket": "pm-test",
                                          "key_id": "pmtestkey", "secret": f"pmtest-secret-{PW}", "ca": ca,
                                          "generate": "yes"})
    m = re.search(r"backup password for this destination is<pre>([^<]+)</pre>", d)
    ok(m is not None, "an S3 destination is saved, with a password made for it and shown once")
    s3pw = m.group(1) if m else "x"
    s, _, d2 = req("GET", "/backup")
    ok(s3pw not in d2, "the made password is not shown again")
    ok(wait(lambda: status("s3").get("verified"), 90), f"the S3 server is reached through its CA, the bucket and repository made {status('s3').get('verify_error', '')}")
    req("POST", "/backup/run", {"name": "s3"})
    ok(wait(lambda: status("s3").get("last_ok"), 180), "a backup goes to S3")
else:
    print("SKIP  the S3 server could not be started (no S3 destination test)")
    s3pw = None

# no password in any log, status or site file
blobs = ""
for root, dirs, fs in os.walk(CTL):
    for fn in fs:
        try:
            blobs += open(os.path.join(root, fn), errors="replace").read()
        except OSError:
            pass
for root, dirs, fs in os.walk(f"{T}/site"):
    for fn in fs:
        try:
            blobs += open(os.path.join(root, fn), errors="replace").read()
        except OSError:
            pass
blobs += sh("journalctl", "--user", "-u", f"{N}-ctl", "-u", f"{N}-backup", "-u", f"{N}-admin", "--no-pager").stdout
blobs += sh("podman", "logs", f"{N}-admin").stdout + sh("podman", "logs", f"{N}-admin").stderr
ok(BPW not in blobs and (s3pw is None or s3pw not in blobs) and f"pmtest-secret-{PW}" not in blobs,
   "no backup password or S3 secret in the logs, status or site files")
r = sh("podman", "run", "--rm", "--entrypoint", "stat", "-v", f"{N}-secrets:/s", "localhost/mailhub-backup:dev",
       "-c", "%a %u", "/s/backup-disk.password")
ok(r.stdout.strip() == "400 0", f"a destination's password is 0400 and root's ({r.stdout.strip()})")
r = sh("podman", "run", "--rm", "--user", "5001", "--entrypoint", "cat", "-v", f"{N}-secrets:/s",
       "localhost/mailhub-backup:dev", "/s/backup-disk.password")
ok(r.returncode != 0, "the fetcher's uid cannot read it")

# stale: the admins are told, by mail and on every page
st = json.load(open(os.path.join(CTL, "status.json")))
st["destinations"]["disk"]["last_ok"] = int(time.time()) - 3 * 86400
st["notified"] = 0
json.dump(st, open(os.path.join(CTL, "status.json"), "w"))
r = sh(os.path.join(SHARE, "hubctl.sh"), "run", "notify")
m = imaplib.IMAP4("127.0.0.1", 10163); m.login("kc", PW); m.select("INBOX")
typ, data = m.search(None, "SUBJECT", f'"Backups of the {N} hub need you"')
ok(bool(data[0].split()), "a stale backup is mailed to the admins")
r = sh(os.path.join(SHARE, "hubctl.sh"), "run", "notify")
typ, data = m.search(None, "SUBJECT", f'"Backups of the {N} hub need you"')
ok(len(data[0].split()) == 1, "once a day, not each time")
m.logout()
s, _, d = req("GET", "/users")
ok("Backups: disk: no backup for two days" in d, "every page warns")

s, _, d = req("POST", "/backup/remove", {"name": "disk"})
s, _, d = req("GET", "/backup?" + urllib.parse.urlencode({"k": "x"}))
ok("disk" in d, "Remove without 'sure' removes nothing")
s, loc, d = req("POST", "/backup/remove", {"name": "disk", "confirm": "yes"})
r = sh("podman", "run", "--rm", "--entrypoint", "ls", "-v", f"{N}-secrets:/s", "localhost/mailhub-backup:dev", "/s")
ok("backup-disk" not in r.stdout and 'name = "disk"' not in open(f"{T}/site/backup.toml").read(),
   "Remove: the destination and its secrets are gone")
ok(os.path.exists(f"{T}/bk/pm/config"), "its backups are left where they were")

r = sh("systemctl", "--user", "list-timers", f"{N}-backup.timer", "--no-pager")
ok(f"{N}-backup.timer" in r.stdout, "the nightly timer is set")
raise SystemExit(fail)
PY
rc=$?
[ $rc = 0 ] && echo "ALL PASS" || echo "SOME FAILED"
exit $rc
