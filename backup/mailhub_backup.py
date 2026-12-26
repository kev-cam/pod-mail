#!/usr/bin/env python3
"""pod-mail backups: the hub's volumes and site directory into restic
repositories (Cloudflare R2 or any S3, a local directory, another hub's vault).

Run by deploy/hubctl.sh in the mailhub-backup image, with
  /vol/<volume>   the hub's volumes (read-only, or read-write to restore)
  /site           the site directory (backup.toml, admin.toml; read-only)
  /secrets        the secrets volume (the destinations' passwords; read-only)
  /ctl            requests from the admin service, status and logs (read-write)
  /cache          restic's cache
  /local/<n>      the directories MAILHUB_BACKUP_DIRS allows (local destinations)
  /meta/manifest.json  what was installed (pod-mail commit, settings)

    mailhub-backup backup [DEST...]       back up to each enabled destination (or those named)
    mailhub-backup snapshots DEST         list a destination's snapshots (into /ctl)
    mailhub-backup check DEST [--full]    verify a repository (a part of the data, or all of it)
    mailhub-backup verify DEST            reach the repository, making it if it is new
    mailhub-backup restore DEST SNAP      restore a snapshot into /vol and /site-restore
    mailhub-backup request FILE           carry out one request from the admin service
    mailhub-backup request-action FILE    print what a request asks for (for hubctl), or "invalid"
    mailhub-backup notify                 tell the admins (LMTP) about stale or failing backups

Passwords are read from files and passed to restic as files or in its
environment; they are never logged, printed or put on a command line.

SPDX-License-Identifier: GPL-3.0-or-later
"""
import datetime
import json
import os
import re
import smtplib
import subprocess
import sys
import time
import tomllib
import email.message
import email.utils

VOL, SITE, SECRETS, CTL, LOCAL = "/vol", "/site", "/secrets", "/ctl", "/local"
MANIFEST = "/meta/manifest.json"
HUB = os.environ.get("MAILHUB_NAME", "mailhub")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
SNAP_RE = re.compile(r"[0-9a-f]{8,64}|latest")
KEEP = ["--keep-daily", "7", "--keep-weekly", "4", "--keep-monthly", "12"]
STALE = 2 * 86400            # an enabled destination with no backup this long is stale
# (caches: made again by the programs; locks: of the running programs)
EXCLUDES = [
    "/vol/desktop-home/.cache",
    "/vol/desktop-home/**/Cache", "/vol/desktop-home/**/Code Cache", "/vol/desktop-home/**/GPUCache",
    "/vol/desktop-home/**/Service Worker/CacheStorage", "/vol/desktop-home/**/cache2",
    "/vol/desktop-home/**/startupCache", "/vol/desktop-home/**/Crash Reports",
    "/vol/desktop-home/**/SingletonLock", "/vol/desktop-home/**/SingletonSocket",
    "/vol/desktop-home/**/SingletonCookie", "/vol/desktop-home/**/.parentlock",
    "/vol/desktop-home/**/lock",
    "/site/setup/token",
]


def now():
    return int(time.time())


