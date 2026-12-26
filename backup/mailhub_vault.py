#!/usr/bin/env python3
"""pod-mail vault: keeps other hubs' backups, restic repositories over sftp.

Run as the NAME-vault container (the mailhub-backup image), with
  /vault  the NAME-vault volume: clients/USER/repo (each client hub's
          repository; USER's sftp chroot is clients/USER), keys/USER (its
          ssh key), mirror/USER.password (a mirror's repository password),
          hostkeys/, pending/, clients.json
  /ctl    ~/.local/share/pod-mail/NAME/ctl/vault: token.json (a pairing
          code's one-time token, written by the admin service, removed here
          once used or expired) and status.json (written here: the host
          key's fingerprint and the clients, for the admin pages)

sshd, on port 2222 in the container: the user "enroll" signs in with a
pairing code's token as its password and can only run "mailhub-vault
enroll", which hands over the client's key; each client, "c-NAME", signs in
with its key, sftp only, inside its own directory. No shell, no forwarding.

    mailhub-vault serve       run sshd and keep its accounts
    mailhub-vault enroll      (sshd's ForceCommand for "enroll")

SPDX-License-Identifier: GPL-3.0-or-later
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time

V, CTL = "/vault", "/ctl"
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
USER_RE = re.compile(r"c-[a-z0-9][a-z0-9-]{0,40}")
KEY_RE = re.compile(r"ssh-ed25519 [A-Za-z0-9+/]{60,80}={0,2}")
ENROLL_UID, FIRST_UID = 6999, 7001
SSHD_CONFIG = """# pod-mail vault (written by mailhub-vault)
Port 2222
HostKey /vault/hostkeys/ssh_host_ed25519_key
PidFile /run/sshd-vault.pid
UsePAM no
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
AuthorizedKeysFile /vault/keys/%u
AllowUsers enroll c-*
AllowTcpForwarding no
AllowStreamLocalForwarding no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
PermitTTY no
GatewayPorts no
PermitUserRC no
PermitUserEnvironment no
MaxAuthTries 3
MaxSessions 4
LoginGraceTime 30
Subsystem sftp internal-sftp
Match User enroll
    PasswordAuthentication yes
    PubkeyAuthentication no
    ForceCommand /usr/local/bin/mailhub-vault enroll
Match User c-*
    ChrootDirectory /vault/clients/%u
    ForceCommand internal-sftp -d /repo
"""


def now():
    return int(time.time())


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


def write_atomic(path, text, mode=0o644, uid=None):
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, mode)
    if uid is not None:
        os.chown(tmp, uid, uid)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


# --- the pairing code's token (written by the admin service)

def token():
    """the token, while it is good: {"token", "mode", "expires", "for", "standby"} or None"""
    t = read_json(os.path.join(CTL, "token.json"), None)
    if not isinstance(t, dict) or not isinstance(t.get("token"), str) or len(t["token"]) < 20:
        return None
    if t.get("mode") not in ("space", "mirror") or not isinstance(t.get("expires"), int):
        return None
    if t["expires"] < now():
        try:
            os.remove(os.path.join(CTL, "token.json"))
            log("the pairing code expired unused")
        except OSError:
            pass
        return None
    if t.get("for") and not USER_RE.fullmatch(t["for"]):
        return None
    return t


_hash_cache = {}


def crypt(pw):
    """a SHA-512 crypt hash, for /etc/shadow (openssl: Python has no crypt any more)"""
    key = hashlib.sha256(pw.encode()).hexdigest()
    if key not in _hash_cache:
        r = subprocess.run(["openssl", "passwd", "-6", "-stdin"], input=pw, capture_output=True, text=True, check=True)
        _hash_cache.clear()
        _hash_cache[key] = r.stdout.strip()
    return _hash_cache[key]


# --- accounts

def clients():
    c = read_json(os.path.join(V, "clients.json"), {})
    return {u: d for u, d in c.items() if USER_RE.fullmatch(u) and isinstance(d, dict)} if isinstance(c, dict) else {}


def write_accounts(cl, tok):
    """/etc/passwd, group and shadow: the image's own, enroll, and each client"""
    base = {f: open(f"/etc/{f}.base", encoding="utf-8").read() for f in ("passwd", "group", "shadow")}
    pw, gr, sh = [base["passwd"]], [base["group"]], [base["shadow"]]
    pw.append(f"enroll:x:{ENROLL_UID}:{ENROLL_UID}:pairing:/nonexistent:/bin/sh\n")
    gr.append(f"enroll:x:{ENROLL_UID}:\n")
    sh.append(f"enroll:{crypt(tok['token']) if tok else '!'}:19000:0:99999:7:::\n")
    for u, d in sorted(cl.items()):
        pw.append(f"{u}:x:{d['uid']}:{d['uid']}:{d.get('name', '')}:/repo:/usr/sbin/nologin\n")
        gr.append(f"{u}:x:{d['uid']}:\n")
        sh.append(f"{u}:*:19000:0:99999:7:::\n")       # (key only; "*" is not "locked")
    for f, lines in (("passwd", pw), ("group", gr), ("shadow", sh)):
        text = "".join(x if x.endswith("\n") else x + "\n" for x in lines)
        try:
            if open(f"/etc/{f}", encoding="utf-8").read() == text:
                continue
        except OSError:
            pass
        write_atomic(f"/etc/{f}", text, 0o640 if f == "shadow" else 0o644)


