#!/usr/bin/env python3
"""mailhub peer sync: keep each local Maildir user in step with the same
mailbox on one or more peers (other hubs, or an existing Dovecot server such
as nas3) using Dovecot's two-way dsync over the doveadm TCP protocol.

A sync for a user runs when that user's Maildir changes here (checked every
`watch_seconds`), and for every user every `interval_seconds`, which is how
changes made on a peer arrive. The first sync of a user with a peer is a full
one, so that mailboxes which already exist on both sides are merged.

Peer logins may differ from local user names (users = { kc = "kev" }). The
local side never looks the peer name up, so the mapping creates no login on
the hub. The doveadm password is read by doveadm itself from a file.

Runs in the store image, as the vmail user, next to the store (same mail
volume): podman run ... --user 5000 localhost/mailhub-store peersync
Users and peers are read at start: restart the sidecar after changing either.

Copyright (c) 2026 D. Kevin Cameron. Licensed under GPLv3; see LICENSE.
"""
import argparse
import logging
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib

log = logging.getLogger("peersync")
DEFAULT_CONFIG = "/etc/mailhub/peers.toml"
USERS_FILE = "/etc/mailhub/users"
DOVECOT_CONF = "/etc/dovecot/dovecot.conf"


def peer_config(peer, workdir):
    """A private doveadm config for one peer: the store's config plus a line
    that makes doveadm read the peer's password from its secret file. (A
    "<file" value is only read from a config file, not from -o.)"""
    path = os.path.join(workdir, f"{peer['name']}.conf")
    with open(DOVECOT_CONF) as f:
        base = f.read()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(base.rstrip("\n") + f"\n\ndoveadm_password = <{peer['password_file']}\n")
    return path


def load_users(path=USERS_FILE):
    """local user -> home, from the store's passwd-file."""
    users = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            p = line.split(":")
            if len(p) >= 6 and p[0]:
                users[p[0].lower()] = p[5] or f"/srv/mail/{p[0].lower()}"
    return users


def check(cfg, users):
    errs = []
    peers = cfg.get("peer", [])
    if not peers:
        errs.append("no [[peer]] defined")
    names = set()
    for i, p in enumerate(peers):
        n = p.get("name")
        if not n or not n.replace("-", "").replace("_", "").isalnum():
            errs.append(f"peer #{i + 1}: bad or missing name")
            continue
        if n in names:
            errs.append(f"peer {n}: duplicate name")
        names.add(n)
        if not p.get("host"):
            errs.append(f"peer {n}: host missing")
        pw = p.get("password_file")
        if not pw:
            errs.append(f"peer {n}: password_file missing")
        elif not os.path.isfile(pw):
            errs.append(f"peer {n}: password_file {pw} not found")
        elif any(c.isspace() for c in pw):
            errs.append(f"peer {n}: password_file path must not contain spaces")
        if p.get("tls", "none") not in ("none", "tls"):
            errs.append(f"peer {n}: tls must be none or tls")
        if p.get("direction", "both") not in ("both", "pull"):
            errs.append(f"peer {n}: direction must be both or pull")
        m = p.get("users")
        if m == "same":
            continue
        if not isinstance(m, dict) or not m:
            errs.append(f'peer {n}: users must be "same" or a table of local = "peer login"')
            continue
        seen = {}
        for lu, ru in m.items():
            if lu.lower() not in users:
                errs.append(f"peer {n}: local user {lu} is not in {USERS_FILE}")
            if not isinstance(ru, str) or not ru or any(c in ru for c in ":\t\n /"):
                errs.append(f"peer {n}: bad peer login for {lu}")
            elif ru in seen:
                errs.append(f"peer {n}: peer login {ru} mapped from both {seen[ru]} and {lu}")
            else:
                seen[ru] = lu
    return errs


def user_map(peer, users):
    m = peer.get("users")
    if m == "same":
        return {u: u for u in users}
    return {lu.lower(): ru for lu, ru in m.items()}