def log(msg):
    line = f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        with open(os.path.join(CTL, "backup.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
        # (kept short: the last 400 lines)
        p = os.path.join(CTL, "backup.log")
        lines = open(p, encoding="utf-8").read().splitlines()
        if len(lines) > 500:
            write_atomic(p, "\n".join(lines[-400:]) + "\n")
    except OSError:
        pass


def write_atomic(path, text, mode=0o644):
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


# --- configuration

def config():
    try:
        with open(os.path.join(SITE, "backup.toml"), "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}


def destinations():
    out = {}
    for d in config().get("destination", []):
        name = d.get("name", "")
        if NAME_RE.fullmatch(name) and d.get("kind") in ("s3", "local", "hub"):
            out[name] = d
    return out


def secret(name):
    p = os.path.join(SECRETS, name)
    with open(p, encoding="utf-8") as f:
        return f.read().strip()


def local_dirs():
    """The host directories local destinations may use, as mounted here: [(host path, /local/n)]."""
    dirs = [d for d in os.environ.get("MAILHUB_BACKUP_DIRS", "").split(":") if d]
    return [(d, f"{LOCAL}/{i}") for i, d in enumerate(dirs)]


class Repo:
    """A destination's restic repository: its address and environment."""

    def __init__(self, name, d):
        self.name, self.d = name, d
        self.env = dict(os.environ, RESTIC_CACHE_DIR="/cache", RESTIC_PASSWORD_FILE=
                        os.path.join(SECRETS, f"backup-{name}.password"))
        self.opts = []
        kind = d["kind"]
        if kind == "s3":
            url = d.get("url", "").rstrip("/")
            bucket = d.get("bucket", "")
            if not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?", url) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,62}", bucket):
                raise ValueError("the S3 address or bucket is not valid")
            prefix = d.get("prefix", "").strip("/")
            if prefix and not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", prefix):
                raise ValueError("the S3 prefix is not valid")
            self.repo = f"s3:{url}/{bucket}" + (f"/{prefix}" if prefix else "")
            self.env["AWS_ACCESS_KEY_ID"] = secret(f"backup-{name}.s3-key-id")
            self.env["AWS_SECRET_ACCESS_KEY"] = secret(f"backup-{name}.s3-secret")
            self.env.setdefault("AWS_DEFAULT_REGION", d.get("region", "auto"))
            self.opts = ["-o", f"s3.region={d.get('region', 'auto')}", "-o", "s3.bucket-lookup=path"]
            # a private S3 server (MinIO, say) with a certificate of its own CA
            ca = os.path.join(SECRETS, f"backup-{name}.ca.pem")
            if os.path.exists(ca):
                self.opts += ["--cacert", ca]
        elif kind == "local":
            mounted = dict(local_dirs())
            base, sub = d.get("dir", ""), d.get("sub", "")
            if base not in mounted:
                raise ValueError(f"{base} is not one of the directories backups may use (MAILHUB_BACKUP_DIRS)")
            if not NAME_RE.fullmatch(sub):
                raise ValueError("the directory name is not valid")
            self.repo = f"{mounted[base]}/{sub}"
        else:   # another hub's vault (sftp)
            host, port, user = d.get("host", ""), str(d.get("port", "")), d.get("user", "")
            if not re.fullmatch(r"[A-Za-z0-9.:-]{1,253}", host) or not port.isdigit() or not NAME_RE.fullmatch(user):
                raise ValueError("the hub's address is not valid")
            key = os.path.join(SECRETS, f"backup-{name}.ssh-key")
            known = os.path.join(SECRETS, f"backup-{name}.known_hosts")
            ssh = (f"ssh -p {port} -i {key} -o IdentitiesOnly=yes -o UserKnownHostsFile={known} "
                   f"-o StrictHostKeyChecking=yes -o BatchMode=yes -o ServerAliveInterval=30 {user}@{host} -s sftp")
            self.repo = "sftp::/repo"
            self.opts = ["-o", f"sftp.command={ssh}"]

    # seconds a restic command may take; a destination that cannot be reached
    # (restic retries for a long while) must not hold up the others
    LIMITS = {"backup": 6 * 3600, "restore": 12 * 3600, "check": 3 * 3600, "forget": 3 * 3600}

    def run(self, *args, capture=True, check=True):
        cmd = ["restic", "-r", self.repo, *self.opts, *args]
        limit = self.LIMITS.get(args[0], 300)
        try:
            r = subprocess.run(cmd, env=self.env, capture_output=capture, text=True, timeout=limit)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"no answer from the repository in {limit // 60} minutes")
        if check and r.returncode:
            err = (r.stderr or "").strip().splitlines()
            raise RuntimeError(err[-1] if err else f"restic exited with {r.returncode}")
        return r

    def ensure(self):
        """the repository exists: made if it is new (a local one's directory too)"""
        r = self.run("cat", "config", check=False)
        if r.returncode == 0:
            return "reached"
        err = r.stderr or ""
        if r.returncode == 10 or "does not exist" in err or "Is there a repository" in err or "unable to open config" in err:
            if self.d["kind"] == "local":
                os.makedirs(self.repo, mode=0o700, exist_ok=True)
            self.run("init")
            return "made"
        lines = err.strip().splitlines()
        raise RuntimeError(lines[-1] if lines else "the repository cannot be reached")


# --- status (read by the admin service)

def status():
    return read_json(os.path.join(CTL, "status.json"), {"destinations": {}})


def set_status(name, **kv):
    st = status()
    d = st.setdefault("destinations", {}).setdefault(name, {})
    d.update(kv)
    st["updated"] = now()
    write_atomic(os.path.join(CTL, "status.json"), json.dumps(st, indent=1))


# --- the work

def volumes():
    return sorted(v for v in os.listdir(VOL) if os.path.isdir(os.path.join(VOL, v))) if os.path.isdir(VOL) else []


def backup(names=None):
    dests = destinations()
    todo = [n for n in (names or dests) if n in dests and (names or dests[n].get("enabled", True))]
    if not todo:
        log("backup: no destination to back up to")
        return 0
    os.makedirs("/meta", exist_ok=True)
    paths = [f"{VOL}/{v}" for v in volumes()] + [SITE] + ([MANIFEST] if os.path.exists(MANIFEST) else [])
    exclude = []
    for e in EXCLUDES:
        exclude += ["--exclude", e]
    failed = 0
    for n in todo:
        t0 = time.time()
        set_status(n, running="backup", started=now())
        try:
            repo = Repo(n, dests[n])
            repo.ensure()
            r = repo.run("backup", "--json", "--host", HUB, "--tag", f"hub={HUB}", *exclude, *paths)
            summary = {}
            for line in r.stdout.splitlines():
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                if j.get("message_type") == "summary":
                    summary = j
            repo.run("forget", "--host", HUB, *KEEP, "--prune")
            st = status()["destinations"].get(n, {})
            checked = st.get("last_check_ok", 0)
            set_status(n, running="", last_ok=now(), last_error="", last_error_at=0,
                       snapshot=summary.get("snapshot_id", "")[:8],
                       added=summary.get("data_added", 0), files=summary.get("total_files_processed", 0),
                       bytes=summary.get("total_bytes_processed", 0), seconds=round(time.time() - t0))
            log(f"backup to {n}: snapshot {summary.get('snapshot_id', '?')[:8]}, "
                f"{summary.get('total_files_processed', 0)} files, {summary.get('data_added', 0)} bytes new")
            if now() - checked > 7 * 86400:
                check(n)
        except Exception as e:      # noqa: BLE001 (any failure is reported, the next destination still runs)
            failed += 1
            set_status(n, running="", last_error=str(e)[:500], last_error_at=now())
            log(f"backup to {n} FAILED: {e}")
    notify()
    return 1 if failed else 0


def snapshots(name):
    d = destinations().get(name)
    if not d:
        raise ValueError(f"no destination {name}")
    repo = Repo(name, d)
    r = repo.run("snapshots", "--json")
    snaps = []
    for s in json.loads(r.stdout or "[]"):
        snaps.append({"id": s.get("short_id") or s["id"][:8], "time": s.get("time", "")[:19],
                      "host": s.get("hostname", ""), "tags": s.get("tags") or [],
                      "files": (s.get("summary") or {}).get("total_files_processed"),
                      "bytes": (s.get("summary") or {}).get("total_bytes_processed")})
    snaps.sort(key=lambda s: s["time"], reverse=True)
    write_atomic(os.path.join(CTL, f"snapshots-{name}.json"), json.dumps({"at": now(), "snapshots": snaps}, indent=1))
    set_status(name, snapshots=len(snaps))
    log(f"snapshots of {name}: {len(snaps)}")
    return snaps


def check(name, full=False):
    d = destinations().get(name)
    repo = Repo(name, d)
    try:
        repo.run("check", "--read-data" if full else "--read-data-subset=5%")
        set_status(name, last_check_ok=now(), last_check_error="")
        log(f"check of {name}: no errors")
        return 0
    except RuntimeError as e:
        set_status(name, last_check_error=str(e)[:500], last_check_at=now())
        log(f"check of {name} FAILED: {e}")
        return 1


def verify(name):
    d = destinations().get(name)
    try:
        how = Repo(name, d).ensure()
        set_status(name, verified=now(), verify_error="")
        log(f"destination {name}: repository {how}")
        return 0
    except Exception as e:      # noqa: BLE001
        set_status(name, verify_error=str(e)[:500], verified=0)
        log(f"destination {name} cannot be used: {e}")
        return 1


def restore(name, snap):
    """the snapshot into the volumes mounted read-write at /vol (emptied first)
    and the site directory into /site-restore (hubctl puts it in place)"""
    d = destinations().get(name)
    if not d:
        raise ValueError(f"no destination {name}")
    if not SNAP_RE.fullmatch(snap):
        raise ValueError("not a snapshot id")
    repo = Repo(name, d)
    stage = "/restore-stage"
    os.makedirs(stage, exist_ok=True)
    repo.run("restore", snap, "--target", stage)
    got = os.path.join(stage, "vol")
    if not os.path.isdir(got):
        raise RuntimeError("the snapshot has no volumes")
    for v in volumes():
        src = os.path.join(got, v)
        if not os.path.isdir(src):
            log(f"restore: the snapshot has no {v}; left as it is")
            continue
        dst = os.path.join(VOL, v)
        subprocess.run(["find", dst, "-mindepth", "1", "-delete"], check=True)
        subprocess.run(["cp", "-a", f"{src}/.", dst], check=True)
    if os.path.isdir(os.path.join(stage, "site")):
        subprocess.run(["cp", "-a", f"{stage}/site/.", "/site-restore"], check=True)
    if os.path.exists(os.path.join(stage, "meta", "manifest.json")):
        subprocess.run(["cp", "-a", f"{stage}/meta/manifest.json", os.path.join(CTL, "restored-manifest.json")], check=True)
    log(f"restored snapshot {snap} of {name}")
    return 0


# --- requests from the admin service (files in /ctl/requests)

ACTIONS = {"backup", "snapshots", "check", "verify", "restore"}


def parse_request(path):
    """the request, checked: (action, destination, snapshot) or None"""
    try:
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(r, dict):
        return None
    action, dest, snap = r.get("action"), r.get("destination", ""), r.get("snapshot", "")
    if action not in ACTIONS:
        return None
    if action == "backup" and dest == "":
        return action, "", ""
    if not isinstance(dest, str) or dest not in destinations():
        return None
    if action == "restore" and not (isinstance(snap, str) and SNAP_RE.fullmatch(snap)):
        return None
    return action, dest, snap


def request(path):
    r = parse_request(path)
    if not r:
        log(f"request {os.path.basename(path)} refused: not valid")
        return 2
    action, dest, snap = r
    if action == "backup":
        return backup([dest] if dest else None)
    if action == "snapshots":
        try:
            snapshots(dest)
            set_status(dest, snapshots_error="")
            return 0
        except Exception as e:      # noqa: BLE001
            set_status(dest, snapshots_error=str(e)[:500])
            log(f"snapshots of {dest} FAILED: {e}")
            return 1
    if action == "check":
        return check(dest)
    if action == "verify":
        return verify(dest)
    return restore(dest, snap)


# --- telling the admins

def notify():
    """mail the admins (to their hub INBOX, over LMTP) once a day while a
    destination fails or has no backup for two days"""
    dests = destinations()
    st = status()
    problems = []
    for n, d in dests.items():
        if not d.get("enabled", True):
            continue
        s = st.get("destinations", {}).get(n, {})
        last = s.get("last_ok", 0)
        if s.get("last_error"):
            problems.append(f"{n}: the last backup failed: {s['last_error']}")
        elif now() - (last or s.get("verified") or now()) > STALE:
            age = "never" if not last else f"{(now() - last) // 3600} hours ago"
            problems.append(f"{n}: no backup for two days (the last: {age})")
    sent = st.get("notified", 0)
    if not problems:
        if sent:
            st["notified"] = 0
            write_atomic(os.path.join(CTL, "status.json"), json.dumps(st, indent=1))
        return 0
    if now() - sent < 86400:
        return 0
    try:
        admins = tomllib.load(open(os.path.join(SITE, "admin.toml"), "rb")).get("admins", [])
    except (OSError, tomllib.TOMLDecodeError):
        admins = []
    admins = [a for a in admins if isinstance(a, str) and NAME_RE.fullmatch(a.replace(".", "-").replace("_", "-"))]
    if not admins:
        return 0
    m = email.message.EmailMessage()
    m["From"] = f"pod-mail backups <backup@{HUB}.invalid>"
    m["To"] = ", ".join(admins)
    m["Subject"] = f"Backups of the {HUB} hub need you"
    m["Date"] = email.utils.formatdate(localtime=True)
    m["Message-ID"] = email.utils.make_msgid("backup")
    m["Auto-Submitted"] = "auto-generated"
    m.set_content("The hub's backups have a problem:\n\n" + "\n".join(f"- {p}" for p in problems) +
                  "\n\nSee Backup in the admin pages. This is sent once a day while it lasts.\n")
    try:
        with smtplib.LMTP(os.environ.get("MAILHUB_STORE_HOST", "store"), 24, timeout=30) as s:
            s.send_message(m, to_addrs=admins)
        st = status()
        st["notified"] = now()
        write_atomic(os.path.join(CTL, "status.json"), json.dumps(st, indent=1))
        log(f"told {', '.join(admins)} about: {'; '.join(problems)}")
    except (OSError, smtplib.SMTPException) as e:
        log(f"could not tell the admins: {e}")
    return 0


def main(argv):
    if len(argv) < 2:
        raise SystemExit(__doc__)
    cmd, args = argv[1], argv[2:]
    os.makedirs(CTL, exist_ok=True)
    if cmd == "backup":
        return backup(args or None)
    if cmd == "snapshots" and len(args) == 1:
        snapshots(args[0])
        return 0
    if cmd == "check" and args:
        return check(args[0], "--full" in args)
    if cmd == "verify" and len(args) == 1:
        return verify(args[0])
    if cmd == "restore" and len(args) == 2:
        return restore(*args)
    if cmd == "request" and len(args) == 1:
        return request(args[0])
    if cmd == "request-action" and len(args) == 1:
        r = parse_request(args[0])
        print(r[0] if r else "invalid")
        return 0
    if cmd == "notify":
        return notify()
    raise SystemExit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