def enrol(req, tok, cl):
    """a client's key, from a pending request: (user, mode) or raises ValueError"""
    name, key = req.get("name", ""), (req.get("pubkey") or "").strip()
    if not NAME_RE.fullmatch(name if isinstance(name, str) else ""):
        raise ValueError("the hub's name is not valid")
    m = KEY_RE.match(key)
    if not m:
        raise ValueError("not an ed25519 public key")
    key = m.group(0)
    if tok.get("for"):
        user = tok["for"]
        if user not in cl:
            raise ValueError("the pairing code is for a hub this vault does not keep any more")
    else:
        user = f"c-{name}"
        i = 2
        while user in cl:
            user = f"c-{name}-{i}"
            i += 1
        uid = max([d["uid"] for d in cl.values()] + [FIRST_UID - 1]) + 1
        cl[user] = {"uid": uid, "name": name, "added": now()}
    d = cl[user]
    d.update(mode=tok["mode"], enrolled=now(), host=str(req.get("host", ""))[:64])
    home = os.path.join(V, "clients", user)
    os.makedirs(os.path.join(home, "repo"), exist_ok=True)
    os.chown(home, 0, 0)
    os.chmod(home, 0o755)
    os.chown(os.path.join(home, "repo"), d["uid"], d["uid"])
    os.chmod(os.path.join(home, "repo"), 0o700)
    write_atomic(os.path.join(V, "keys", user), key + "\n", 0o644, 0)
    pwf = os.path.join(V, "mirror", f"{user}.password")
    if tok["mode"] == "mirror":
        pw = req.get("password", "")
        if not isinstance(pw, str) or len(pw) < 12:
            raise ValueError("a mirror needs the repository's password")
        write_atomic(pwf, pw + "\n", 0o400, 0)
    elif os.path.exists(pwf):
        os.remove(pwf)
    write_atomic(os.path.join(V, "clients.json"), json.dumps(cl, indent=1))
    return user, tok["mode"]


def do_pending(cl):
    changed = False
    pd = os.path.join(V, "pending")
    for f in sorted(os.listdir(pd)):
        p = os.path.join(pd, f)
        if f.endswith(".result"):
            if os.path.getmtime(p) < time.time() - 120:
                os.remove(p)
            continue
        if not re.fullmatch(r"[0-9a-f]{32}\.json", f):
            continue
        st = os.stat(p)
        res = {}
        try:
            if st.st_uid != ENROLL_UID or st.st_size > 65536:
                raise ValueError("not a request from the pairing user")
            tok = token()
            if not tok:
                raise ValueError("the pairing code is not good any more (used, or expired)")
            user, mode = enrol(read_json(p, {}), tok, cl)
            os.remove(os.path.join(CTL, "token.json"))      # (once)
            if tok.get("standby") and mode == "mirror":
                # (a code made on a new hub's first page: this hub becomes the mirror's standby)
                write_atomic(os.path.join(CTL, "standby.json"), json.dumps({"client": user}))
            res = {"user": user, "mode": mode}
            log(f"paired: {user} ({mode}) from {cl[user].get('host', '?')}")
            changed = True
        except (ValueError, OSError) as e:
            res = {"error": str(e)}
            log(f"pairing refused: {e}")
        os.remove(p)
        write_atomic(os.path.join(pd, f[:-5] + ".result"), json.dumps(res), 0o644)
    return changed