def maildir_signature(home):
    """Cheap change detector: mtimes of every folder's cur/new and index log.
    Flag changes rename files in cur/, deliveries add to new/ or cur/, and
    moves and expunges touch both; Dovecot's index log catches the rest."""
    md = os.path.join(home, "Maildir")
    sig = []
    try:
        dirs = [md] + [e.path for e in os.scandir(md) if e.is_dir() and e.name.startswith(".")]
    except FileNotFoundError:
        return ()
    for d in dirs:
        for leaf in ("cur", "new", "dovecot.index.log"):
            try:
                sig.append(os.stat(os.path.join(d, leaf)).st_mtime_ns)
            except FileNotFoundError:
                sig.append(0)
    sig.append(len(dirs))
    return tuple(sig)


class PeerWorker(threading.Thread):
    """One thread per peer; syncs users one at a time from its queue."""

    def __init__(self, peer, users, umap, cfg, stop, on_synced=None, conf=DOVECOT_CONF):
        super().__init__(name=f"peer-{peer['name']}", daemon=True)
        self.peer, self.users, self.umap, self.stop = peer, users, umap, stop
        self.on_synced = on_synced or (lambda user: None)
        self.conf = conf
        self.name_ = peer["name"]
        self.timeout = cfg.get("sync_timeout_seconds", 600)
        self.q = queue.Queue()
        self.pending = set()
        self.lock = threading.Lock()
        self.backoff = 0
        self.next_try = 0.0
        self.syncs = 0
        self.failures = 0

    def request(self, user, why):
        if user not in self.umap:
            return
        with self.lock:
            if user in self.pending:
                return
            self.pending.add(user)
        self.q.put((user, why))

    def marker(self, user):
        return os.path.join(self.users[user], f".peersync-{self.name_}")

    def dest(self):
        p = self.peer
        scheme = "tcps" if p.get("tls", "none") == "tls" else "tcp"
        return f"{scheme}:{p['host']}:{p.get('port', 12345)}"

    def sync(self, user, why):
        home = self.users[user]
        remote = self.umap[user]
        full = not os.path.exists(self.marker(user))
        # pull: make the local mailbox an exact copy of the peer's and never
        # write to the peer (doveadm backup -R). Local-only changes for that
        # user are undone at the next pull.
        pull = self.peer.get("direction", "both") == "pull"
        moved = self.marker(user) + ".moved"
        if pull and full and not os.path.exists(moved):
            # The hub's INBOX (made by any delivery or login) has its own
            # mailbox GUID and UIDs; backup would have to delete it to take
            # the peer's, and an INBOX cannot be deleted. Start the first pull
            # from an empty Maildir, keeping the old one beside it, never
            # deleting it. Done once per first pull, not on every retry.
            md = os.path.join(home, "Maildir")
            if os.path.isdir(md):
                aside = f"{md}.before-pull-{self.name_}-{time.strftime('%Y%m%d%H%M%S')}"
                os.rename(md, aside)
                log.warning("%s/%s: first pull; kept the hub's earlier mail in %s",
                            self.name_, user, aside)
            open(moved, "w").close()
        cmd = ["doveadm", "-c", self.conf,
               "-o", f"mail_home={home}",
               "-o", f"mail_path={home}/Maildir",
               "backup" if pull else "sync"]
        if pull:
            cmd.append("-R")
        if full:
            cmd.append("-f")
        cmd += ["--no-userdb-lookup", self.dest()]
        env = dict(os.environ, USER=remote)
        t0 = time.monotonic()
        try:
            r = subprocess.run(cmd, env=env, capture_output=True, text=True,
                               timeout=self.timeout)
            rc, out = r.returncode, (r.stdout + r.stderr).strip()
        except subprocess.TimeoutExpired:
            rc, out = -1, f"timed out after {self.timeout}s"
        dt = time.monotonic() - t0
        # doveadm exit 2 = sync finished but should be run again (changes raced)
        if rc in (0, 2):
            if full:
                with open(self.marker(user), "w") as f:
                    f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} full sync with "
                            f"{self.dest()} as {remote}\n")
                if os.path.exists(moved):
                    os.unlink(moved)
            self.syncs += 1
            self.on_synced(user)
            for line in out.splitlines():
                log.warning("%s/%s: %s", self.name_, user, line)
            log.info("synced %s %s %s:%s%s (%s, %.2fs)", user, "<-" if pull else "<->", self.name_, remote,
                     " [full]" if full else "", why, dt)
            if rc == 2:
                self.request(user, "rerun")
            return True
        self.failures += 1
        log.error("sync %s %s %s:%s failed rc=%s (%.2fs): %s", user, "<-" if pull else "<->", self.name_, remote,
                  rc, dt, out.splitlines()[-1] if out else "")
        if pull and not full and "can't be deleted" in out:
            # Something wrote to this user on the hub (a delivery takes a UID
            # the peer has not used), and a one-way copy cannot undo that in
            # place. Start the user over from the peer; the next attempt is a
            # first pull, which keeps the hub's Maildir aside.
            log.warning("%s/%s: written to on the hub; pulling it again from the start",
                        self.name_, user)
            os.unlink(self.marker(user))
        return False

    def run(self):
        while not self.stop.is_set():
            try:
                user, why = self.q.get(timeout=1)
            except queue.Empty:
                continue
            wait = self.next_try - time.monotonic()
            if wait > 0 and self.stop.wait(wait):
                return
            with self.lock:
                self.pending.discard(user)
            if held():
                continue
            try:
                done = self.sync(user, why)
            except Exception:
                log.exception("sync %s with %s crashed", user, self.name_)
                done = False
            if done:
                self.backoff = 0
                self.next_try = 0.0
            else:
                self.backoff = min(max(self.backoff * 2, 5), 600)
                self.next_try = time.monotonic() + self.backoff
                log.info("peer %s: retrying in %ss", self.name_, self.backoff)
                self.request(user, "retry")


