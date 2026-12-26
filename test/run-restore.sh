#!/bin/bash
# Restoring, end to end, with a hub installed by deploy/install.sh beside any
# other (MAILHUB_NAME=mhbk, ports of its own, images tagged dev):
#  1. a new hub's first page; two backups to a local destination, the mail
#     and the desktop changed between them;
#  2. the older one restored on the running hub from the Backup page;
#  3. the hub removed altogether and installed again from nothing, on a new
#     site directory: signed in as admin/admin, the first page's "Restored
#     from a backup", and the snapshot taken before the restore in 2 chosen
#     (the hub as it was before it: the restore undone) and restored.
# Checks: the restore drill (Drill: the snapshot restored aside, not into
# the hub); the mail, the desktop's home and its ssh host key as they were in
# the snapshot; the hub on hold (no fetching, the desktop off, its queued
# work set aside) until Resume; a snapshot of the hub as it was taken first,
# not pruned with the daily ones; the site directory as it was kept aside;
# the restored hub's own admin signs in. Everything is removed afterwards
# (KEEP=1 leaves it).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
N=mhbk
KEEP=${KEEP:-0}
export MAILHUB_NAME=$N MAILHUB_IMAGE_TAG=dev MAILHUB_IMAP_PUBLISH=127.0.0.1:10163 \
  MAILHUB_ADMIN_PUBLISH=127.0.0.1:10193 MAILHUB_DESKTOP_PUBLISH=127.0.0.1:2294 \
  MAILHUB_LOCAL_KEYS=none MAILHUB_XPRA_HOSTS=
