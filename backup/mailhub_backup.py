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
    mailhub-backup drill [DEST...]        restore each one's newest snapshot into a scratch
                                          directory (not the hub) and check it
    mailhub-backup restore DEST SNAP      restore a snapshot into /vol and /site (both read-write)
    mailhub-backup request FILE           carry out one request from the admin service
    mailhub-backup request-action FILE    print what a request asks for (for hubctl), or "invalid"
    mailhub-backup request-prepare FILE   before a restore: a snapshot of the hub as it is
    mailhub-backup notify                 tell the admins (LMTP) about stale or failing backups
    mailhub-backup pair DEST              pair with another hub's vault (its pairing code in /secrets)
    mailhub-backup standby-check          a standby: print "restore SNAP" when its mirror has a new one
    mailhub-backup standby-restore SNAP   a standby: restore its mirror's snapshot, on hold

Pairing writes the destination's ssh key, the vault's host key and the ssh
user into /secrets (mounted read-write for it). A standby reads its mirror's
repository from the NAME-vault volume at /vaultvol (read-only).

Passwords are read from files and passed to restic as files or in its
environment; they are never logged, printed or put on a command line.

SPDX-License-Identifier: GPL-3.0-or-later
"""
import base64
import datetime
import json
import os
import re
import smtplib
import subprocess
import sys
import tempfile
import time
import tomllib
import email.message
import email.utils

VOL, SITE, SECRETS, CTL, LOCAL = "/vol", "/site", "/secrets", "/ctl", "/local"
MANIFEST = "/meta/manifest.json"
VAULTVOL = "/vaultvol"      # (a standby: the NAME-vault volume, read-only)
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
        elif kind == "vault":   # a standby reading its mirror's repository in this hub's own vault
            user = d.get("user", "")
            self.env["RESTIC_PASSWORD_FILE"] = os.path.join(VAULTVOL, "mirror", f"{user}.password")
            self.repo = os.path.join(VAULTVOL, "clients", user, "repo")
            self.opts = ["--no-lock"]
        else:   # another hub's vault (sftp)
            host, port = d.get("host", ""), str(d.get("port", ""))
            try:
                user = secret(f"backup-{name}.ssh-user")
            except OSError:
                raise ValueError("not paired with the other hub yet")
            if not re.fullmatch(r"[A-Za-z0-9.:-]{1,253}", host) or not port.isdigit() \
                    or not re.fullmatch(r"c-[a-z0-9][a-z0-9-]{0,40}", user):
                raise ValueError("the hub's address is not valid")
            key = os.path.join(SECRETS, f"backup-{name}.ssh-key")
            known = os.path.join(SECRETS, f"backup-{name}.known_hosts")
            ssh = (f"ssh -p {port} -i {key} -o IdentitiesOnly=yes -o UserKnownHostsFile={known} "
                   f"-o StrictHostKeyChecking=yes -o BatchMode=yes -o ServerAliveInterval=30 "
                   f"-o ConnectTimeout=20 {user}@{host} -s sftp")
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


def standby():
    """this hub is a standby of another (on hold, its site the other hub's)"""
    return read_json(os.path.join(SITE, "hold"), {}).get("reason") == "standby"


def backup(names=None, tags=(), forget=True):
    if standby():
        log("backup: this hub is a standby; the backups are the other hub's to make")
        return 0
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
            tagargs = ["--tag", f"hub={HUB}"] + [x for t in tags for x in ("--tag", t)]
            r = repo.run("backup", "--json", "--host", HUB, *tagargs, *exclude, *paths)
            summary = {}
            for line in r.stdout.splitlines():
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                if j.get("message_type") == "summary":
                    summary = j
            if forget:
                repo.run("forget", "--host", HUB, "--group-by", "host,tags", *KEEP, "--prune")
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


def count_messages(mail):
    """messages in the Maildirs under a mail volume (cur/ and new/ of every folder)"""
    n = 0
    for root, dirs, files in os.walk(mail):
        if os.path.basename(root) in ("cur", "new"):
            n += len(files)
            dirs[:] = []
    return n


def drill(names=None):
    """the restore drill: each destination's newest snapshot restored into a
    scratch directory (never into the hub) and checked: the mail, the site
    and the manifest are there, and its messages are counted beside the
    hub's own"""
    if standby():
        return 0
    dests = destinations()
    todo = [n for n in (names or dests) if n in dests and (names or dests[n].get("enabled", True))]
    failed = 0
    for n in todo:
        stage = "/drill-stage"
        set_status(n, running="drill", started=now())
        try:
            repo = Repo(n, dests[n])
            snaps = [x for x in json.loads(repo.run("snapshots", "--json").stdout or "[]")
                     if "before-restore" not in (x.get("tags") or [])]
            if not snaps:
                raise RuntimeError("no snapshot to try")
            last = max(snaps, key=lambda x: x.get("time", ""))
            sid = last.get("short_id") or last["id"][:8]
            os.makedirs(stage, exist_ok=True)
            subprocess.run(["find", stage, "-mindepth", "1", "-delete"], check=True)
            t0 = time.time()
            repo.run("restore", sid, "--target", stage)
            missing = [p for p in ("vol/mail", "site/users", "meta/manifest.json")
                       if not os.path.exists(os.path.join(stage, p))]
            if missing:
                raise RuntimeError(f"the snapshot {sid} has no {', '.join(missing)}")
            got = count_messages(os.path.join(stage, "vol", "mail"))
            live = count_messages(os.path.join(VOL, "mail"))
            if live and not got:
                raise RuntimeError(f"the snapshot {sid} has no messages (the hub has {live})")
            set_status(n, running="", last_drill_ok=now(), drill_snapshot=sid, drill_messages=got,
                       drill_live=live, drill_seconds=round(time.time() - t0), drill_error="")
            log(f"restore drill of {n}: snapshot {sid} restored in {round(time.time() - t0)} s, "
                f"{got} messages (the hub has {live} now)")
        except Exception as e:      # noqa: BLE001
            failed += 1
            set_status(n, running="", drill_error=str(e)[:500], drill_error_at=now())
            log(f"restore drill of {n} FAILED: {e}")
        finally:
            subprocess.run(["find", stage, "-mindepth", "1", "-delete"], check=False)
    notify()
    return 1 if failed else 0


HOLD = os.path.join(SITE, "hold")
# work the desktop would carry out, which the old hub may have done since
QUEUES = ["send", "send/active", "agent/queue", "expand/queue", "act/queue"]


def toml_str(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    return json.dumps(str(v))


def write_backup_toml(path, ds):
    keys = ("name", "kind", "enabled", "url", "bucket", "prefix", "region", "dir", "sub", "host", "port", "user", "mode")
    text = "# pod-mail backup destinations (written by mailhub-admin: Backup); their passwords\n" \
           "# and keys are in the secrets volume\n"
    for d in ds:
        text += "\n[[destination]]\n" + "".join(f"{k} = {toml_str(d[k])}\n" for k in keys if k in d)
    write_atomic(path, text)


def copy_tree(src, dst):
    os.makedirs(dst, exist_ok=True)
    subprocess.run(["cp", "-a", f"{src}/.", dst], check=True)


def empty_dir(d):
    subprocess.run(["find", d, "-mindepth", "1", "-delete"], check=True)


def restore(name, snap, repo=None, reason="restored"):
    """the snapshot into the volumes (mounted read-write at /vol) and the site
    directory (read-write at /site). The site as it was is kept in
    /ctl/before-restore-TIME/; this machine's own desktop keys and the
    backup destinations the snapshot does not have are kept; the work queued
    for the desktop is set aside; the hub is put on hold (SITE/hold) until
    an admin resumes it."""
    if repo is None:
        d = destinations().get(name)
        if not d:
            raise ValueError(f"no destination {name}")
        repo = Repo(name, d)
    if not SNAP_RE.fullmatch(snap):
        raise ValueError("not a snapshot id")
    stage = "/restore-stage"
    if os.path.isdir(stage):
        empty_dir(stage)
    os.makedirs(stage, exist_ok=True)
    set_status(name, running="restore", started=now())
    repo.run("restore", snap, "--target", stage)
    got = os.path.join(stage, "vol")
    if not os.path.isdir(got) or not os.path.isdir(os.path.join(got, "mail")):
        raise RuntimeError("the snapshot has no mail volume: not a hub's backup")
    ts = time.strftime("%Y%m%d-%H%M%S")
    keep = os.path.join(CTL, f"before-restore-{ts}")
    # what this hub has that the snapshot should not take away
    here_dests = destinations()
    here_secrets = {}
    for f in os.listdir(os.path.join(VOL, "secrets")) if os.path.isdir(os.path.join(VOL, "secrets")) else []:
        if f.startswith("backup-"):
            with open(os.path.join(VOL, "secrets", f), "rb") as fh:
                here_secrets[f] = fh.read()
    here_keys = []
    try:
        here_keys = open(os.path.join(SITE, "desktop-keys", "authorized_keys"), encoding="utf-8").read().splitlines()
    except OSError:
        pass
    # the volumes
    for v in volumes():
        src = os.path.join(got, v)
        if not os.path.isdir(src):
            log(f"restore: the snapshot has no {v}; left as it is")
            continue
        dst = os.path.join(VOL, v)
        empty_dir(dst)
        copy_tree(src, dst)
    # the site directory: the one here kept aside, the snapshot's put in
    if os.path.isdir(os.path.join(stage, "site")):
        copy_tree(SITE, os.path.join(keep, "site"))
        empty_dir(SITE)
        copy_tree(os.path.join(stage, "site"), SITE)
        # this machine's desktop keys still open the desktop
        kp = os.path.join(SITE, "desktop-keys", "authorized_keys")
        try:
            have = open(kp, encoding="utf-8").read().splitlines()
        except OSError:
            have = []
        add = [k for k in here_keys if k.strip() and not k.startswith("#") and k not in have]
        if add:
            os.makedirs(os.path.dirname(kp), exist_ok=True)
            with open(kp, "a", encoding="utf-8") as fh:
                fh.write("".join(k + "\n" for k in add))
    # backup destinations here that the snapshot does not have
    restored = destinations()
    extra = [dd for n, dd in here_dests.items() if n not in restored]
    if extra:
        write_backup_toml(os.path.join(SITE, "backup.toml"), list(restored.values()) + extra)
        for dd in extra:
            for f, data in here_secrets.items():
                if f.startswith(f"backup-{dd['name']}."):
                    p = os.path.join(VOL, "secrets", f)
                    with open(p, "wb") as fh:
                        fh.write(data)
                    os.chmod(p, 0o400)
                    os.chown(p, 0, 0)
    # the desktop's queued work, set aside
    held_dir = os.path.join(VOL, "spool", "held", ts)
    moved = 0
    for q in QUEUES:
        qd = os.path.join(VOL, "spool", q)
        if not os.path.isdir(qd):
            continue
        for f in os.listdir(qd):
            fp = os.path.join(qd, f)
            if os.path.isfile(fp):
                os.makedirs(os.path.join(held_dir, q), exist_ok=True)
                os.replace(fp, os.path.join(held_dir, q, f))
                moved += 1
    man = {}
    if os.path.exists(os.path.join(stage, "meta", "manifest.json")):
        man = read_json(os.path.join(stage, "meta", "manifest.json"), {})
        write_atomic(os.path.join(CTL, "restored-manifest.json"), json.dumps(man, indent=1))
    write_atomic(HOLD, json.dumps({"reason": reason, "at": now(), "destination": name, "snapshot": snap,
                                   "from_hub": man.get("hub", ""), "from_host": man.get("host", ""),
                                   "from_commit": man.get("pod_mail_commit", ""), "set_aside": moved,
                                   "kept": os.path.basename(keep)}, indent=1))
    empty_dir(stage)
    set_status(name, running="", restored=now(), restored_snapshot=snap)
    log(f"restored snapshot {snap} of {name}" + (f" (hub {man.get('hub')} on {man.get('host')})" if man else "")
        + f"; {moved} queued jobs set aside; the hub is on hold; the site before is in {os.path.basename(keep)}")
    return 0


def before_restore(name):
    """a snapshot of the hub as it is, tagged before-restore, if it has any mail"""
    mail = os.path.join(VOL, "mail")
    if not os.path.isdir(mail) or not any(os.scandir(mail)):
        log("before the restore: the hub has no mail; no snapshot of it")
        return 0
    log(f"before the restore: a snapshot of the hub as it is, to {name}")
    return backup([name], tags=("before-restore",), forget=False)


# --- another hub's vault: pairing

PAIR_PREFIX = "pmpair1:"


def parse_pairing(code):
    """a pairing code (from the other hub's Backup page): {host, port, token, fingerprint, mode}"""
    code = "".join(code.split())
    if not code.startswith(PAIR_PREFIX):
        raise ValueError("not a pairing code")
    try:
        j = json.loads(base64.urlsafe_b64decode(code[len(PAIR_PREFIX):] + "=" * (-len(code) % 4)))
        out = {"host": j["h"], "port": int(j["p"]), "token": j["t"], "fingerprint": j["f"], "mode": j.get("m", "space")}
    except (ValueError, KeyError, TypeError):
        raise ValueError("the pairing code is damaged")
    if not re.fullmatch(r"[A-Za-z0-9.:-]{1,253}", out["host"]) or not 0 < out["port"] < 65536 \
            or not re.fullmatch(r"[A-Za-z0-9_-]{20,100}", out["token"]) \
            or not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", out["fingerprint"]) or out["mode"] not in ("space", "mirror"):
        raise ValueError("the pairing code is damaged")
    return out


def write_secret(name, data, mode=0o400):
    p = os.path.join(SECRETS, name)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
    os.chmod(tmp, mode)
    os.chown(tmp, 0, 0)
    os.replace(tmp, p)


def pair(name):
    """this hub's key handed to the other hub's vault, with the pairing code's
    one-time token; the vault's host key checked against the code first"""
    d = destinations().get(name)
    if not d or d.get("kind") != "hub":
        raise ValueError(f"no destination {name} on another hub")
    code = parse_pairing(secret(f"backup-{name}.pairing"))
    host, port = code["host"], code["port"]
    set_status(name, running="pair", started=now())
    r = subprocess.run(["ssh-keyscan", "-T", "15", "-t", "ed25519", "-p", str(port), host],
                       capture_output=True, text=True, timeout=60)
    known = ""
    for line in r.stdout.splitlines():
        if not line or line.startswith("#"):
            continue
        f = subprocess.run(["ssh-keygen", "-lf", "-"], input=line, capture_output=True, text=True)
        if f.returncode == 0 and f.stdout.split()[1:2] == [code["fingerprint"]]:
            known = line + "\n"
    if not known:
        raise RuntimeError(f"the vault at {host}:{port} cannot be reached, or its key is not the one in the pairing code")
    with tempfile.TemporaryDirectory() as t:
        k = os.path.join(t, "key")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"pod-mail {HUB}", "-f", k], check=True)
        kh = os.path.join(t, "known_hosts")
        with open(kh, "w", encoding="utf-8") as f:
            f.write(known)
        tokf = os.path.join(t, "token")
        with open(tokf, "w", encoding="utf-8") as f:
            f.write(code["token"])
        ask = os.path.join(t, "askpass")
        with open(ask, "w", encoding="utf-8") as f:
            f.write(f"#!/bin/sh\ncat {tokf}\n")
        os.chmod(ask, 0o700)
        man = read_json(MANIFEST, {})
        req = {"name": HUB, "host": man.get("host", ""), "pubkey": open(k + ".pub", encoding="utf-8").read().strip()}
        if code["mode"] == "mirror":
            req["password"] = secret(f"backup-{name}.password")
        env = dict(os.environ, SSH_ASKPASS=ask, SSH_ASKPASS_REQUIRE="force", DISPLAY=":0")
        # (a code made a moment ago is in the vault's accounts within a second
        # or two; a refused sign-in is tried again for a little while)
        for attempt in range(5):
            r = subprocess.run(["ssh", "-T", "-p", str(port), "-o", f"UserKnownHostsFile={kh}",
                                "-o", "StrictHostKeyChecking=yes", "-o", "PubkeyAuthentication=no",
                                "-o", "PreferredAuthentications=password", "-o", "NumberOfPasswordPrompts=1",
                                "-o", "ConnectTimeout=20", f"enroll@{host}"],
                               input=json.dumps(req), capture_output=True, text=True, env=env, timeout=120)
            if "denied" not in r.stderr:
                break
            time.sleep(3)
        ans = {}
        for line in r.stdout.splitlines():
            try:
                ans = json.loads(line)
            except ValueError:
                pass
        if not ans.get("user"):
            err = ans.get("error") or ("the pairing code was refused (used, or expired)" if "denied" in r.stderr
                                       else (r.stderr.strip().splitlines() or ["no answer"])[-1])
            raise RuntimeError(err)
        write_secret(f"backup-{name}.ssh-key", open(k, encoding="utf-8").read())
        write_secret(f"backup-{name}.known_hosts", known)
        write_secret(f"backup-{name}.ssh-user", ans["user"] + "\n")
    os.remove(os.path.join(SECRETS, f"backup-{name}.pairing"))
    set_status(name, running="", paired=now(), vault_user=ans["user"], vault_mode=ans.get("mode", ""), pair_error="")
    log(f"paired {name} with the vault at {host}:{port} as {ans['user']} ({ans.get('mode')})")
    return verify(name)