# a restored hub, or a standby, is on hold: it must not push its copy to
# the peers until an admin has looked at it and resumed it
HOLD = os.environ.get("MAILHUB_HOLD", "/etc/mailhub/hold")


def held():
    return os.path.exists(HOLD)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-c", "--config", default=os.environ.get("MAILHUB_PEERS_CONFIG", DEFAULT_CONFIG))
    ap.add_argument("--check", action="store_true", help="validate the config and exit")
    ap.add_argument("--once", action="store_true", help="sync every user with every peer once, then exit")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")
    with open(a.config, "rb") as f:
        cfg = tomllib.load(f)
    users = load_users(cfg.get("users_file", USERS_FILE))
    errs = check(cfg, users)
    if errs:
        for e in errs:
            log.error("config: %s", e)
        return 2
    if a.check:
        print("config ok")
        return 0
    if os.getuid() != 5000:
        log.warning("not running as vmail (uid 5000): files written may get the wrong owner")

    stop = threading.Event()

    def on_term(*_):
        stop.set()
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    # Change baselines. A sync writes to the Maildir too; re-reading the
    # baseline after each sync keeps that from looking like a local change.
    sigs = {}
    sig_lock = threading.Lock()

    def on_synced(user):
        with sig_lock:
            sigs[user] = maildir_signature(users[user])

    workdir = tempfile.mkdtemp(prefix="peersync-")
    workers = []
    for p in cfg["peer"]:
        w = PeerWorker(p, users, user_map(p, users), cfg, stop, on_synced,
                       peer_config(p, workdir))
        log.info("peer %s at %s: %s", w.name_, w.dest(),
                 ", ".join(f"{lu}->{ru}" for lu, ru in sorted(w.umap.items())))
        workers.append(w)

    if a.once:
        ok = True
        for w in workers:
            for u in sorted(w.umap):
                ok = w.sync(u, "once") and ok
        return 0 if ok else 1

    for w in workers:
        w.start()
    watch = float(cfg.get("watch_seconds", 2))
    interval = float(cfg.get("interval_seconds", 60))
    next_full = 0.0
    was_held = False
    while not stop.is_set():
        if held():
            if not was_held:
                log.info("the hub is on hold (%s): no syncs until an admin resumes it", HOLD)
            was_held = True
            stop.wait(watch)
            continue
        if was_held:
            log.info("resumed: syncing again")
            was_held, next_full = False, 0.0
        now = time.monotonic()
        if now >= next_full:
            for w in workers:
                for u in sorted(w.umap):
                    w.request(u, "timer")
            next_full = now + interval
        for u, home in users.items():
            s = maildir_signature(home)
            with sig_lock:
                changed = u in sigs and s != sigs[u]
                sigs[u] = s
            if changed:
                for w in workers:
                    w.request(u, "local change")
        stop.wait(watch)
    log.info("stopping (%s syncs, %s failures)", sum(w.syncs for w in workers),
             sum(w.failures for w in workers))
    return 0


if __name__ == "__main__":
    sys.exit(main())