SHARE=${XDG_DATA_HOME:-$HOME/.local/share}/pod-mail/$N
Q=${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd
SD=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user

uninstall() {
  systemctl --user disable -q --now $N-backup.timer $N-drill.timer $N-ctl.path 2>/dev/null
  systemctl --user stop $N-desktop $N-admin $N-fetch $N-store 2>/dev/null
  rm -f "$Q"/$N.network "$Q"/$N-*.volume "$Q"/$N-*.container "$SD"/$N-*
  systemctl --user daemon-reload
  podman rm -f -v -t 2 $N-backup-run $N-desktop $N-admin $N-fetch $N-store >/dev/null 2>&1
  for v in $(podman volume ls -q | grep "^$N-"); do podman volume rm -f "$v" >/dev/null; done
  podman network rm -f $N >/dev/null 2>&1
  rm -rf "$SHARE" "${XDG_CONFIG_HOME:-$HOME/.config}/find-xpra/hosts.d/$N.xpra"
}
cleanup() {
  uninstall
  [ -n "${T:-}" ] && podman unshare rm -rf "$T"
}

cleanup
T=$(mktemp -d); chmod 755 "$T"
[ "$KEEP" = 1 ] || trap cleanup EXIT
mkdir -p "$T/bk"
export MAILHUB_BACKUP_DIRS=$T/bk
PW=$(head -c 18 /dev/urandom | base64 | tr -d '/+=')
echo "== install $N"
echo "$PW" | bash "$HERE/deploy/install.sh" "$T/site" --admin kc > "$T/install.log" 2>&1 \
  || { tail -20 "$T/install.log"; exit 1; }
export N T PW SHARE HERE

python3 - <<'PY'
import http.client, imaplib, json, os, re, subprocess, time, urllib.parse
N, T, PW, SHARE, HERE = (os.environ[k] for k in ("N", "T", "PW", "SHARE", "HERE"))
CTL = os.path.join(SHARE, "ctl")
BPW = "restore-pass-" + PW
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
        body = urllib.parse.urlencode(dict(form, csrf=csrf))
        h["Content-Type"] = "application/x-www-form-urlencoded"
    c.request(method, path, body, h)
    r = c.getresponse()
    d = r.read().decode()
    if r.getheader("Set-Cookie"):
        cookie = r.getheader("Set-Cookie").split(";")[0]
    return r.status, r.getheader("Location") or "", d
def login(user, pw, secs=120):
    """sign in (waiting for the admin service); the CSRF token from the next page"""
    global cookie, csrf
    cookie = ""
    end = time.time() + secs
    while time.time() < end:
        try:
            s, loc, d = req("POST", "/login", {"user": user, "password": pw})
            if s == 303:
                s2, _, d2 = req("GET", "/backup")
                m = re.search(r'name=csrf value="([^"]+)"', d2)
                csrf = m.group(1) if m else ""
                return loc
        except OSError:
            pass
        time.sleep(2)
    return None
def status(name):
    try:
        return json.load(open(os.path.join(CTL, "status.json")))["destinations"].get(name, {})
    except (OSError, ValueError, KeyError):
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
def imap_count(user, pw):
    m = imaplib.IMAP4("127.0.0.1", 10163); m.login(user, pw)
    typ, data = m.select("INBOX")
    n = int(data[0])
    m.logout()
    return n
def vol_cat(vol, path):
    return sh("podman", "run", "--rm", "--entrypoint", "cat", "-v", f"{N}-{vol}:/v:ro",
              "localhost/mailhub-backup:dev", f"/v/{path}").stdout
def active(unit):
    return sh("systemctl", "--user", "is-active", unit).stdout.strip()
def snapshots():
    req("POST", "/backup/snapshots", {"name": "disk"})
    p = os.path.join(CTL, "snapshots-disk.json")
    t0 = time.time()
    wait(lambda: os.path.getmtime(p) > t0 - 1 and json.load(open(p))["at"] >= int(t0) - 1, 120)
    return json.load(open(p))["snapshots"]
def backup():
    before = status("disk").get("last_ok", 0)
    req("POST", "/backup/run", {"name": "disk"})
    wait(lambda: status("disk").get("last_ok", 0) > before)
    return status("disk").get("snapshot")

# --- 1. a new hub; two backups
loc = login("kc", PW)
ok(loc == "/start", f"a new hub's admin is sent to the first page ({loc})")
s, _, d = req("GET", "/start")
ok("A new hub" in d and "Restored from a backup" in d and "A mirror of another hub" in d,
   "it offers a new hub, a restore and a mirror")
s, loc, d = req("POST", "/start/new", {})
s, loc2, _ = req("GET", "/")
ok(loc2 == "/users", "after 'Start a new hub' the hub is not new any more")

m = imaplib.IMAP4("127.0.0.1", 10163); m.login("kc", PW)
for i in range(3):
    append_ok(m, f"From: a@example.com\r\nSubject: m{i}\r\n\r\nbody {i}\r\n".encode())
m.logout()
hostkey = sh("podman", "exec", f"{N}-desktop", "sh", "-c", "cat /etc/ssh/keys/*ed25519*.pub").stdout.strip()
ok(hostkey.startswith("ssh-ed25519"), "the desktop has its ssh host key")
# a job queued for the desktop (the desktop stopped, so that it is not done)
sh("systemctl", "--user", "stop", f"{N}-desktop")
sh("podman", "exec", f"{N}-store", "sh", "-c",
   "mkdir -p /var/spool/mailhub/send && echo '{}' > /var/spool/mailhub/send/test-job.json")
sh("podman", "run", "--rm", "--entrypoint", "sh", "-v", f"{N}-desktop-home:/h", "localhost/mailhub-backup:dev",
   "-c", "echo one > /h/keep.txt")
s, _, d = req("POST", "/backup/add", {"kind": "local", "name": "disk", "dir": T + "/bk", "sub": "pm",
                                      "password": BPW, "password2": BPW})
ok(wait(lambda: status("disk").get("verified")), "a local destination")
s1 = backup()
ok(bool(s1), f"the first backup ({s1})")
req("POST", "/backup/drill", {"name": "disk"})
ok(wait(lambda: status("disk").get("last_drill_ok") and status("disk").get("drill_snapshot") == s1)
   and status("disk").get("drill_messages") == 3 and status("disk").get("drill_live") == 3,
   f"Drill: the newest snapshot restored aside and checked, 3 messages ({status('disk').get('drill_error', '')})")
s, _, d = req("GET", "/backup")
ok("restore drill" in d and "3 messages" in d, "the Backup page shows the drill")
ok(imap_count("kc", PW) == 3, "the drill left the hub as it was")
sh("systemctl", "--user", "start", f"{N}-desktop")
m = imaplib.IMAP4("127.0.0.1", 10163); m.login("kc", PW); m.select("INBOX")
m.store("1", "+FLAGS", "\\Deleted"); m.expunge(); m.logout()
sh("podman", "exec", f"{N}-store", "rm", "-f", "/var/spool/mailhub/send/test-job.json")
sh("podman", "run", "--rm", "--entrypoint", "sh", "-v", f"{N}-desktop-home:/h", "localhost/mailhub-backup:dev",
   "-c", "echo two > /h/keep.txt")
s2 = backup()
ok(bool(s2) and s2 != s1, f"the second backup ({s2}), a message deleted and the desktop changed since")

# --- 2. the first one restored on the running hub
snaps = snapshots()
ok({s1, s2} <= {x["id"] for x in snaps}, "both are listed")
s, loc, d = req("POST", "/backup/restore", {"name": "disk", "snapshot": s1})
ok("replace this hub" in urllib.parse.unquote_plus(loc) and active(f"{N}-store") == "active",
   "Restore without the tick does nothing")
s, _, d = req("POST", "/backup/restore", {"name": "disk", "snapshot": s1, "confirm": "yes"})
ok("Restoring" in d, "Restore: the hub is being restored")
ok(wait(lambda: status("disk").get("restored_snapshot") == s1 and os.path.exists(f"{T}/site/hold"), 300),
   "the snapshot is restored, and the hub is on hold")
ok(wait(lambda: active(f"{N}-store") == "active" and active(f"{N}-admin") == "active", 120), "the hub starts again")
ok(wait(lambda: imap_count("kc", PW) == 3, 60), "the mail is as it was in the snapshot (3 messages)")
ok(vol_cat("desktop-home", "keep.txt").strip() == "one", "the desktop's home is as it was")
ok(active(f"{N}-desktop") != "active", "on hold, the desktop does not run")
ok(wait(lambda: "on hold" in sh("podman", "logs", f"{N}-fetch").stderr + sh("podman", "logs", f"{N}-fetch").stdout, 60),
   "on hold, the fetcher fetches nothing")
r = sh("podman", "exec", f"{N}-store", "sh", "-c", "ls /var/spool/mailhub/send/ /var/spool/mailhub/held/*/send/")
ok("test-job.json" in r.stdout.split("held")[-1] and r.stdout.count("test-job.json") == 1,
   "the job queued for the desktop is set aside, not done")
ok(any(os.path.exists(os.path.join(CTL, d, "site", "users")) for d in os.listdir(CTL) if d.startswith("before-restore-")),
   "the site directory as it was is kept aside")
loc = login("kc", PW)
s, _, d = req("GET", "/users")
ok("This hub is on hold" in d and s1 in d and "1 job queued" in d, "every page says the hub is on hold, and why")
snaps = snapshots()
ok(any("before-restore" in x["tags"] for x in snaps) and {s1, s2} <= {x["id"] for x in snaps},
   "a snapshot of the hub as it was was taken first; the one restored is still there")
before = status("disk").get("last_ok", 0)
req("POST", "/backup/run", {"name": "disk"})
wait(lambda: status("disk").get("last_ok", 0) > before)
snaps = snapshots()
ok(any("before-restore" in x["tags"] for x in snaps),
   "a backup's pruning afterwards keeps the one taken before the restore")
s, loc, d = req("POST", "/hold/resume", {})
ok(wait(lambda: not os.path.exists(f"{T}/site/hold") and active(f"{N}-desktop") == "active", 120),
   "Resume: the hold is lifted and the desktop runs")
ok(wait(lambda: "no accounts yet" in sh("podman", "logs", "--since", "2m", f"{N}-fetch").stderr, 60),
   "the fetcher runs again")

raise SystemExit(10 if fail else 0)
PY
rc=$?
[ $rc != 0 ] && { echo "SOME FAILED (part 1, rc $rc)"; exit 1; }

echo "== the hub removed altogether (the backups kept), installed again from nothing"
OLDKEY=$(podman run --rm --entrypoint sh -v $N-desktop-hostkeys:/k:ro localhost/mailhub-backup:dev -c 'cat /k/*ed25519*.pub')
uninstall
podman unshare rm -rf "$T/site"
bash "$HERE/deploy/install.sh" "$T/site2" --start > "$T/install2.log" 2>&1 || { tail -20 "$T/install2.log"; exit 1; }
export OLDKEY
python3 - <<'PY'
import http.client, imaplib, json, os, re, subprocess, time, urllib.parse
N, T, PW, SHARE = (os.environ[k] for k in ("N", "T", "PW", "SHARE"))
CTL = os.path.join(SHARE, "ctl")
BPW = "restore-pass-" + PW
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
        body = urllib.parse.urlencode(dict(form, csrf=csrf))
        h["Content-Type"] = "application/x-www-form-urlencoded"
    c.request(method, path, body, h)
    r = c.getresponse()
    d = r.read().decode()
    if r.getheader("Set-Cookie"):
        cookie = r.getheader("Set-Cookie").split(";")[0]
    return r.status, r.getheader("Location") or "", d
def login(user, pw, secs=120):
    global cookie, csrf
    cookie = ""
    end = time.time() + secs
    while time.time() < end:
        try:
            s, loc, d = req("POST", "/login", {"user": user, "password": pw})
            if s == 303:
                s2, _, d2 = req("GET", "/start" if loc == "/start" else "/backup")
                m = re.search(r'name=csrf value="([^"]+)"', d2)
                csrf = m.group(1) if m else ""
                return loc
        except OSError:
            pass
        time.sleep(2)
    return None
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
def active(unit):
    return sh("systemctl", "--user", "is-active", unit).stdout.strip()

loc = login("admin", "admin")
ok(loc == "/start", f"the new install: admin / admin, sent to the first page ({loc})")
s, loc, d = req("POST", "/backup/add", {"purpose": "restore", "kind": "local", "name": "disk",
                                        "dir": T + "/bk", "sub": "pm", "password": BPW})
ok(loc.startswith("/backup?show=disk"), "'Restored from a backup': the destination and its password")
p = os.path.join(CTL, "snapshots-disk.json")
ok(wait(lambda: len(json.load(open(p))["snapshots"]) >= 3, 120), "its snapshots are listed")
snaps = json.load(open(p))["snapshots"]
# the one taken before the restore in part 2: the hub then had 2 messages, keep.txt "two"
s, _, d = req("GET", "/backup?show=disk")
pre = [x["id"] for x in snaps if "before-restore" in x["tags"]]
s2 = pre[0] if pre else "none"
ok(s2 in d and "Restore" in d and "before a restore" in d,
   f"the page offers to restore each, and marks the one taken before a restore ({s2})")
s, _, d = req("POST", "/backup/restore", {"name": "disk", "snapshot": s2, "confirm": "yes"})
ok(wait(lambda: os.path.exists(os.path.join(os.environ["T"], "site2", "hold"))
        and active(f"{N}-store") == "active" and active(f"{N}-admin") == "active", 300), "restored, on hold")
def count():
    m = imaplib.IMAP4("127.0.0.1", 10163); m.login("kc", PW)
    typ, data = m.select("INBOX"); m.logout()
    return int(data[0])
ok(wait(lambda: count() == 2, 90), "the first hub's mail user signs in with its password; its mail is there "
   f"(2 messages; {count()}; restored {json.load(open(os.path.join(CTL, 'status.json')))['destinations']['disk'].get('restored_snapshot')})")
r = sh("podman", "run", "--rm", "--entrypoint", "cat", "-v", f"{N}-desktop-home:/h:ro", "localhost/mailhub-backup:dev", "/h/keep.txt")
ok(r.stdout.strip() == "two", f"the desktop's home is the first hub's ({r.stdout.strip()!r})")
r = sh("podman", "run", "--rm", "--entrypoint", "sh", "-v", f"{N}-desktop-hostkeys:/k:ro", "localhost/mailhub-backup:dev",
       "-c", "cat /k/*ed25519*.pub")
ok(r.stdout.strip() == os.environ["OLDKEY"].strip(), "the desktop's ssh host key is the first hub's")
loc = login("kc", PW)
ok(loc == "/users", "the first hub's admin signs in to the restored hub")
s, _, d = req("GET", "/users")
ok("This hub is on hold" in d and f"hub {N}" in d, "the restored hub is on hold, and says from where")
ok(active(f"{N}-desktop") != "active", "its desktop is off")
req("POST", "/hold/resume", {})
ok(wait(lambda: active(f"{N}-desktop") == "active", 120), "Resume: the desktop runs")
raise SystemExit(fail)
PY
rc=$?
[ $rc = 0 ] && echo "ALL PASS" || echo "SOME FAILED"
exit $rc