# --- a standby: this hub restores each new snapshot of a mirror it keeps

def standby_client():
    s = read_json(os.path.join(CTL, "vault", "standby.json"), {})
    u = s.get("client", "") if isinstance(s, dict) else ""
    if not re.fullmatch(r"c-[a-z0-9][a-z0-9-]{0,40}", u or ""):
        return None
    if not os.path.isdir(os.path.join(VAULTVOL, "clients", u, "repo")) \
            or not os.path.exists(os.path.join(VAULTVOL, "mirror", f"{u}.password")):
        return None
    return u


def standby_repo(u):
    return Repo(f"standby-{u}", {"kind": "vault", "user": u})


def standby_check():
    u = standby_client()
    if not u:
        print("none")
        return 0
    repo = standby_repo(u)
    try:
        snaps = json.loads(repo.run("snapshots", "--json").stdout or "[]")
    except (RuntimeError, ValueError) as e:
        log(f"standby: the mirror {u} cannot be read: {e}")
        print("none")
        return 0
    snaps = [x for x in snaps if "before-restore" not in (x.get("tags") or [])]
    if not snaps:
        print("none")
        return 0
    last = max(snaps, key=lambda x: x.get("time", ""))
    sid = last.get("short_id") or last["id"][:8]
    st = read_json(os.path.join(CTL, "vault", "standby-state.json"), {})
    if st.get("client") == u and st.get("snapshot") == sid:
        print("none")
        return 0
    print(f"restore {sid}")
    return 0