def du(path):
    total, newest = 0, 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                s = os.lstat(os.path.join(root, f))
            except OSError:
                continue
            total += s.st_size
            newest = max(newest, int(s.st_mtime))
    return total, newest


def write_status(fp, pub, cl, tok):
    out = []
    for u, d in sorted(cl.items()):
        repo = os.path.join(V, "clients", u, "repo")
        size, newest = du(repo)
        try:
            nsnap = len(os.listdir(os.path.join(repo, "snapshots")))
        except OSError:
            nsnap = 0
        out.append({"user": u, "name": d.get("name", ""), "host": d.get("host", ""), "mode": d.get("mode", "space"),
                    "enrolled": d.get("enrolled", 0), "bytes": size, "last_upload": newest, "snapshots": nsnap})
    st = {"updated": now(), "fingerprint": fp, "hostkey": pub, "clients": out,
          "code": {"mode": tok["mode"], "expires": tok["expires"], "for": tok.get("for", "")} if tok else None}
    write_atomic(os.path.join(CTL, "status.json"), json.dumps(st, indent=1))


def serve():
    for d, mode in (("clients", 0o755), ("keys", 0o755), ("mirror", 0o700), ("hostkeys", 0o700), ("pending", 0o1733)):
        p = os.path.join(V, d)
        os.makedirs(p, exist_ok=True)
        os.chown(p, 0, 0)
        os.chmod(p, mode)
    os.chmod(V, 0o755)
    os.makedirs(CTL, exist_ok=True)
    hk = os.path.join(V, "hostkeys", "ssh_host_ed25519_key")
    if not os.path.exists(hk):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "pod-mail-vault", "-f", hk], check=True)
        log("made the vault's host key")
    pub = open(hk + ".pub", encoding="utf-8").read().split()[:2]
    pub = " ".join(pub)
    fp = subprocess.run(["ssh-keygen", "-lf", hk + ".pub"], capture_output=True, text=True, check=True).stdout.split()[1]
    for f in ("passwd", "group", "shadow"):
        if not os.path.exists(f"/etc/{f}.base"):
            shutil.copy(f"/etc/{f}", f"/etc/{f}.base")
    with open("/etc/ssh/sshd_config.vault", "w", encoding="utf-8") as f:
        f.write(SSHD_CONFIG)
    os.makedirs("/run/sshd", mode=0o755, exist_ok=True)
    cl = clients()
    tok = token()
    write_accounts(cl, tok)
    subprocess.run(["/usr/sbin/sshd", "-t", "-f", "/etc/ssh/sshd_config.vault"], check=True)
    sshd = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", "/etc/ssh/sshd_config.vault"])
    log(f"vault: sshd on 2222, host key {fp}, {len(cl)} hubs kept")
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    last_status, last_tok = 0, None
    while not stop:
        if sshd.poll() is not None:
            log(f"sshd exited ({sshd.returncode}); starting it again")
            time.sleep(2)
            sshd = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", "/etc/ssh/sshd_config.vault"])
        try:
            cl = clients()
            changed = do_pending(cl)
            tok = token()
            write_accounts(cl, tok)
            tkey = (tok or {}).get("expires")
            if changed or tkey != last_tok or time.time() - last_status > 30:
                write_status(fp, pub, cl, tok)
                last_status, last_tok = time.time(), tkey
        except Exception as e:      # noqa: BLE001 (keep serving)
            log(f"vault: {e}")
        time.sleep(1)
    sshd.terminate()
    return 0


def enroll():
    """as the user enroll (the token was its password): the client's request
    in, to pending/ for serve() to take; its answer out"""
    data = sys.stdin.buffer.read(65537)
    if len(data) > 65536:
        print(json.dumps({"error": "too long"}))
        return 1
    try:
        req = json.loads(data)
        assert isinstance(req, dict)
    except (ValueError, AssertionError):
        print(json.dumps({"error": "not a pairing request"}))
        return 1
    rid = secrets.token_hex(16)
    p = os.path.join(V, "pending", f"{rid}.json")
    fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(req, f)
    os.rename(p + ".tmp", p)
    res = os.path.join(V, "pending", f"{rid}.result")
    for _ in range(300):
        if os.path.exists(res):
            print(open(res, encoding="utf-8").read(), flush=True)
            return 0
        time.sleep(0.1)
    print(json.dumps({"error": "the vault did not answer"}))
    return 1


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "serve":
        sys.exit(serve())
    if cmd == "enroll":
        sys.exit(enroll())
    raise SystemExit(__doc__)