def standby_restore(snap):
    u = standby_client()
    if not u:
        log("standby: no mirror to restore")
        return 1
    try:
        restore(f"standby-{u}", snap, repo=standby_repo(u), reason="standby")
    except Exception as e:      # noqa: BLE001
        log(f"standby: restoring {snap} of {u} FAILED: {e}")
        set_status(f"standby-{u}", running="", restore_error=str(e)[:500], restore_error_at=now())
        return 1
    hold = read_json(os.path.join(SITE, "hold"), {})
    write_atomic(os.path.join(SITE, "hold"), json.dumps(dict(hold, client=u), indent=1))
    write_atomic(os.path.join(CTL, "vault", "standby-state.json"),
                 json.dumps({"client": u, "snapshot": snap, "at": now()}, indent=1))
    return 0


# --- requests from the admin service (files in /ctl/requests)

ACTIONS = {"backup", "snapshots", "check", "verify", "restore", "resume", "pair", "standby", "drill"}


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
    if (action == "backup" and dest == "") or action in ("resume", "standby"):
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
    if action == "drill":
        return drill([dest])
    if action in ("resume", "standby"):
        return 0            # (hubctl does these)
    if action == "pair":
        try:
            return pair(dest)
        except Exception as e:      # noqa: BLE001
            set_status(dest, running="", pair_error=str(e)[:500])
            log(f"pairing {dest} FAILED: {e}")
            return 1
    try:
        return restore(dest, snap)
    except Exception as e:      # noqa: BLE001
        set_status(dest, running="", restore_error=str(e)[:500], restore_error_at=now())
        log(f"restore of {snap} from {dest} FAILED: {e}")
        return 1


# --- telling the admins

def notify():
    """mail the admins (to their hub INBOX, over LMTP) once a day while a
    destination fails or has no backup for two days"""
    if standby():
        return 0
    dests = destinations()
    st = status()
    problems = []
    for n, d in dests.items():
        if not d.get("enabled", True):
            continue
        s = st.get("destinations", {}).get(n, {})
        last = s.get("last_ok", 0)
        if s.get("drill_error"):
            problems.append(f"{n}: the restore drill failed: {s['drill_error']}")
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
    if cmd == "drill":
        return drill(args or None)
    if cmd == "restore" and len(args) == 2:
        return restore(*args)
    if cmd == "request" and len(args) == 1:
        return request(args[0])
    if cmd == "request-prepare" and len(args) == 1:
        r = parse_request(args[0])
        return before_restore(r[1]) if r and r[0] == "restore" else 2
    if cmd == "request-action" and len(args) == 1:
        r = parse_request(args[0])
        print(r[0] if r else "invalid")
        return 0
    if cmd == "notify":
        return notify()
    if cmd == "pair" and len(args) == 1:
        return pair(args[0])
    if cmd == "standby-check" and not args:
        return standby_check()
    if cmd == "standby-restore" and len(args) == 1 and SNAP_RE.fullmatch(args[0]):
        return standby_restore(args[0])
    raise SystemExit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
