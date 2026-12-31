#!/usr/bin/env python3
"""mailhub admin: a small web interface for mail users and outside accounts.

Runs in the store image (`admin` mode) with the site directory mounted
read-write at /etc/mailhub. It edits:

  /etc/mailhub/users              mail users (passwd-file; Dovecot rereads it)
  /etc/mailhub/accounts.d/*.toml  outside IMAP accounts, one per file; the
                                  fetcher merges them with fetch.toml and
                                  restarts itself when they change
  /var/lib/mailhub/secrets/<acct> the accounts' passwords (mode 0400, owned
                                  by the fetcher's uid), a volume shared with
                                  the fetcher read-only
  /etc/mailhub/desktop-keys/      ssh keys for the Thunderbird desktop:
                                  authorized_keys (mounted read-only into
                                  the desktop container), and removed (keys
                                  taken out here, which deploy/install.sh
                                  then does not copy in again)

Sign-in is with a mail user's own password (checked by IMAP LOGIN against
the store); only the users listed in /etc/mailhub/admin.toml (`admins =
[...]`) get in. Accounts defined in fetch.toml are shown but not edited.

A fresh hub (no admin can sign in) gets the admin "admin" with password
"admin", added to admin.toml; signed in with that password, the admin is
sent to /password before anything else once any mail account fetches,
and cannot turn fetching on until it is changed. With default_admin =
false in admin.toml, the first admin is set up in the browser instead:
while no admin can sign in (no
name in admin.toml is a mail user with a password), the server keeps a
one-time key in /etc/mailhub/setup/token and serves /setup?token=KEY,
where the first admin picks a name (one listed in admin.toml, or any name
when none is) and a password. deploy/install.sh prints that link, and the
server logs it. The key is removed once it has been used. From the command
line instead:   mailhub-admin passwd NAME   (asks, or reads it from stdin)

It speaks plain HTTP: publish it on 127.0.0.1 only (deploy/install.sh does)
and reach it through ssh -L or, later, the HTTPS front door.

Copyright (c) 2026 D. Kevin Cameron. Licensed under GPLv3; see LICENSE.
"""
import argparse
import base64
import email.parser
import email.policy
import glob
import fcntl
import getpass
import hashlib
import hmac
import html
import socket
import http.server
import imaplib
import json
import logging
import os
import re
import secrets
import ssl
import subprocess
import sys
import threading
import time
import tomllib
import urllib.parse
import urllib.request
import zoneinfo

log = logging.getLogger("mailhub-admin")
SITE = os.environ.get("MAILHUB_SITE", "/etc/mailhub")
SECRETS = os.environ.get("MAILHUB_SECRETS", "/var/lib/mailhub/secrets")
# the desktop's home (read-only), for importing Thunderbird's account settings
RELAY_HUB_HOST = "store"            # the hub's IMAP as the desktop sees it
DESKTOP_HOME = os.environ.get("MAILHUB_DESKTOP_HOME", "/var/lib/mailhub/desktop-home")
SPOOL = os.environ.get("MAILHUB_SPOOL", "/var/spool/mailhub")     # shared with the store and the desktop
AGENT_MODELS = ("opus", "sonnet", "haiku")
RULES_ENGINE = os.environ.get("MAILHUB_RULES_ENGINE", "/usr/local/bin/mailhub-rules")
RULES_SYNC_SECONDS = 10
MAX_UPLOAD = 4 * 1024 * 1024
# the documents as HTML (deploy/mdlite.py), mounted by deploy/install.sh
HELP_DIR = os.environ.get("MAILHUB_HELP_DIR", "/usr/share/doc/pod-mail/help")
# requests to the host's side of backups (deploy/hubctl.sh), and what it reports
CTL_DIR = os.environ.get("MAILHUB_CTL", "/var/lib/mailhub/ctl")
BACKUP_STALE = 2 * 86400
BACKUP_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
# Google sign-in (OAuth 2.0 for installed apps, loopback redirect, PKCE).
# The client is the admin's own (Google Cloud console, "Desktop app");
# its id is in SITE/google.toml, its secret beside the accounts' secrets.
GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_SCOPE = "https://mail.google.com/ openid email"
GOOGLE_SECRET_NAME = ".google-client-secret"     # not a valid account name
FETCHER_UID = 5001
USER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
DRAFT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,200}\Z")
ACCT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.:_\[\]-]{1,253}$")
MIN_PASSWORD = 10
# A fresh hub gets this admin (admin.toml: default_admin = false turns it off,
# leaving the one-time setup link). Signed in with it, the admin must choose
# a new password before anything else once any mail account is fetching.
DEFAULT_ADMIN, DEFAULT_PASSWORD = "admin", "admin"
MIN_RSA_BITS = 2048
KEY_TYPES = ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384",
             "ecdsa-sha2-nistp521", "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com")
KEYS_HEADER = ("# ssh keys for the pod-mail Thunderbird desktop (user tb). Managed by the\n"
               "# admin UI (Desktop keys) and deploy/install.sh, which copies in local keys.\n")
SESSION_SECONDS = 8 * 3600
# Sign-in without a password (admin.toml, both on unless set to false):
#   trust_desktop  a page opened in the Thunderbird desktop (whose way in is
#                  a desktop ssh key) is signed in as the hub's admin
#   ssh_signin     "ssh -p PORT -L 8080:admin:8080 signin@HOST" with a desktop
#                  key prints a one-time link (and keeps that tunnel open)
SIGNIN_OPTS = ("trust_desktop", "ssh_signin")
DESKTOP_HOST = os.environ.get("MAILHUB_DESKTOP_HOST", "desktop")   # its name on the hub's network
LINK_SECONDS = 300


# ---------------------------------------------------------------- site files

PAIR_PREFIX = "pmpair1:"


def parse_pairing(code):
    """a pairing code from another hub's Backup page: {host, port, token, fingerprint, mode}"""
    code = "".join((code or "").split())
    if not code.startswith(PAIR_PREFIX):
        raise ValueError("that is not a pairing code (it starts with pmpair1:)")
    try:
        j = json.loads(base64.urlsafe_b64decode(code[len(PAIR_PREFIX):] + "=" * (-len(code) % 4)))
        out = {"host": j["h"], "port": int(j["p"]), "token": j["t"], "fingerprint": j["f"], "mode": j.get("m", "space")}
    except (ValueError, KeyError, TypeError):
        raise ValueError("the pairing code is damaged: copy all of it")
    if not re.fullmatch(r"[A-Za-z0-9.:-]{1,253}", str(out["host"])) or not 0 < out["port"] < 65536 \
            or not re.fullmatch(r"[A-Za-z0-9_-]{20,100}", str(out["token"])) \
            or not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", str(out["fingerprint"])) \
            or out["mode"] not in ("space", "mirror"):
        raise ValueError("the pairing code is damaged: copy all of it")
    return out


class Site:
    """The site directory: users file, accounts.d, admin.toml, fetch.toml."""

    def __init__(self, root=SITE, secrets_dir=SECRETS):
        self.root = root
        self.users_path = os.path.join(root, "users")
        self.accounts_dir = os.path.join(root, "accounts.d")
        self.secrets = secrets_dir
        self.lockfile = os.path.join(root, ".admin.lock")
        self.setup_path = os.path.join(root, "setup", "token")
        self.default_marker = os.path.join(root, "setup", "default-admin")
        self.link_key_path = os.path.join(root, "setup", "ssh-link.key")
        self.keys_dir = os.path.join(root, "desktop-keys")
        self.keys_path = os.path.join(self.keys_dir, "authorized_keys")
        self.removed_path = os.path.join(self.keys_dir, "removed")

    # --- locking: one writer at a time (several requests, or the CLI)
    def lock(self):
        f = open(self.lockfile, "a")
        fcntl.flock(f, fcntl.LOCK_EX)
        return f

    @staticmethod
    def write_atomic(path, data, mode=0o644, uid=None):
        tmp = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        try:
            os.write(fd, data.encode() if isinstance(data, str) else data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, mode)
        if uid is not None:
            os.chown(tmp, uid, uid)
        os.replace(tmp, path)

    # --- admin.toml
    def admin_cfg(self):
        try:
            with open(os.path.join(self.root, "admin.toml"), "rb") as f:
                return tomllib.load(f)
        except FileNotFoundError:
            return {}

    def fetch_cfg(self):
        try:
            with open(os.path.join(self.root, "fetch.toml"), "rb") as f:
                return tomllib.load(f)
        except FileNotFoundError:
            return {}

    # --- users
    def user_lines(self):
        try:
            with open(self.users_path, encoding="utf-8") as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def write_users(self, lines):
        """Dovecot rereads the passwd-file when its mtime (whole seconds) or
        size changes, checking at most about once a second. A new password
        has the same length as the old, so make sure the mtime moves to a new
        second, and return once Dovecot will have seen it."""
        try:
            old = int(os.stat(self.users_path).st_mtime)
            while int(time.time()) <= old:
                time.sleep(0.05)
        except FileNotFoundError:
            pass
        self.write_atomic(self.users_path, "\n".join(lines) + ("\n" if lines else ""))
        time.sleep(1.2)

    def users(self):
        return [ln.split(":", 1)[0] for ln in self.user_lines()
                if ln.strip() and not ln.lstrip().startswith("#")]

    def set_password(self, name, hashed):
        if not USER_RE.match(name):
            raise ValueError("user names: lower-case letters, digits, . _ - (up to 64)")
        with self.lock():
            lines, found = [], False
            for ln in self.user_lines():
                if ln.split(":", 1)[0] == name and not ln.lstrip().startswith("#"):
                    f = ln.split(":")
                    f[1] = hashed
                    ln, found = ":".join(f), True
                lines.append(ln)
            if not found:
                lines.append(f"{name}:{hashed}:5000:5000::/srv/mail/{name}::")
            self.write_users(lines)
        return not found

    def delete_user(self, name):
        with self.lock():
            lines = self.user_lines()
            keep = [ln for ln in lines if ln.split(":", 1)[0] != name or ln.lstrip().startswith("#")]
            if len(keep) == len(lines):
                raise ValueError(f"no user {name}")
            self.write_users(keep)

    # --- accounts
    def accounts(self):
        """[(account dict, source)]: source is 'fetch.toml' or the accounts.d file."""
        out = [(a, "fetch.toml") for a in self.fetch_cfg().get("account", [])]
        try:
            names = sorted(n for n in os.listdir(self.accounts_dir) if n.endswith(".toml"))
        except FileNotFoundError:
            names = []
        for n in names:
            try:
                with open(os.path.join(self.accounts_dir, n), "rb") as f:
                    for a in tomllib.load(f).get("account", []):
                        out.append((a, n))
            except (OSError, tomllib.TOMLDecodeError) as e:
                out.append(({"name": n[:-5], "error": str(e)}, n))
        return out

    def account(self, name):
        for a, src in self.accounts():
            if a.get("name") == name:
                return a, src
        return None, None

    def secret_path(self, name):
        return os.path.join(self.secrets, name)

    def google_cfg(self):
        """{client_id, auth_uri, token_uri, client_secret} or {} if not set up."""
        try:
            with open(os.path.join(self.root, "google.toml"), "rb") as f:
                cfg = tomllib.load(f)
        except (FileNotFoundError, tomllib.TOMLDecodeError):
            return {}
        if not cfg.get("client_id"):
            return {}
        try:
            with open(self.secret_path(GOOGLE_SECRET_NAME), encoding="utf-8") as f:
                cfg["client_secret"] = f.read().strip()
        except FileNotFoundError:
            cfg["client_secret"] = ""
        cfg.setdefault("auth_uri", GOOGLE_AUTH_URI)
        cfg.setdefault("token_uri", GOOGLE_TOKEN_URI)
        return cfg

    # --- backup.toml: the backup destinations (their secrets in the secrets volume,
    # readable only by the backup container, uid 0)
    def hold(self):
        """SITE/hold, as a dict, while the hub is on hold"""
        try:
            with open(os.path.join(self.root, "hold"), encoding="utf-8") as f:
                h = json.load(f)
            return h if isinstance(h, dict) else {"reason": "hold"}
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return {"reason": "hold"}

    def fresh(self):
        """a new hub nobody has chosen what to do with yet (the first page offers it)"""
        if os.path.exists(os.path.join(self.root, "setup", "started")):
            return False
        if self.accounts() or self.backup_destinations():
            return False
        return set(self.users()) <= set(self.admin_cfg().get("admins", [])) | {DEFAULT_ADMIN}

    def mark_started(self):
        os.makedirs(os.path.join(self.root, "setup"), mode=0o700, exist_ok=True)
        self.write_atomic(os.path.join(self.root, "setup", "started"), time.strftime("%Y-%m-%dT%H:%M:%SZ\n", time.gmtime()))

    def backup_destinations(self):
        try:
            with open(os.path.join(self.root, "backup.toml"), "rb") as f:
                ds = tomllib.load(f).get("destination", [])
        except (FileNotFoundError, tomllib.TOMLDecodeError):
            return []
        return [d for d in ds if isinstance(d, dict) and BACKUP_NAME_RE.fullmatch(str(d.get("name", "")))]

    @staticmethod
    def backup_where(d):
        if d.get("kind") == "s3":
            return f"{d.get('url', '')}/{d.get('bucket', '')}" + (f"/{d['prefix']}" if d.get("prefix") else "")
        if d.get("kind") == "local":
            return f"{d.get('dir', '')}/{d.get('sub', '')}"
        return f"hub {d.get('host', '')}:{d.get('port', '')}"

    def write_backup_toml(self, ds):
        keys = ("name", "kind", "enabled", "url", "bucket", "prefix", "region", "dir", "sub", "host", "port", "user", "mode")
        text = ("# pod-mail backup destinations (written by mailhub-admin: Backup); their passwords\n"
                "# and keys are in the secrets volume\n")
        for d in ds:
            text += "\n[[destination]]\n" + "".join(f"{k} = {toml_value(d[k])}\n" for k in keys if k in d)
        self.write_atomic(os.path.join(self.root, "backup.toml"), text)

    def write_backup_secret(self, name, what, value):
        os.makedirs(self.secrets, exist_ok=True)
        self.write_atomic(self.secret_path(f"backup-{name}.{what}"), value, mode=0o400, uid=0)

    def save_backup_destination(self, f, password):
        name = f.get("name", "").strip().lower()
        kind = f.get("kind", "")
        if not BACKUP_NAME_RE.fullmatch(name):
            raise ValueError("a destination's name: lower-case letters, digits and -, up to 32")
        if any(d["name"] == name for d in self.backup_destinations()):
            raise ValueError(f"there is a destination {name} already")
        d = {"name": name, "kind": kind, "enabled": True}
        put = {"password": password}
        if kind == "s3":
            url = f.get("url", "").strip().rstrip("/")
            if not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?", url):
                raise ValueError("the endpoint is an https:// address, without a path")
            bucket = f.get("bucket", "").strip()
            if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,62}", bucket):
                raise ValueError("a bucket's name: lower-case letters, digits, . and -")
            prefix = f.get("prefix", "").strip().strip("/")
            if prefix and not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", prefix):
                raise ValueError("the folder: letters, digits, . _ / -")
            key_id, secret = f.get("key_id", "").strip(), f.get("secret", "").strip()
            if not re.fullmatch(r"[A-Za-z0-9+/=_-]{8,128}", key_id) or not secret or len(secret) > 256 \
                    or re.search(r"\s", secret):
                raise ValueError("the access key ID and secret are needed")
            d.update(url=url, bucket=bucket)
            if prefix:
                d["prefix"] = prefix
            put.update({"s3-key-id": key_id, "s3-secret": secret})
            ca = f.get("ca", "").strip()
            if ca:
                if not re.fullmatch(r"(-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----\s*)+", ca):
                    raise ValueError("the CA certificate: PEM, -----BEGIN CERTIFICATE----- ...")
                put["ca.pem"] = ca + "\n"
        elif kind == "hub":
            code = parse_pairing(f.get("code", ""))
            d.update(host=code["host"], port=code["port"], mode=code["mode"])
            put["pairing"] = "".join(f.get("code", "").split()) + "\n"
        elif kind == "local":
            allowed = [x for x in os.environ.get("MAILHUB_BACKUP_DIRS", "").split(":") if x]
            if f.get("dir") not in allowed:
                raise ValueError("not a directory backups may use")
            sub = f.get("sub", "").strip()
            if not BACKUP_NAME_RE.fullmatch(sub):
                raise ValueError("the directory's name: lower-case letters, digits and -")
            d.update(dir=f["dir"], sub=sub)
        else:
            raise ValueError("not a kind of destination")
        with self.lock():
            for what, value in put.items():
                self.write_backup_secret(name, what, value)
            self.write_backup_toml(self.backup_destinations() + [d])
        return d

    # --- the vault: other hubs' backups kept here (the NAME-vault container)
    @staticmethod
    def vault_address():
        v = os.environ.get("MAILHUB_VAULT", "")
        return v if re.fullmatch(r"[A-Za-z0-9.:-]{1,253}:\d{1,5}", v) else ""

    @staticmethod
    def vault_status():
        try:
            with open(os.path.join(CTL_DIR, "vault", "status.json"), encoding="utf-8") as f:
                st = json.load(f)
            return st if isinstance(st, dict) else {}
        except (OSError, ValueError):
            return {}

    def make_pairing_code(self, mode, for_user="", standby=False):
        """a one-time pairing code (an hour), for another hub's Backup → Another hub"""
        addr = self.vault_address()
        fp = self.vault_status().get("fingerprint", "")
        if not addr:
            raise ValueError("this hub has no vault")
        if not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", fp):
            raise ValueError("the vault is not running yet; try again in a minute")
        if mode not in ("space", "mirror") or (for_user and not re.fullmatch(r"c-[a-z0-9][a-z0-9-]{0,40}", for_user)):
            raise ValueError("not a kind of pairing")
        tok = secrets.token_urlsafe(24)
        exp = int(time.time()) + 3600
        t = {"token": tok, "mode": mode, "expires": exp, "for": for_user, "standby": bool(standby)}
        d = os.path.join(CTL_DIR, "vault")
        os.makedirs(d, mode=0o700, exist_ok=True)
        self.write_atomic(os.path.join(d, "token.json"), json.dumps(t), mode=0o600)
        host, port = addr.rsplit(":", 1)
        j = json.dumps({"h": host, "p": int(port), "t": tok, "f": fp, "m": mode}, separators=(",", ":"))
        return PAIR_PREFIX + base64.urlsafe_b64encode(j.encode()).decode().rstrip("="), exp

    @staticmethod
    def standby_of():
        try:
            with open(os.path.join(CTL_DIR, "vault", "standby.json"), encoding="utf-8") as f:
                u = json.load(f).get("client", "")
            return u if re.fullmatch(r"c-[a-z0-9][a-z0-9-]{0,40}", u or "") else ""
        except (OSError, ValueError, AttributeError):
            return ""

    def set_standby(self, user):
        d = os.path.join(CTL_DIR, "vault")
        os.makedirs(d, mode=0o700, exist_ok=True)
        self.write_atomic(os.path.join(d, "standby.json"), json.dumps({"client": user} if user else {}))

    def toggle_backup_destination(self, name):
        with self.lock():
            ds = self.backup_destinations()
            for d in ds:
                if d["name"] == name:
                    d["enabled"] = not d.get("enabled", True)
                    on = d["enabled"]
            self.write_backup_toml(ds)
        return on

    def remove_backup_destination(self, name):
        with self.lock():
            self.write_backup_toml([d for d in self.backup_destinations() if d["name"] != name])
            for p in glob.glob(self.secret_path(f"backup-{name}.*")):
                os.unlink(p)
        try:
            os.unlink(os.path.join(CTL_DIR, f"snapshots-{name}.json"))
        except OSError:
            pass

    def save_google(self, client_id, secret=None):
        path = os.path.join(self.root, "google.toml")
        keep = {}
        try:
            with open(path, "rb") as f:
                keep = {k: v for k, v in tomllib.load(f).items() if k in ("auth_uri", "token_uri")}
        except (FileNotFoundError, tomllib.TOMLDecodeError):
            pass
        text = ("# Google sign-in: your OAuth client (written by mailhub-admin); its secret is\n"
                "# kept with the accounts' secrets\n" + f"client_id = {toml_value(client_id)}\n" +
                "".join(f"{k} = {toml_value(v)}\n" for k, v in keep.items()))
        with self.lock():
            if secret:
                os.makedirs(self.secrets, exist_ok=True)
                os.chown(self.secrets, FETCHER_UID, FETCHER_UID)
                os.chmod(self.secrets, 0o700)
                self.write_atomic(self.secret_path(GOOGLE_SECRET_NAME), secret, mode=0o400, uid=FETCHER_UID)
            self.write_atomic(path, text)

    # --- the Thunderbird relay (applied by the desktop: mailhub-relay-apply)
    def relay_path(self):
        return os.path.join(self.root, "relay", "relay.toml")

    def relays(self):
        try:
            with open(self.relay_path(), "rb") as f:
                return [r for r in tomllib.load(f).get("relay", []) if isinstance(r, dict)]
        except (FileNotFoundError, tomllib.TOMLDecodeError):
            return []

    def save_relays(self, relays):
        text = ("# The desktop's Thunderbird copies new mail from these accounts into the hub\n"
                "# (written by mailhub-admin: Accounts, Thunderbird relay)\n")
        for r in relays:
            text += ("\n[[relay]]\n" + "".join(f"{k} = {toml_value(r[k])}\n"
                                                for k in ("profile", "server", "label", "deliver")))
        os.makedirs(os.path.dirname(self.relay_path()), exist_ok=True)
        with self.lock():
            self.write_atomic(self.relay_path(), text)

    # --- the mail agent (store: mailhub-rules; desktop: mailhub-agent)
    def agent_dir(self):
        return os.path.join(self.root, "agent")

    def agent_cfg(self, user):
        try:
            with open(os.path.join(self.agent_dir(), f"{user}.json"), encoding="utf-8") as f:
                c = json.load(f)
            return c if isinstance(c, dict) else None
        except (FileNotFoundError, ValueError):
            return None

    def save_agent_cfg(self, user, cfg):
        os.makedirs(self.agent_dir(), exist_ok=True)
        os.chmod(self.agent_dir(), 0o755)
        with self.lock():
            self.write_atomic(os.path.join(self.agent_dir(), f"{user}.json"),
                              json.dumps(cfg, indent=1, ensure_ascii=False) + "\n")

    def agent_jobs(self, user):
        """The user's job register (the agent's, with Track job offers): a list of jobs."""
        try:
            with open(os.path.join(self.agent_dir(), f"{user}.jobs.json"), encoding="utf-8") as f:
                j = json.load(f).get("jobs", [])
            return j if isinstance(j, list) else []
        except (OSError, ValueError, AttributeError):
            return []

    def agent_rules(self, user):
        try:
            with open(os.path.join(self.rules_dir(), f"{user}.agent.json"), encoding="utf-8") as f:
                r = json.load(f).get("rules", [])
            return r if isinstance(r, list) else []
        except (FileNotFoundError, ValueError, AttributeError):
            return []

    def save_agent_rules(self, user, rules):
        with self.lock():
            self.write_atomic(os.path.join(self.rules_dir(), f"{user}.agent.json"),
                              json.dumps({"rules": rules}, indent=1, ensure_ascii=False) + "\n")

    def rules_log(self, user, line):
        with open(os.path.join(self.rules_dir(), f"{user}.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + line + "\n")

    # --- the users' Thunderbird filters (run by the store: mailhub-rules)
    def rules_dir(self):
        return os.path.join(self.root, "rules")

    def rules_path(self, user):
        return os.path.join(self.rules_dir(), f"{user}.dat")

    def rules_sources(self):
        """{user: {"kind": "desktop", "profile", "server", "label"} or {"kind": "upload", "name"}}"""
        try:
            with open(os.path.join(self.rules_dir(), "sources.toml"), "rb") as f:
                src = tomllib.load(f).get("source", {})
        except (FileNotFoundError, tomllib.TOMLDecodeError):
            return {}
        return {u: v for u, v in src.items() if isinstance(v, dict)}

    def save_rules_source(self, user, source):
        """source None: the user's filters are removed."""
        with self.lock():
            srcs = self.rules_sources()
            if source is None:
                srcs.pop(user, None)
                try:
                    os.unlink(self.rules_path(user))
                except FileNotFoundError:
                    pass
            else:
                srcs[user] = source
            text = "# The users' filters (written by mailhub-admin: Rules)\n"
            for u in sorted(srcs):
                text += f"\n[source.{toml_value(u)}]\n" + "".join(
                    f"{k} = {toml_value(v)}\n" for k, v in srcs[u].items() if isinstance(v, (str, int)))
            os.makedirs(self.rules_dir(), exist_ok=True)
            os.chmod(self.rules_dir(), 0o755)
            self.write_atomic(os.path.join(self.rules_dir(), "sources.toml"), text)

    def write_rules(self, user, data):
        """The user's msgFilterRules.dat, if it changed. True if written."""
        path = self.rules_path(user)
        try:
            with open(path, "rb") as f:
                if f.read() == data:
                    return False
        except FileNotFoundError:
            pass
        os.makedirs(self.rules_dir(), exist_ok=True)
        self.write_atomic(path, data)
        return True

    def remove_google(self):
        with self.lock():
            for path in (os.path.join(self.root, "google.toml"), self.secret_path(GOOGLE_SECRET_NAME)):
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass

    def save_account(self, acct, password=None):
        name = acct["name"]
        with self.lock():
            if password:
                os.makedirs(self.secrets, exist_ok=True)
                os.chown(self.secrets, FETCHER_UID, FETCHER_UID)
                os.chmod(self.secrets, 0o700)
                self.write_atomic(self.secret_path(name), password, mode=0o400, uid=FETCHER_UID)
            os.makedirs(self.accounts_dir, exist_ok=True)
            os.chmod(self.accounts_dir, 0o755)
            self.write_atomic(os.path.join(self.accounts_dir, f"{name}.toml"),
                              "# written by mailhub-admin\n" + toml_account(acct))

    def delete_account(self, name):
        with self.lock():
            os.unlink(os.path.join(self.accounts_dir, f"{name}.toml"))
            try:
                os.unlink(self.secret_path(name))
            except FileNotFoundError:
                pass

    # --- first admin (setup)
    def setup_needed(self):
        """True while no admin can sign in: no name in admin.toml is a mail user."""
        admins = {a.lower() for a in self.admin_cfg().get("admins", [])}
        return not (admins & set(self.users()))

    def make_default_admin(self):
        """On a hub where no admin can sign in, add the default admin (a mail
        user, listed in admin.toml) with the default password. Returns True
        if it was made."""
        if not self.setup_needed() or self.admin_cfg().get("default_admin", True) is False:
            return False
        if DEFAULT_ADMIN in self.users():
            return False                # a user of that name keeps its password
        # (at start-up, before the server takes requests)
        self.add_admin(DEFAULT_ADMIN)
        self.set_password(DEFAULT_ADMIN, hash_password(DEFAULT_PASSWORD))
        os.makedirs(os.path.dirname(self.default_marker), mode=0o700, exist_ok=True)
        self.write_atomic(self.default_marker, "admin / admin: change it\n", mode=0o600)
        return True

    def default_admin_waiting(self):
        return os.path.exists(self.default_marker)

    def password_changed(self, name):
        if name == DEFAULT_ADMIN:
            try:
                os.unlink(self.default_marker)
            except FileNotFoundError:
                pass

    def active_accounts(self):
        return [a.get("name") for a, _ in self.accounts()
                if a.get("enabled", True) and not a.get("error")]

    def setup_token(self, create=True):
        try:
            with open(self.setup_path, encoding="ascii") as f:
                tok = f.read().strip()
            if tok:
                return tok
        except FileNotFoundError:
            pass
        if not create:
            return None
        tok = secrets.token_urlsafe(24)
        os.makedirs(os.path.dirname(self.setup_path), mode=0o700, exist_ok=True)
        self.write_atomic(self.setup_path, tok + "\n", mode=0o600)
        return tok

    def drop_setup_token(self):
        try:
            os.unlink(self.setup_path)
        except FileNotFoundError:
            pass

    # --- sign-in by desktop key (admin.toml: trust_desktop, ssh_signin)
    def signin_opts(self):
        cfg = self.admin_cfg()
        return {k: cfg.get(k, True) is not False for k in SIGNIN_OPTS}

    def set_admin_option(self, key, value):
        """Set a top-level key = value in admin.toml, keeping the rest of the file."""
        path = os.path.join(self.root, "admin.toml")
        line = f"{key} = {toml_value(value)}"
        text = "".join(self._lines_keep(path))
        new, n = re.subn(rf"(?m)^{re.escape(key)}\s*=.*$", line, text, count=1)
        if not n:
            new = line + "\n" + text        # the top of the file is always top-level
        tomllib.loads(new)
        self.write_atomic(path, new)

    def link_key(self, create=True):
        """The key that signs the one-time sign-in links made over ssh by the
        desktop's signin login (mode 600: the desktop's root reads it; its tb
        does not)."""
        try:
            with open(self.link_key_path, encoding="ascii") as f:
                k = f.read().strip()
            if k:
                return k
        except FileNotFoundError:
            pass
        if not create:
            return None
        k = secrets.token_hex(32)
        os.makedirs(os.path.dirname(self.link_key_path), mode=0o700, exist_ok=True)
        self.write_atomic(self.link_key_path, k + "\n", mode=0o600)
        return k

    def drop_link_key(self):
        try:
            os.unlink(self.link_key_path)
        except FileNotFoundError:
            pass

    def sync_link_key(self):
        if self.signin_opts()["ssh_signin"]:
            self.link_key()
        else:
            self.drop_link_key()

    def key_admin(self):
        """The admin a desktop or ssh-key sign-in becomes: the first one listed
        in admin.toml that is a mail user."""
        users = set(self.users())
        return next((a for a in (x.lower() for x in self.admin_cfg().get("admins", [])) if a in users), None)

    def add_admin(self, name):
        """Add name to the admins list in admin.toml (its one-line admins = [...],
        or a new line)."""
        path = os.path.join(self.root, "admin.toml")
        admins = [a.lower() for a in self.admin_cfg().get("admins", [])]
        if name in admins:
            return
        admins.append(name)
        line = "admins = [" + ", ".join(json.dumps(a) for a in admins) + "]"
        text = "".join(self._lines_keep(path))
        new, n = re.subn(r"(?m)^admins\s*=\s*\[[^\]\n]*\]\s*$", line, text, count=1)
        if not n:
            if re.search(r"(?m)^admins\s*=", text):
                raise ValueError("admin.toml has an admins list over several lines: add the name there")
            new = line + "\n" + text
        tomllib.loads(new)          # still valid
        self.write_atomic(path, new)

    @staticmethod
    def _lines_keep(path):
        try:
            with open(path, encoding="utf-8") as f:
                return f.readlines()
        except FileNotFoundError:
            return []

    # --- desktop keys
    @staticmethod
    def _lines(path):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def desktop_keys(self):
        """[(type, blob, comment)] in file order; lines that do not parse are skipped."""
        out = []
        for ln in self._lines(self.keys_path):
            if ln.strip() and not ln.lstrip().startswith("#"):
                try:
                    out.append(parse_key(ln))
                except ValueError:
                    pass
        return out

    def _write_keys(self, keys, removed):
        os.makedirs(self.keys_dir, mode=0o755, exist_ok=True)
        body = KEYS_HEADER + "".join(f"{t} {b} {c}".rstrip() + "\n" for t, b, c in keys)
        self.write_atomic(self.keys_path, body)
        self.write_atomic(self.removed_path, "".join(b + "\n" for b in sorted(removed)))

    def add_keys(self, text):
        """Add the keys in text (one per line). Returns ([added], [already there]);
        raises ValueError naming the first bad line, adding nothing."""
        new = []
        for n, ln in enumerate(text.splitlines(), 1):
            if ln.strip() and not ln.lstrip().startswith("#"):
                try:
                    new.append(parse_key(ln))
                except ValueError as e:
                    raise ValueError(f"line {n}: {e}") from None
        if not new:
            raise ValueError("paste one or more public keys (the contents of a .pub file)")
        with self.lock():
            keys = self.desktop_keys()
            removed = {b.strip() for b in self._lines(self.removed_path) if b.strip()}
            have = {b for _, b, _ in keys}
            added, dupes = [], []
            for k in new:
                (dupes if k[1] in have else added).append(k)
                if k[1] not in have:
                    keys.append(k)
                    have.add(k[1])
                removed.discard(k[1])
            self._write_keys(keys, removed)
        return added, dupes

    def delete_key(self, fp):
        with self.lock():
            keys = self.desktop_keys()
            gone = [k for k in keys if fingerprint(k[1]) == fp]
            if not gone:
                raise ValueError("no such key")
            removed = {b.strip() for b in self._lines(self.removed_path) if b.strip()}
            removed.update(k[1] for k in gone)
            self._write_keys([k for k in keys if k not in gone], removed)
        return gone[0]


# ---------------------------------------------------------------- ssh keys

def parse_key(line):
    """One public key line, 'type base64 [comment]' -> (type, base64, comment).
    Key options (from=, command=...) are refused: a desktop key is a plain key."""
    s = line.strip()
    if "PRIVATE KEY" in s:
        raise ValueError("that is a private key: paste the .pub file instead, and keep the private key to yourself")
    parts = s.split(None, 2)
    if len(parts) < 2 or parts[0] not in KEY_TYPES:
        raise ValueError("not a public key: expected 'ssh-ed25519 AAAA... comment' (no options in front)")
    kt, b64 = parts[0], parts[1]
    try:
        raw = base64.b64decode(b64, validate=True)
    except ValueError:
        raise ValueError("the key data is not valid base64") from None

    def field(off):
        if off + 4 > len(raw):
            raise ValueError("the key data is cut short")
        n = int.from_bytes(raw[off:off + 4], "big")
        if off + 4 + n > len(raw):
            raise ValueError("the key data is cut short")
        return raw[off + 4:off + 4 + n], off + 4 + n

    name, off = field(0)
    if name.decode("ascii", "replace") != kt:
        raise ValueError(f"the key data is not a {kt} key")
    if kt == "ssh-rsa":
        _, off = field(off)           # e
        n, off = field(off)
        bits = int.from_bytes(n, "big").bit_length()
        if bits < MIN_RSA_BITS:
            raise ValueError(f"RSA key of {bits} bits: at least {MIN_RSA_BITS} needed (ed25519 is better)")
    comment = "".join(ch for ch in (parts[2] if len(parts) > 2 else "") if ch.isprintable()).strip()[:200]
    return kt, b64, comment


def fingerprint(b64):
    digest = hashlib.sha256(base64.b64decode(b64)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def _link_sig(key, payload):
    mac = hmac.new(key.encode(), b"mailhub-signin\0" + payload.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


def make_link_token(key, fp, now=None, seconds=LINK_SECONDS):
    """NONCE.EXPIRY.FINGERPRINT.SIG, all URL-safe (desktop/signin.py makes the same)."""
    fpb = fp.removeprefix("SHA256:").replace("+", "-").replace("/", "_")
    payload = f"{secrets.token_urlsafe(16)}.{int((now or time.time()) + seconds)}.{fpb}"
    return payload + "." + _link_sig(key, payload)


def check_link_token(key, tok, now=None):
    """-> (nonce, expiry, fingerprint); ValueError if it is not one of ours or is out of date."""
    parts = tok.split(".")
    if len(parts) != 4 or not key:
        raise ValueError("not a sign-in link")
    nonce, exp, fpb, sig = parts
    if not hmac.compare_digest(sig, _link_sig(key, f"{nonce}.{exp}.{fpb}")):
        raise ValueError("not a sign-in link")
    if not exp.isdigit() or int(exp) < (now or time.time()):
        raise ValueError("this sign-in link has expired: make a new one")
    return nonce, int(exp), "SHA256:" + fpb.replace("-", "+").replace("_", "/")


def toml_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return json.dumps(v)          # a JSON string is a valid TOML basic string
    if isinstance(v, list):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    raise TypeError(type(v))


ACCOUNT_KEYS = ("name", "enabled", "host", "port", "tls", "tls_verify", "username", "auth",
                "password_file", "folders", "deliver", "after", "initial", "idle", "poll_seconds")


def toml_account(a):
    return "[[account]]\n" + "".join(f"{k} = {toml_value(a[k])}\n" for k in ACCOUNT_KEYS if k in a)


# ---------------------------------------------------------------- passwords + IMAP

def hash_password(pw):
    if "\n" in pw or "\r" in pw:
        raise ValueError("a password cannot hold a line break")
    r = subprocess.run(["doveadm", "pw", "-s", "SHA512-CRYPT"], input=f"{pw}\n{pw}\n",
                       capture_output=True, text=True, timeout=30)
    out = r.stdout.strip()
    if r.returncode != 0 or not out.startswith("{SHA512-CRYPT}$6$"):
        raise RuntimeError("doveadm pw failed: " + r.stderr.strip())
    return out


class GoogleAuthError(Exception):
    pass


def google_token_request(cfg, fields, timeout=20):
    """POST to Google's token endpoint; the JSON reply. GoogleAuthError on refusal."""
    body = urllib.parse.urlencode(dict(fields, client_id=cfg["client_id"],
                                       client_secret=cfg.get("client_secret", ""))).encode()
    req = urllib.request.Request(cfg.get("token_uri", GOOGLE_TOKEN_URI), body,
                                 {"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read())
            raise GoogleAuthError(f"{err.get('error', e.code)}: {err.get('error_description', '')}".rstrip(": "))
        except ValueError:
            raise GoogleAuthError(f"token endpoint said {e.code}")


def google_access_token(cfg, refresh_token):
    return google_token_request(cfg, {"grant_type": "refresh_token", "refresh_token": refresh_token})["access_token"]


def jwt_claims(token):
    """The claims of a JWT received straight from Google over TLS (not verified)."""
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}


def xoauth2(user, access_token):
    return f"user={user}\x01auth=Bearer {access_token}\x01\x01".encode()


def imap_login(host, port, user, pw, tls="none", verify=True, list_folders=False, timeout=15, oauth_token=None):
    """Log in (with a password, or XOAUTH2 with oauth_token); return the
    folder names when asked. Raises on failure."""
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    if tls == "ssl":
        m = imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=timeout)
    else:
        m = imaplib.IMAP4(host, port, timeout=timeout)
        if tls == "starttls":
            m.starttls(ssl_context=ctx)
    try:
        if oauth_token:
            m.authenticate("XOAUTH2", lambda _: xoauth2(user, oauth_token))
        else:
            m.login(user, pw)
        folders = []
        if list_folders:
            typ, data = m.list()
            for d in data or []:
                if isinstance(d, bytes):
                    mt = re.match(rb'\((?P<f>[^)]*)\) (?P<d>"[^"]*"|NIL) (?P<n>.+)$', d)
                    if mt:
                        n = mt.group("n").decode("utf-8", "replace")
                        folders.append(n[1:-1] if n.startswith('"') else n)
        return folders
    finally:
        try:
            m.logout()
        except Exception:
            pass


def is_gmail(host):
    return bool(re.search(r"(^|\.)(gmail|googlemail)\.com$", str(host or "").lower()))


# ---------------------------------------------------------------- web

# One Show/Hide button per form with password fields; it switches them all.
# Served as a file, so the page's script policy stays 'self' only.
SHOW_JS = """document.querySelectorAll("form").forEach(function (form) {
  var pws = form.querySelectorAll("input[type=password]");
  if (!pws.length) return;
  var b = document.createElement("button");
  b.type = "button"; b.className = "pwtoggle"; b.textContent = "Show";
  b.setAttribute("aria-pressed", "false");
  b.title = "Show or hide the password";
  b.addEventListener("click", function () {
    var show = b.getAttribute("aria-pressed") !== "true";
    pws.forEach(function (i) { i.type = show ? "text" : "password"; });
    b.setAttribute("aria-pressed", show ? "true" : "false");
    b.textContent = show ? "Hide" : "Show";
  });
  pws[0].insertAdjacentElement("afterend", b);
});
// The account form shows the fields and buttons for the Authentication chosen.
document.querySelectorAll("select[name=auth]").forEach(function (sel) {
  var form = sel.form;
  sel.addEventListener("change", function () {
    form.querySelectorAll("[data-auth]").forEach(function (el) {
      el.hidden = el.getAttribute("data-auth") !== sel.value;
    });
    if (sel.value === "google")
      form.querySelectorAll("input[name=password]").forEach(function (i) { i.value = ""; });
  });
});
"""

CSS = """
.hint{margin:.1em 0 .6em 11em;font-size:.9em} .hint:not(.muted){background:#fff7d6;padding:.4em .6em;border-radius:4px}
.pwtoggle{margin-left:.4em;padding:.15em .6em;font-size:.85em}
[hidden]{display:none!important}
body{font:15px/1.45 system-ui,sans-serif;margin:0;background:#f6f7f9;color:#1d2330}
header{background:#1d2330;color:#fff;padding:.6em 1.2em;display:flex;gap:1.5em;align-items:center}
header a{color:#cfe0ff;text-decoration:none} header a.on{color:#fff;font-weight:600}
header form{margin-left:auto} main{max-width:62em;margin:1.2em auto;padding:0 1em}
h1{font-size:1.3em} h2{font-size:1.08em;margin-top:1.6em}
table{border-collapse:collapse;width:100%;background:#fff}
th,td{border-bottom:1px solid #e3e6eb;padding:.45em .6em;text-align:left;vertical-align:top}
th{background:#eef1f5;font-weight:600}
fieldset{background:#fff;border:1px solid #d9dde3;border-radius:6px;padding:1em}
label{display:block;margin:.35em 0} label span{display:inline-block;width:11em}
input[type=text],input[type=password],input[type=number],select{padding:.3em;width:18em}
textarea{width:100%;box-sizing:border-box;font-family:monospace;padding:.3em}
button{padding:.35em .9em;cursor:pointer} .inline{display:inline}
.msg{padding:.6em .9em;border-radius:5px;margin:.8em 0} .ok{background:#e3f6e8} .err{background:#fde7e7} .card{border:1px solid #ccc;border-radius:5px;padding:.2em .9em;margin:.8em 0}
.muted{color:#6b7280;font-size:.9em} code{background:#eef1f5;padding:0 .25em}
"""


PREF_RE = re.compile(r'^\s*user_pref\("([^"\\]+)",\s*(.*)\);\s*$')
TB_TLS = {3: "ssl", 2: "starttls", 1: "starttls", 0: "none"}


def parse_tb_prefs(text):
    """Thunderbird's prefs.js -> its incoming servers, settings only (no
    passwords: those are in logins.json, which is never read). Each is a dict:
    key, type, label, host, port, tls, username, email, oauth."""
    prefs = {}
    for line in text.splitlines():
        m = PREF_RE.match(line)
        if not m:
            continue
        try:
            prefs[m.group(1)] = json.loads(m.group(2))
        except ValueError:
            continue
    servers = {}
    for k, v in prefs.items():
        m = re.match(r"^mail\.server\.([A-Za-z0-9_]+)\.([A-Za-z]+)$", k)
        if m:
            servers.setdefault(m.group(1), {})[m.group(2)] = v
    email_of = {}                       # server key -> the account's first identity's address
    for k, v in prefs.items():
        m = re.match(r"^mail\.account\.([A-Za-z0-9_]+)\.server$", k)
        if m and isinstance(v, str):
            ids = str(prefs.get(f"mail.account.{m.group(1)}.identities", "")).split(",")
            addr = prefs.get(f"mail.identity.{ids[0].strip()}.useremail") if ids and ids[0].strip() else None
            if addr:
                email_of[v] = addr
    out = []
    for key in sorted(servers, key=lambda x: (len(x), x)):
        sv = servers[key]
        typ = sv.get("type")
        if typ not in ("imap", "pop3") or not sv.get("hostname"):
            continue                    # Local Folders, feeds, news
        tls = TB_TLS.get(sv.get("socketType", 0), "none")
        port = sv.get("port")
        std = {"imap": {"ssl": 993}, "pop3": {"ssl": 995}}.get(typ, {}).get(tls, 143 if typ == "imap" else 110)
        out.append({"key": key, "type": typ, "label": str(sv.get("name", "")), "host": str(sv["hostname"]),
                    "port": port if isinstance(port, int) and port != std else None, "tls": tls,
                    "username": str(sv.get("userName", "")), "email": email_of.get(key, ""),
                    "oauth": sv.get("authMethod") == 10})
    return out


def tb_prefs_dict(text):
    prefs = {}
    for line in text.splitlines():
        m = PREF_RE.match(line)
        if m:
            try:
                prefs[m.group(1)] = json.loads(m.group(2))
            except ValueError:
                pass
    return prefs


def tb_filter_file(profile_dir, prefs, key):
    """Where Thunderbird keeps the filters of one of its accounts."""
    rel = prefs.get(f"mail.server.{key}.directory-rel")
    if isinstance(rel, str) and rel.startswith("[ProfD]"):
        d = os.path.join(profile_dir, rel[len("[ProfD]"):])
    else:
        d = prefs.get(f"mail.server.{key}.directory") or ""
        if not isinstance(d, str) or not d.startswith(DESKTOP_HOME):
            # an absolute path from another machine: the usual place in this profile
            kind = "ImapMail" if prefs.get(f"mail.server.{key}.type") == "imap" else "Mail"
            d = os.path.join(profile_dir, kind, str(prefs.get(f"mail.server.{key}.hostname", key)))
    path = os.path.realpath(os.path.join(d, "msgFilterRules.dat"))
    return path if path.startswith(os.path.realpath(profile_dir) + os.sep) else None


_rules_engine = None


def rules_engine():
    """store/mailhub_rules.py (installed as mailhub-rules), for its reports; None if missing."""
    global _rules_engine
    if _rules_engine is None:
        try:
            import importlib.machinery
            import importlib.util
            loader = importlib.machinery.SourceFileLoader("mailhub_rules", RULES_ENGINE)
            mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("mailhub_rules", loader))
            loader.exec_module(mod)
            _rules_engine = mod
        except Exception as e:
            log.info("cannot read the rules engine %s: %s", RULES_ENGINE, e)
            _rules_engine = False
    return _rules_engine or None


def desktop_filter_sources():
    """{(profile, server key): (label, filter file path)} for the desktop's Thunderbird accounts."""
    out = {}
    for pj in sorted(glob.glob(os.path.join(DESKTOP_HOME, ".thunderbird", "*", "prefs.js"))):
        profile_dir = os.path.dirname(pj)
        try:
            with open(pj, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        prefs = tb_prefs_dict(text)
        for sv in parse_tb_prefs(text):
            path = tb_filter_file(profile_dir, prefs, sv["key"])
            if path:
                label = f"{sv['label'] or sv['email'] or sv['host']} ({sv['username']} @ {sv['host']})"
                out[(os.path.basename(profile_dir), sv["key"])] = (label, path)
    return out


def spool_json(*p):
    try:
        with open(os.path.join(SPOOL, *p), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def spool_write(path, obj):
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
    os.chmod(tmp, 0o666)
    os.replace(tmp, path)


def relayed_addresses(site, user):
    """The addresses of the desktop Thunderbird accounts relayed to a hub user."""
    out = []
    for r in site.relays():
        if r.get("deliver") != user:
            continue
        try:
            with open(os.path.join(DESKTOP_HOME, ".thunderbird", r.get("profile", ""), "prefs.js"),
                      encoding="utf-8", errors="replace") as fh:
                prefs = tb_prefs_dict(fh.read())
        except OSError:
            continue
        accts = sorted(k.split(".")[2] for k in prefs if re.match(r"^mail\.account\.[^.]+\.server$", k))
        for acct in accts:
            if prefs.get(f"mail.account.{acct}.server") == r.get("server"):
                for i in str(prefs.get(f"mail.account.{acct}.identities", "")).split(","):
                    a = prefs.get(f"mail.identity.{i.strip()}.useremail")
                    if isinstance(a, str) and "@" in a and a.lower() not in out:
                        out.append(a.lower())
    return out


def expand_card():
    """The Agent page's part on expanding notification mail (the desktop's mailhub-expand)."""
    st = spool_json("status", "expand.json")
    out = ("<p class=muted>Notification mail that is little more than a link (LinkedIn for now) is opened in the "
           "desktop's browser, which you sign in to the site once, and what the page shows is put at the top of the "
           "message (the message as sent is attached). Hand it mail with a filter that tags it <b>Expand</b> (e.g. "
           "From contains linkedin.com). Each site has a script that reads its page; when it stops working, Claude "
           "writes a new one, which is tried on the same page and kept only if it works. The scripts run in your "
           "signed-in session: they may only read the page and open \u201csee more\u201d, and one that uses the "
           "network, cookies, storage or navigation is refused.</p>")
    if not st:
        return out + "<p class=err>The desktop has not reported on expanding links.</p>"
    if st.get("browser") is False:
        out += "<p class=err>The desktop's browser is not running.</p>"
    for site, so in (st.get("signed_out") or {}).items():
        out += (f"<p class=err>The desktop's browser is not signed in to {esc(site)} (since {esc(so.get('since'))}):"
                f" attach to the desktop with Xpra and sign in, in the Chromium window (its sign-in page is opened "
                f"there). Messages wait until then.</p>")
    out += (f"<p class=muted>Expanded {st.get('done', 0)}, not expanded {st.get('failed', 0)}, scripts rewritten "
            f"{st.get('rewrites', 0)} since the desktop started; {st.get('queued', 0)} waiting.</p>")
    last = st.get("last") or {}
    if last:
        out += (f"<p class=muted>Last: {esc(last.get('when'))} {esc(last.get('subject'))}: "
                + ("expanded" if last.get("ok") else f"<span class=err>{esc(last.get('error'))}</span>") + "</p>")
    la = st.get("last_action") or {}
    if la:
        out += (f"<p class=muted>Last action on a site: {esc(la.get('when'))} {esc(la.get('site'))} "
                f"{esc(la.get('action'))} on {esc(str(la.get('url'))[:100])}: "
                + (("posted" + ("" if la.get("seen") else " (not seen on the page afterwards)")) if la.get("posted")
                   else f"<span class=err>{esc(la.get('error'))}</span>") + "</p>")
    hist = []
    try:
        with open(os.path.join(DESKTOP_HOME, ".mailhub-expand", "history.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    hist.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    if hist:
        rows = "".join(f"<tr><td>{esc(h.get('when'))}</td><td>{esc(h.get('site'))}</td><td>{esc(h.get('notes'))}</td></tr>"
                       for h in reversed(hist[-10:]))
        out += f"<h3>Scripts Claude wrote</h3><table><tr><th>When</th><th>Site</th><th>Why</th></tr>{rows}</table>"
        for site in sorted({h.get("site") for h in hist if isinstance(h.get("site"), str)}):
            if not re.fullmatch(r"[a-z0-9_-]+", site):
                continue
            try:
                with open(os.path.join(DESKTOP_HOME, ".mailhub-expand", "scripts", f"{site}.js"), encoding="utf-8") as f:
                    out += f"<details><summary>{esc(site)}: the script in use</summary><pre>{esc(f.read())}</pre></details>"
            except OSError:
                pass
    return out


def ago(iso):
    try:
        t = time.mktime(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
    except (TypeError, ValueError):
        return None
    return time.time() - t


def sync_rules(site):
    """Copy the filters of the desktop accounts the users follow, when they change."""
    sources = desktop_filter_sources()
    for user, src in site.rules_sources().items():
        if src.get("kind") != "desktop":
            continue
        found = sources.get((src.get("profile"), src.get("server")))
        if not found:
            continue
        try:
            with open(found[1], "rb") as f:
                data = f.read()
        except FileNotFoundError:
            data = b""
        except OSError as e:
            log.info("cannot read %s: %s", found[1], e)
            continue
        if site.write_rules(user, data):
            log.info("rules: %s's filters copied from the desktop's %s", user, found[0])
    sync_hub_filters(site)


HUB_FILTERS_KIND = "thunderbird"


def hub_filter_accounts():
    """The desktop's "Hub filters: USER" accounts (mailhub-tbfilters): [{user, path, populated}]."""
    try:
        with open(os.path.join(DESKTOP_HOME, ".mailhub-tbfilters.json"), encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return []
    root = os.path.realpath(os.path.join(DESKTOP_HOME, ".thunderbird"))
    out = []
    for e in (st.get("accounts") or {}).values() if isinstance(st, dict) else []:
        if not isinstance(e, dict) or not isinstance(e.get("file"), str):
            continue
        path = os.path.realpath(os.path.join(root, e["file"]))
        if path.startswith(root + os.sep) and os.path.basename(path) == "msgFilterRules.dat":
            out.append({"user": e.get("user"), "path": path, "populated": e.get("populated")})
    return out


def sync_hub_filters(site):
    """Copy here the filters changed in the desktop's Message Filters editor
    (the "Hub filters: USER" accounts), unless the user follows another account."""
    srcs, users = site.rules_sources(), set(site.users())
    for e in hub_filter_accounts():
        user = e["user"]
        if user not in users or srcs.get(user, {}).get("kind") == "desktop":
            continue
        try:
            with open(e["path"], "rb") as f:
                data = f.read()
        except OSError:
            continue
        if hashlib.sha256(data).hexdigest() == e["populated"]:
            continue                        # as the hub put it there
        if site.write_rules(user, data):
            if srcs.get(user, {}).get("kind") != HUB_FILTERS_KIND:
                site.save_rules_source(user, {"kind": HUB_FILTERS_KIND,
                                              "name": f"Hub filters: {user}"})
            log.info("rules: %s's filters copied from the desktop's Hub filters: %s", user, user)


def rules_sync_loop(site):
    while True:
        try:
            sync_rules(site)
        except Exception as e:                 # keep going: the next round may work
            log.info("rules sync: %r", e)
        time.sleep(RULES_SYNC_SECONDS)


def account_name_for(s, taken):
    """A free account name from the Thunderbird label, address or host."""
    base = s.get("email") or s.get("label") or s["host"]
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", base.replace("@", "-at-")).strip("-._")[:56] or "account"
    if not base[0].isalnum():
        base = "a" + base
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    return name


def since(ts):
    """'3 hours ago' for a time in seconds"""
    if not ts:
        return "never"
    s = max(0, int(time.time() - ts))
    for unit, n in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if s >= n:
            return f"{s // n} {unit}{'s' * (s // n != 1)} ago"
    return "just now"


def nbytes(n):
    n = float(n or 0)
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024


def esc(v):
    return html.escape(str(v), quote=True)


class Sessions:
    def __init__(self):
        self.lock = threading.Lock()
        self.s = {}           # sid -> {user, csrf, until}
        self.fails = {}       # ip -> [times]

    def new(self, user, default_pw=False, via=""):
        sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        with self.lock:
            self.s[sid] = {"user": user, "csrf": csrf, "until": time.time() + SESSION_SECONDS,
                           "default_pw": default_pw, "via": via}
        return sid

    def drop_via(self, via):
        """End the sessions made a given way (trust_desktop turned off)."""
        with self.lock:
            for sid in [k for k, v in self.s.items() if v.get("via") == via]:
                del self.s[sid]

    def password_changed(self, user):
        with self.lock:
            for v in self.s.values():
                if v["user"] == user:
                    v["default_pw"] = False

    def get(self, sid):
        with self.lock:
            v = self.s.get(sid)
            if v and v["until"] < time.time():
                del self.s[sid]
                v = None
            return v

    def drop(self, sid):
        with self.lock:
            self.s.pop(sid, None)

    def throttled(self, ip):
        now = time.time()
        with self.lock:
            t = [x for x in self.fails.get(ip, []) if now - x < 600]
            self.fails[ip] = t
            return len(t) >= 10

    def failed(self, ip):
        with self.lock:
            self.fails.setdefault(ip, []).append(time.time())


class App:
    def __init__(self, site, store_host, store_port, secure_cookie):
        self.site = site
        self.store_host, self.store_port = store_host, store_port
        self.secure_cookie = secure_cookie
        self.sessions = Sessions()
        self.lock = threading.Lock()
        self.used_links = {}          # nonce -> expiry: a link works once
        self.desktop_ips = (0.0, set())
        self.last_signin = {}         # key fingerprint -> time of its last sign-in here

    def admins(self):
        return [a.lower() for a in self.site.admin_cfg().get("admins", [])]

    def desktop_addresses(self):
        """The desktop container's addresses on the hub's network (looked up
        again after 15 s: a restarted container may get another)."""
        if not os.environ.get("MAILHUB_DESKTOP"):
            return set()
        with self.lock:
            when, ips = self.desktop_ips
            if time.time() - when < 15:
                return ips
        try:
            ips = {ai[4][0] for ai in socket.getaddrinfo(DESKTOP_HOST, None, proto=socket.IPPROTO_TCP)}
        except OSError:
            ips = set()
        with self.lock:
            self.desktop_ips = (time.time(), ips)
        return ips

    def use_link(self, nonce, exp):
        now = time.time()
        with self.lock:
            self.used_links = {n: e for n, e in self.used_links.items() if e >= now}
            if nonce in self.used_links:
                return False
            self.used_links[nonce] = exp
            return True


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "mailhub-admin"
    app: App = None

    # --- plumbing
    def log_message(self, fmt, *args):
        # the code Google sends back is not logged
        line = re.sub(r"([?&](?:code|state)=)[^&\s\"]+", r"\1…", fmt % args)
        log.info("%s %s", self.client_address[0], line)

    def session(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "mhadmin":
                return v, self.app.sessions.get(v)
        return None, None

    def client_ip(self):
        return self.client_address[0].removeprefix("::ffff:")

    def from_desktop(self):
        return self.client_ip() in self.app.desktop_addresses()

    def key_signin(self, via, where, note=None):
        """Sign in as the hub's admin without a password (the desktop, or an
        ssh-key link). False if there is no admin to be."""
        site = self.app.site
        user = site.key_admin()
        if not user:
            return False
        default_pw = user == DEFAULT_ADMIN and site.default_admin_waiting()
        sid = self.app.sessions.new(user, default_pw, via)
        log.info("sign-in %s from %s by %s", user, self.client_ip(), via)
        cookie = f"mhadmin={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_SECONDS}"
        if self.app.secure_cookie:
            cookie += "; Secure"
        if note:
            where += ("&" if "?" in where else "?") + urllib.parse.urlencode({"k": "ok", "m": note})
        self.redirect(where, [("Set-Cookie", cookie)])
        return True

    def ssh_signin(self):
        site, q = self.app.site, self.query()
        if self.app.sessions.throttled(self.client_ip()):
            return self.login_page(("err", "Too many failed sign-ins; wait ten minutes."), 429)
        try:
            if not site.signin_opts()["ssh_signin"]:
                raise ValueError("Sign-in links over ssh are turned off on this hub.")
            nonce, exp, fp = check_link_token(site.link_key(create=False), q.get("t", ""))
            keys = {fingerprint(b): c for _, b, c in site.desktop_keys()}
            if fp not in keys:
                raise ValueError("the key that made this link is no longer a desktop key")
            if not self.app.use_link(nonce, exp):
                raise ValueError("this sign-in link was used already: make a new one")
        except ValueError as e:
            self.app.sessions.failed(self.client_ip())
            log.info("ssh sign-in link refused from %s: %s", self.client_ip(), e)
            return self.login_page(("err", str(e)), 403)
        self.app.last_signin[fp] = time.time()
        who = keys[fp] or fp
        if not self.key_signin(f"ssh key {who}", "/users", f"Signed in with the desktop key {who}."):
            return self.login_page(("err", "No admin can sign in yet."), 403)

    def send(self, code, body, ctype="text/html; charset=utf-8", headers=()):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        # form-action also covers where a form's answer redirects to, so the
        # account page names Google's sign-in page (Save on an OAuth2 account).
        targets = " ".join(["'self'"] + self.__dict__.pop("form_targets", []))
        self.send_header("Content-Security-Policy",
                         f"default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; form-action {targets}; "
                         "frame-ancestors 'none'; base-uri 'none'")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, where, headers=()):
        self.send_response(303)
        self.send_header("Location", where)
        self.send_header("Content-Length", "0")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()

    def form(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 64 * 1024:
            raise ValueError("form too large")
        raw = self.rfile.read(n).decode("utf-8", "replace")
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}

    def multipart(self):
        """A multipart/form-data form: {name: str, or bytes for a file}."""
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_UPLOAD:
            raise ValueError("file too large")
        ctype = self.headers.get("Content-Type", "")
        if not ctype.startswith("multipart/form-data"):
            raise ValueError("expected a file upload")
        raw = self.rfile.read(n)
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + ctype.encode("latin-1") + b"\r\n\r\n" + raw)
        out = {}
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if not name:
                continue
            data = part.get_payload(decode=True) or b""
            out[name] = data if part.get_filename() is not None else data.decode("utf-8", "replace")
        return out

    def page(self, title, body, sess=None, active="", msg=None, code=200):
        nav = ""
        if sess:
            nav = "".join(f'<a href="{h}"{" class=on" if active == h else ""}>{t}</a>'
                          for h, t in (("/users", "Users"), ("/accounts", "Accounts"), ("/rules", "Rules"), ("/agent", "Agent"), ("/keys", "Desktop keys"),
                                       ("/backup", "Backup"), ("/password", "Password")))
            nav += (f'<form method=post action="/logout" class=inline>'
                    f'<input type=hidden name=csrf value="{esc(sess["csrf"])}">'
                    f'<span class=muted>{esc(sess["user"])}</span> <button>Sign out</button></form>')
        if os.path.isdir(HELP_DIR):
            nav = f'<a href="/help"{" class=on" if active == "/help" else ""}>Help</a>' + nav
        note = ""
        if sess and sess.get("default_pw") and active != "/password":
            note = ('<div class="msg err">You are signed in with the default password. '
                    '<a href="/password">Change it</a>: it must be changed before any mail account fetches.</div>')
        hold = self.app.site.hold() if sess else None
        if hold and hold.get("reason") == "standby":
            note += (f'<div class="msg err">This hub is a standby of hub {esc(hold.get("from_hub", "?"))} on '
                     f'{esc(hold.get("from_host", "?"))}: it restores each of its backups (the last, snapshot '
                     f'{esc(hold.get("snapshot", ""))}, {esc(since(hold.get("at", 0)))}) and stays on hold: no '
                     f'fetching, no peer sync, no desktop, no backups of its own. To make this hub the one in use, '
                     f'<b>stop the other hub first</b>, then <form method=post action="/hold/promote" class=inline>'
                     f'<input type=hidden name=csrf value="{esc(sess["csrf"])}"><label class=inline><input '
                     f'type=checkbox name=confirm value=yes> the other hub is stopped</label> <button>Promote</button>'
                     f'</form></div>')
            hold = None
        if hold:
            what = {"restored": "restored from a backup", "standby": "a standby mirror"}.get(hold.get("reason"), "on hold")
            frm = f" (snapshot {hold.get('snapshot', '')} of hub {hold.get('from_hub', '?')} on {hold.get('from_host', '?')})" \
                if hold.get("reason") == "restored" else ""
            n = hold.get("set_aside") or 0
            aside = f" {n} job{'s' * (n != 1)} queued for the desktop {'were' if n != 1 else 'was'} set aside, not done." if n else ""
            note += (f'<div class="msg err">This hub is on hold: it was {esc(what)}{esc(frm)} {esc(since(hold.get("at", 0)))}. '
                     f'Fetching from outside accounts, peer sync and the desktop are off, so that it does not do what '
                     f'another hub may be doing.{esc(aside)} Check it, then '
                     f'<form method=post action="/hold/resume" class=inline><input type=hidden name=csrf '
                     f'value="{esc(sess["csrf"])}"><button>Resume</button></form></div>')
        if sess and not note and active != "/backup":
            probs = self.backup_problems()
            if probs:
                note = (f'<div class="msg err">Backups: {esc("; ".join(probs))}. '
                        '<a href="/backup">Backup</a></div>')
        if msg:
            kind, text = msg
            note = f'<div class="msg {kind}">{esc(text)}</div>'
        self.send(code, f"<!doctype html><html><head><meta charset=utf-8>"
                        f"<meta name=viewport content='width=device-width'>"
                        f"<title>{esc(title)} - mailhub</title><style>{CSS}</style>"
                        f"<script src='/show-password.js' defer></script></head>"
                        f"<body><header><b>mailhub</b>{nav}</header><main>{note}{body}</main></body></html>")

    def help_page(self, name, sess):
        """The documents (docs/*.md, made into HTML by deploy/mdlite.py at
        install): open to anyone who can reach the page, as they are the
        repository's own."""
        try:
            with open(os.path.join(HELP_DIR, "index.json"), encoding="utf-8") as f:
                index = json.load(f)
        except (OSError, ValueError):
            return self.page("Help", "<h1>Help</h1><p>The documents are not installed here "
                             "(<code>deploy/install.sh</code> installs them).</p>", sess, "/help", code=404)
        names = {d["name"]: d for d in index}
        if not name:
            rows = "".join(f'<tr><td><a href="/help/{esc(d["name"])}">{esc(d["title"])}</a></td>'
                           f'<td>{esc(d["description"])}</td><td class=muted>{esc(d["name"])}({esc(d["section"])})</td></tr>'
                           for d in index)
            return self.page("Help", "<h1>Help</h1><p>pod-mail's documents, also its manual pages "
                             f"(<code>man pod-mail</code> on the hub's machine).</p><table>{rows}</table>",
                             sess, "/help")
        if name not in names or not re.fullmatch(r"[a-z0-9-]+", name):
            return self.page("Help", "<h1>Help</h1><p>No such document. <a href=\"/help\">All documents</a></p>",
                             sess, "/help", code=404)
        try:
            with open(os.path.join(HELP_DIR, name + ".html"), encoding="utf-8") as f:
                body = f.read()
        except OSError:
            return self.page("Help", "<h1>Help</h1><p>That document is missing.</p>", sess, "/help", code=404)
        return self.page(names[name]["title"], f'<p class=muted><a href="/help">Help</a> / {esc(name)}</p>{body}',
                         sess, "/help")

    def flash(self, path, kind, text, **extra):
        q = urllib.parse.urlencode({**extra, "k": kind, "m": text})
        self.redirect(f"{path}?{q}")

    def query(self):
        return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}

    def msg_from_query(self):
        q = self.query()
        if q.get("m") and q.get("k") in ("ok", "err"):
            return q["k"], q["m"]
        return None

    def same_origin(self):
        # Browsers send "Origin: null" on a same-site form POST when the
        # page's referrer policy is no-referrer, so a null Origin falls
        # back to Sec-Fetch-Site, which every current browser sends.
        origin = self.headers.get("Origin")
        site = self.headers.get("Sec-Fetch-Site")
        if site and site not in ("same-origin", "none"):
            return False
        if not origin:
            return True
        if origin == "null":
            return site == "same-origin"
        return urllib.parse.urlsplit(origin).netloc == self.headers.get("Host", "")

    # --- routing
    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        sid, sess = self.session()
        if path == "/show-password.js":
            return self.send(200, SHOW_JS, "text/javascript; charset=utf-8")
        if path == "/setup":
            return self.first_admin_page(self.query().get("token", ""))
        if path == "/ssh-signin":
            return self.ssh_signin()
        if path == "/help" or path.startswith("/help/"):
            return self.help_page(path[len("/help/"):] if path.startswith("/help/") else "", sess)
        if not sess and self.app.site.signin_opts()["trust_desktop"] and self.from_desktop() \
                and not (path == "/login" and self.query().get("out")):
            # the desktop is trusted: its way in was a desktop ssh key
            if self.key_signin("the desktop", ("/start" if self.app.site.fresh() else "/users")
                               if path in ("/", "/login") else self.path):
                return
        if path == "/login":
            return self.login_page()
        if not sess:
            q = self.query().get("draft", "")
            if path == "/agent" and DRAFT_ID_RE.match(q):       # the link in a request for approval by email
                return self.redirect("/login?" + urllib.parse.urlencode({"draft": q}))
            return self.redirect("/login")
        if path == "/password":
            return self.password_page(sess, self.msg_from_query())
        if self.must_change(sess):
            return self.redirect("/password")
        if path == "/":
            return self.redirect("/start" if self.app.site.fresh() else "/users")
        if path == "/start":
            return self.start_page(sess)
        if path == "/users":
            return self.users_page(sess)
        if path == "/users/setup":
            return self.mail_setup_page(sess)
        if path == "/accounts":
            return self.accounts_page(sess)
        if path == "/accounts/edit":
            q = self.query()
            if q.get("import"):         # a new account filled in from Thunderbird's settings
                v = {k: q[k] for k in ("name", "host", "tls", "port", "username") if q.get(k)}
                if q.get("oauth") and self.app.site.google_cfg():
                    v["auth"] = "google"
                    note = "From Thunderbird (OAuth2): choose who it delivers to, then Save to sign in with Google."
                elif q.get("oauth"):
                    v["auth"] = "password"
                    note = ("From Thunderbird, which signs in to this one with OAuth2: here it needs an app "
                            "password (Gmail), or let the desktop's Thunderbird relay it.")
                else:
                    v["auth"] = "password"
                    note = "From Thunderbird: enter the password, choose who it delivers to, then Save."
                return self.account_page(sess, None, values=v, msg=("ok", note))
            return self.account_page(sess, q.get("name"), msg=self.msg_from_query())
        if path == "/accounts/import":
            return self.import_page(sess)
        if path == "/accounts/google":
            return self.google_page(sess, self.msg_from_query())
        if path == "/oauth/google/callback":
            return self.google_callback(sess)
        if path == "/keys":
            return self.keys_page(sess)
        if path == "/relay":
            return self.relay_page(sess, self.msg_from_query())
        if path == "/rules":
            return self.rules_page(sess, self.msg_from_query())
        if path == "/agent":
            return self.agent_page(sess, self.msg_from_query())
        if path == "/backup":
            return self.backup_page(sess)
        if path == "/agent/jobs":
            return self.jobs_page(sess)
        self.send(404, "not found", "text/plain")

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if not self.same_origin():
            return self.send(403, "cross-site request refused", "text/plain")
        try:
            f = self.multipart() if path in ("/accounts/import", "/rules/upload") else self.form()
        except ValueError as e:
            return self.send(413, str(e), "text/plain")
        if path == "/login":
            return self.login(f)
        if path == "/setup":
            return self.first_admin_save(f)
        sid, sess = self.session()
        if not sess:
            return self.redirect("/login")
        if not secrets.compare_digest(f.get("csrf", ""), sess["csrf"]):
            return self.send(403, "stale form; reload the page", "text/plain")
        if sess["user"] not in self.app.admins():      # removed from admins meanwhile
            self.app.sessions.drop(sid)
            return self.redirect("/login")
        if path == "/logout":
            return self.logout(sid)
        if path == "/password":
            return self.password_save(f, sess)
        if self.must_change(sess):
            return self.redirect("/password")
        routes = {"/logout": lambda: self.logout(sid),
                  "/users/add": lambda: self.user_add(f),
                  "/users/passwd": lambda: self.user_passwd(f),
                  "/users/delete": lambda: self.user_delete(f, sess),
                  "/accounts/save": lambda: self.account_save(f, sess),
                  "/accounts/delete": lambda: self.account_delete(f),
                  "/accounts/import": lambda: self.import_page(sess, f),
                  "/accounts/google/save": lambda: self.google_save(f),
                  "/accounts/google/remove": lambda: self.google_remove(f),
                  "/relay/save": lambda: self.relay_save(f, sess),
                  "/rules/follow": lambda: self.rules_follow(f),
                  "/rules/upload": lambda: self.rules_upload(f),
                  "/rules/remove": lambda: self.rules_remove(f),
                  "/agent/save": lambda: self.agent_save(f),
                  "/agent/login": lambda: self.agent_login(),
                  "/agent/draft": lambda: self.agent_draft(f),
                  "/agent/rule-delete": lambda: self.agent_rule_delete(f),
                  "/keys/add": lambda: self.key_add(f),
                  "/keys/signin": lambda: self.signin_save(f, sess),
                  "/keys/delete": lambda: self.key_delete(f),
                  "/backup/add": lambda: self.backup_add(f, sess),
                  "/backup/run": lambda: self.backup_action("run", f, sess),
                  "/backup/snapshots": lambda: self.backup_action("snapshots", f, sess),
                  "/backup/check": lambda: self.backup_action("check", f, sess),
                  "/backup/drill": lambda: self.backup_action("drill", f, sess),
                  "/backup/toggle": lambda: self.backup_action("toggle", f, sess),
                  "/backup/remove": lambda: self.backup_action("remove", f, sess),
                  "/backup/restore": lambda: self.backup_restore(f, sess),
                  "/hold/resume": lambda: self.hold_resume(sess),
                  "/hold/promote": lambda: self.hold_promote(f, sess),
                  "/vault/code": lambda: self.vault_code(f, sess),
                  "/vault/standby": lambda: self.vault_standby(f, sess),
                  "/start/new": lambda: self.start_new(sess)}
        if path not in routes:
            return self.send(404, "not found", "text/plain")
        return routes[path]()

    # --- sign in
    def login_page(self, msg=None, code=200):
        if not msg and self.app.site.default_admin_waiting():
            msg = ("ok", "New hub: sign in as admin, password admin. You will be asked to choose "
                         "a new password before any mail account fetches.")
        if self.app.site.setup_needed():
            self.app.site.setup_token()          # (made if missing)
            msg = msg or ("err", "No admin can sign in yet. Open the setup link that deploy/install.sh "
                                 "printed (it is also in the admin service's log).")
        extra = ""
        opts = self.app.site.signin_opts()
        if self.query().get("out") and opts["trust_desktop"] and self.from_desktop():
            extra += '<p>Signed out. This is the hub\'s desktop, which is trusted: <a href="/users">sign in again</a>.</p>'
        cmd = self.signin_command()
        if cmd and opts["ssh_signin"]:
            extra += (f"<p>With a desktop ssh key, no password is needed: run</p><pre>{esc(cmd)}</pre>"
                      "<p class=muted>It prints a one-time sign-in link and keeps the way to these pages open "
                      "while it runs; open the link on the machine you ran it on.</p>")
        draft = self.query().get("draft", "")
        draft = f'<input type=hidden name=draft value="{esc(draft)}">' if DRAFT_ID_RE.match(draft) else ""
        self.page("Sign in", f"""<h1>Sign in</h1><form method=post action="/login"><fieldset>{draft}
<label><span>Mail user</span><input type=text name=user autofocus autocomplete=username></label>
<label><span>Password</span><input type=password name=password autocomplete=current-password></label>
<button>Sign in</button></fieldset></form>
<p class=muted>Use your mail login. Only users listed as admins in admin.toml can sign in.</p>{extra}""",
                  msg=msg, code=code)

    @staticmethod
    def signin_command():
        """The ssh command that makes a one-time sign-in link, or None without a desktop."""
        addr = os.environ.get("MAILHUB_DESKTOP", "")
        if not addr:
            return None
        host, _, port = addr.rpartition(":")
        if host in ("", "0.0.0.0", "[::]"):
            host = "HOST"
        return f"ssh -p {port} -L 8080:admin:8080 signin@{host}"

    def login(self, f):
        ip = self.client_address[0]
        user, pw = f.get("user", "").strip().lower(), f.get("password", "")
        if self.app.sessions.throttled(ip):
            return self.login_page(("err", "Too many failed sign-ins; wait ten minutes."), 429)
        ok = False
        if user in self.app.admins() and pw:
            try:
                imap_login(self.app.store_host, self.app.store_port, user, pw)
                ok = True
            except Exception as e:
                log.info("sign-in %s from %s failed: %s", user, ip, type(e).__name__)
        if not ok:
            self.app.sessions.failed(ip)
            time.sleep(1)
            return self.login_page(("err", "Wrong user or password, or not an admin."), 403)
        default_pw = user == DEFAULT_ADMIN and pw == DEFAULT_PASSWORD
        sid = self.app.sessions.new(user, default_pw)
        log.info("sign-in %s from %s%s", user, ip, " (default password)" if default_pw else "")
        cookie = f"mhadmin={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_SECONDS}"
        if self.app.secure_cookie:
            cookie += "; Secure"
        where = "/start" if self.app.site.fresh() else "/users"
        if DRAFT_ID_RE.match(f.get("draft", "")):
            where = "/agent?" + urllib.parse.urlencode({"draft": f["draft"]})
        self.redirect(where, [("Set-Cookie", cookie)])

    # --- first admin
    def _setup_token_ok(self, tok):
        real = self.app.site.setup_token(create=False)
        return bool(real and tok and secrets.compare_digest(tok, real))

    def first_admin_page(self, tok, msg=None, code=200):
        site = self.app.site
        if not site.setup_needed():
            return self.redirect("/login")
        if not self._setup_token_ok(tok):
            return self.page("Set up", "<h1>Set up</h1><p>This setup link is not valid (or was used). "
                             "deploy/install.sh prints the current one.</p>", code=403)
        listed = self.app.admins()
        if listed:
            opts = "".join(f"<option>{esc(a)}</option>" for a in listed)
            name_f = f"<label><span>Admin</span><select name=user>{opts}</select></label>"
        else:
            name_f = ('<label><span>Admin name</span><input type=text name=user required autofocus '
                      'pattern="[a-z0-9][a-z0-9._\\-]{0,63}" autocomplete=username></label>')
        self.page("Set up", f"""<h1>Set up the first admin</h1>
<p>Nobody can sign in to this hub's admin pages yet. Pick the admin's name and password: the name becomes
a mail user (a mail login, never a system account), and signs in here with this password.</p>
<form method=post action="/setup"><fieldset><input type=hidden name=token value="{esc(tok)}">
{name_f}
<label><span>Password</span><input type=password name=password autocomplete=new-password required minlength={MIN_PASSWORD}></label>
<label><span>Again</span><input type=password name=password2 autocomplete=new-password required></label>
<button>Set up</button></fieldset></form>
<p class=muted>This link works once.</p>""", msg=msg, code=code)

    def first_admin_save(self, f):
        ip = self.client_address[0]
        site, tok = self.app.site, f.get("token", "")
        if self.app.sessions.throttled(ip):
            return self.send(429, "too many tries; wait ten minutes", "text/plain")
        if not self._setup_token_ok(tok):
            self.app.sessions.failed(ip)
            time.sleep(1)
            return self.first_admin_page(tok)
        name = f.get("user", "").strip().lower()
        try:
            with site.lock():
                if not site.setup_needed():
                    return self.redirect("/login")
                listed = self.app.admins()
                if listed and name not in listed:
                    raise ValueError(f"{name or 'that'} is not listed in admin.toml")
                if not USER_RE.match(name):
                    raise ValueError("names are lower-case letters, digits, '.', '_' and '-'")
                pw = self._checked_password(f)
                if not listed:
                    site.add_admin(name)
            site.set_password(name, hash_password(pw))
        except (ValueError, RuntimeError, OSError) as e:
            return self.first_admin_page(tok, ("err", str(e)), 400)
        site.drop_setup_token()
        log.info("first admin %s set up from %s", name, ip)
        sid = self.app.sessions.new(name)
        cookie = f"mhadmin={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_SECONDS}"
        if self.app.secure_cookie:
            cookie += "; Secure"
        q = urllib.parse.urlencode({"k": "ok", "m": f"Welcome, {name}: you are this hub's admin."})
        self.redirect(f"{'/start' if site.fresh() else '/users'}?{q}", [("Set-Cookie", cookie)])

    def logout(self, sid):
        self.app.sessions.drop(sid)
        self.redirect("/login?out=1", [("Set-Cookie", "mhadmin=; Path=/; Max-Age=0")])

    # --- users
    def users_page(self, sess):
        site, admins = self.app.site, self.app.admins()
        delivers = {}
        for a, _ in site.accounts():
            d = a.get("deliver", "route")
            delivers.setdefault(d, []).append(a.get("name", "?"))
        csrf = esc(sess["csrf"])
        rows = ""
        for u in site.users():
            badge = " <span class=muted>(admin)</span>" if u in admins else ""
            accts = ", ".join(esc(x) for x in delivers.get(u, [])) or '<span class=muted>none</span>'
            rows += f"""<tr><td><b>{esc(u)}</b>{badge}<br><a href="/users/setup?{urllib.parse.urlencode({'user': u})}">Mail setup</a></td><td>{accts}</td><td>
<form method=post action="/users/passwd" class=inline><input type=hidden name=csrf value="{csrf}">
<input type=hidden name=user value="{esc(u)}"><input type=password name=password placeholder="new password" autocomplete=new-password>
<input type=password name=password2 placeholder="again" autocomplete=new-password> <button>Set password</button></form>
<form method=post action="/users/delete" class=inline><input type=hidden name=csrf value="{csrf}">
<input type=hidden name=user value="{esc(u)}"> <label class=inline><input type=checkbox name=confirm value=yes> sure</label>
<button>Delete</button></form></td></tr>"""
        body = f"""<h1>Mail users</h1>
<table><tr><th>User</th><th>Accounts delivering here</th><th></th></tr>{rows or '<tr><td colspan=3>No users yet.</td></tr>'}</table>
<p class=muted>A mail user is a mail login only: never a system account. Deleting one keeps its mail
(<code>/srv/mail/NAME</code>); adding the name again brings it back.</p>
<h2>Add a user</h2><form method=post action="/users/add"><fieldset><input type=hidden name=csrf value="{csrf}">
<label><span>Name</span><input type=text name=user pattern="[a-z0-9][a-z0-9._\\-]{{0,63}}" required></label>
<label><span>Password</span><input type=password name=password autocomplete=new-password required minlength={MIN_PASSWORD}></label>
<label><span>Again</span><input type=password name=password2 autocomplete=new-password required></label>
<button>Add user</button></fieldset></form>"""
        self.page("Users", body, sess, "/users", self.msg_from_query())

    def tls_fingerprint(self):
        """SHA-256 fingerprint of the store's network certificate (SITE/tls), or None."""
        try:
            pem = open(os.path.join(self.app.site.root, "tls", "cert.pem")).read()
            der = ssl.PEM_cert_to_DER_cert(pem)
        except (OSError, ValueError):
            return None
        h = hashlib.sha256(der).hexdigest().upper()
        return ":".join(h[i:i + 2] for i in range(0, len(h), 2))

    def mail_setup_page(self, sess):
        """How to read a mail user's mail with an IMAP client: over the network
        (IMAP over TLS), in the desktop, on the hub's host, and through the
        signin ssh login."""
        u = self.query().get("user", "")
        if u not in self.app.site.users():
            return self.flash("/users", "err", "no such user")
        imap = os.environ.get("MAILHUB_IMAP", "")
        imaps = os.environ.get("MAILHUB_IMAPS", "")
        host = os.environ.get("MAILHUB_HOST", "") or "HOST"
        fqdn = os.environ.get("MAILHUB_FQDN", "")
        name = fqdn if fqdn and fqdn != host and not fqdn.startswith("localhost") else host
        desk = os.environ.get("MAILHUB_DESKTOP", "")
        U = esc(u)

        def split(addr):
            h, _, port = addr.rpartition(":")
            return h.strip("[]"), port

        def local(h):
            return h.startswith("127.") or h in ("::1", "localhost")

        def wild(h):
            return h in ("", "0.0.0.0", "::")

        def server(h):
            """The name and address to give a client for a published address."""
            if wild(h):
                return name, ""
            return name, h

        def table(srv, port, security="None", alt=""):
            also = f" (or <code>{esc(alt)}</code>)" if alt and alt != srv else ""
            return f"""<table>
<tr><th>Protocol</th><td>IMAP</td></tr><tr><th>Server</th><td><code>{esc(srv)}</code>{also}</td></tr>
<tr><th>Port</th><td><code>{esc(port)}</code></td></tr><tr><th>Connection security</th><td>{security}</td></tr>
<tr><th>Authentication</th><td>Normal password</td></tr><tr><th>Username</th><td><code>{U}</code></td></tr>
<tr><th>Password</th><td>{U}'s mail password (set on the Users page)</td></tr></table>"""
        parts = []
        if imaps:
            h, port = split(imaps)
            srv, alt = server(h)
            fp = self.tls_fingerprint()
            fpline = (f"<p>The hub's certificate is its own (self-signed), so the first time Thunderbird asks to "
                      f"confirm a security exception: check that its SHA-256 fingerprint is</p><pre>{esc(fp)}</pre>"
                      f"<p>then <i>Confirm Security Exception</i>.</p>") if fp else (
                      "<p class=muted>The store has not made its certificate yet.</p>")
            parts.append(f"""<h2>From any machine on the network</h2>{table(srv, port, 'SSL/TLS', alt)}{fpline}""")
        else:
            parts.append(f"""<h2>From other machines</h2><p>IMAP is not published on the network: the hub was installed
without <code>MAILHUB_IMAPS_PUBLISH</code> (IMAP over TLS on this host's network address). Until it is, use the
ssh login below{'' if desk else ' (not set up on this hub either)'}.</p>""")
        parts.append(f"""<h2>In the hub's desktop (Thunderbird over Xpra)</h2>
<p>Thunderbird: <i>Account Settings → Account Actions → Add Mail Account</i>, enter a name, any address and the
password, then <i>Configure manually</i>:</p>{table('store', '143')}
<p class=muted>The connection stays inside the hub's own network, so no encryption is needed.</p>""")
        if imap:
            h, port = split(imap)
            if local(h):
                parts.append(f"<h2>On {esc(host)} itself</h2>{table('localhost', port, 'None', h)}"
                             "<p class=muted>Published on this machine only, without encryption.</p>")
            else:
                srv, alt = server(h)
                parts.append(f"<h2>Without encryption</h2>{table(srv, port, 'None', alt)}"
                             "<p class=muted>Passwords and mail cross the network in the clear: prefer the "
                             "SSL/TLS port.</p>")
        if desk and self.app.site.signin_opts()["ssh_signin"]:
            h, dport = split(desk)
            dsrv, dalt = server(h)
            if local(h):
                where, dsrv, dalt = f"On {esc(host)}, through the desktop's ssh login", "localhost", ""
            else:
                where = "Through the desktop's ssh login"
            alt = f" (or <code>signin@{esc(dalt)}</code>)" if dalt and dalt != dsrv else ""
            parts.append(f"""<h2>{where}</h2>
<p>With a desktop ssh key, keep this running while the mail client is open (it also prints an admin sign-in
link):</p>
<pre>ssh -p {esc(dport)} -L 1143:store:143 signin@{esc(dsrv)}</pre>{f'<p class=muted>{alt[1:]}</p>' if alt else ''}
<p>Then in the client, on the machine that runs ssh:</p>{table('localhost', '1143')}
<p class=muted>The mail travels inside the ssh connection, so the client's own connection needs no encryption.
Add <code>-L 8080:admin:8080</code> to the same command for these pages too.</p>""")
        body = (f"<h1>Mail setup: {U}</h1><p>How to read {U}'s mail with an IMAP client such as Thunderbird.</p>"
                + "".join(parts) +
                "<h2>Sending</h2><p>The hub has no outgoing (SMTP) server: send through the outgoing server of one "
                "of your outside accounts.</p><p><a href=\"/users\">Back to Users</a></p>")
        self.page(f"Mail setup: {u}", body, sess, "/users")

    def _checked_password(self, f):
        pw = f.get("password", "")
        if pw != f.get("password2", ""):
            raise ValueError("the two passwords differ")
        if len(pw) < MIN_PASSWORD:
            raise ValueError(f"passwords need at least {MIN_PASSWORD} characters")
        return pw

    def must_change(self, sess):
        return bool(sess.get("default_pw")) and bool(self.app.site.active_accounts())

    def password_page(self, sess, msg=None, code=200):
        why = ""
        if sess.get("default_pw"):
            act = self.app.site.active_accounts()
            why = ("<p>You signed in with the default password" +
                   (f" and mail accounts are fetching ({esc(', '.join(act))}): choose a new password to go on."
                    if act else ". Choose your own before any mail account fetches.") + "</p>")
        body = f"""<h1>Your password</h1>{why}<form method=post action="/password"><fieldset>
<input type=hidden name=csrf value="{esc(sess['csrf'])}">
<label><span>User</span><b>{esc(sess['user'])}</b></label>
<label><span>New password</span><input type=password name=password autocomplete=new-password required minlength={MIN_PASSWORD} autofocus></label>
<label><span>Again</span><input type=password name=password2 autocomplete=new-password required></label>
<button>Change password</button></fieldset></form>"""
        self.page("Your password", body, sess, "/password", msg, code)

    def password_save(self, f, sess):
        name = sess["user"]
        try:
            pw = self._checked_password(f)
            if pw == DEFAULT_PASSWORD:
                raise ValueError("choose a password other than the default")
            self.app.site.set_password(name, hash_password(pw))
        except (ValueError, RuntimeError) as e:
            return self.password_page(sess, ("err", str(e)), 400)
        self.app.site.password_changed(name)
        self.app.sessions.password_changed(name)
        log.info("user %s: own password changed", name)
        self.flash("/users", "ok", "Your password is changed.")

    def user_add(self, f):
        name = f.get("user", "").strip().lower()
        try:
            if name in self.app.site.users():
                raise ValueError(f"{name} already exists")
            self.app.site.set_password(name, hash_password(self._checked_password(f)))
        except (ValueError, RuntimeError) as e:
            return self.flash("/users", "err", str(e))
        log.info("user %s added", name)
        self.flash("/users", "ok", f"Added {name}.")

    def user_passwd(self, f):
        name = f.get("user", "")
        try:
            if name not in self.app.site.users():
                raise ValueError(f"no user {name}")
            self.app.site.set_password(name, hash_password(self._checked_password(f)))
        except (ValueError, RuntimeError) as e:
            return self.flash("/users", "err", str(e))
        self.app.site.password_changed(name)
        self.app.sessions.password_changed(name)
        log.info("user %s: password changed", name)
        self.flash("/users", "ok", f"Password for {name} changed.")

    def user_delete(self, f, sess):
        name = f.get("user", "")
        try:
            if f.get("confirm") != "yes":
                raise ValueError("tick 'sure' to delete a user")
            if name == sess["user"]:
                raise ValueError("you cannot delete the user you are signed in as")
            used = [a.get("name") for a, _ in self.app.site.accounts() if a.get("deliver") == name]
            if used:
                raise ValueError(f"accounts deliver to {name}: {', '.join(used)}; change them first")
            self.app.site.delete_user(name)
        except (ValueError, OSError) as e:
            return self.flash("/users", "err", str(e))
        log.info("user %s deleted", name)
        self.flash("/users", "ok", f"Deleted {name}; its mail is kept.")

    # --- accounts
    def accounts_page(self, sess):
        rows = ""
        for a, src in self.app.site.accounts():
            n = a.get("name", "?")
            if "error" in a:
                rows += f"<tr><td>{esc(n)}</td><td colspan=4 class=err>{esc(src)}: {esc(a['error'])}</td></tr>"
                continue
            state = "on" if a.get("enabled", True) else "<span class=muted>off</span>"
            edit = (f'<a href="/accounts/edit?name={urllib.parse.quote(n)}">edit</a>' if src != "fetch.toml"
                    else '<span class=muted>in fetch.toml</span>')
            rows += (f"<tr><td><b>{esc(n)}</b></td><td>{esc(a.get('username', ''))} @ {esc(a.get('host', ''))}</td>"
                     f"<td>{esc(', '.join(a.get('folders', ['INBOX'])))}</td><td>{esc(a.get('deliver', 'route'))}</td>"
                     f"<td>{state}</td><td>{edit}</td></tr>")
        body = f"""<h1>Outside mail accounts</h1>
<table><tr><th>Account</th><th>Login</th><th>Folders</th><th>Delivers to</th><th>Fetching</th><th></th></tr>
{rows or '<tr><td colspan=6>No accounts yet.</td></tr>'}</table>
<p class=muted>The fetcher picks up a change within a few seconds. <a href="/accounts/edit">Add an account</a>
· <a href="/accounts/import">Import from Thunderbird</a> · <a href="/relay">Thunderbird relay</a>{' · <a href="/accounts/google">Google sign-in</a>'
                                                            if self.app.site.google_cfg() else ''}</p>"""
        self.page("Accounts", body, sess, "/accounts", self.msg_from_query())

    # --- Google sign-in
    def google_page(self, sess, msg=None, code=200):
        cfg = self.app.site.google_cfg()
        port = (self.headers.get("Host", "").rpartition(":")[2] or "8080")
        state = ("<p class=ok>Set up: client <code>" + esc(cfg["client_id"]) + "</code>" +
                 ("" if cfg.get("client_secret") else " (no secret stored yet)") + ".</p>") if cfg else ""
        body = f"""<h1>Google sign-in</h1>{state}
<p>For Gmail accounts that cannot have an app password. Google needs an OAuth client of your own (free):</p>
<ol>
<li>At <a href="https://console.cloud.google.com/projectcreate" target=_blank rel=noopener>Google Cloud console</a>, make a project (any name).</li>
<li><a href="https://console.cloud.google.com/auth/branding" target=_blank rel=noopener>Google Auth Platform → Branding</a>:
 app name (say <i>mailhub</i>), your address; <b>Audience</b>: External, and add your Gmail address under <b>Test users</b>.</li>
<li><a href="https://console.cloud.google.com/auth/clients" target=_blank rel=noopener>Clients → Create client</a>:
 type <b>Desktop app</b>. Copy its client ID and secret into the form below.</li>
</ol>
<p class=muted>While the app's audience is in testing, Google ends the sign-in after 7 days: sign in again then
(open the account → Sign in again). Google returns to this computer's own address, so sign in
from a browser on the hub's machine (http://127.0.0.1:{esc(port)}/) or in the desktop.</p>
<form method=post action="/accounts/google/save"><fieldset>
<input type=hidden name=csrf value="{esc(sess['csrf'])}">
<label><span>Client ID</span><input type=text name=client_id value="{esc(cfg.get('client_id', ''))}" required size=60 autocomplete=off></label>
<label><span>Client secret</span><input type=password name=client_secret autocomplete=new-password>
 <span class=muted>{'leave empty to keep the stored one' if cfg.get('client_secret') else ''}</span></label>
<button>Save</button></fieldset></form>""" + ("" if not cfg else f"""
<h2>Remove</h2><form method=post action="/accounts/google/remove"><input type=hidden name=csrf value="{esc(sess['csrf'])}">
<label class=inline><input type=checkbox name=confirm value=yes> sure</label> <button>Forget this client</button>
<p class=muted>Accounts using OAuth2 stop fetching until they are switched to a normal password.</p></form>""")
        self.page("Google sign-in", body, sess, "/accounts", msg, code)

    def google_save(self, f):
        cid = f.get("client_id", "").strip()
        sec = f.get("client_secret", "").strip()
        if not re.match(r"^[A-Za-z0-9._-]{8,200}$", cid):
            return self.flash("/accounts/google", "err", "that does not look like a client ID")
        if any(c in sec for c in "\r\n\"\\"):
            return self.flash("/accounts/google", "err", "that does not look like a client secret")
        try:
            self.app.site.save_google(cid, sec or None)
        except OSError as e:
            return self.flash("/accounts/google", "err", f"cannot save: {e}")
        log.info("Google sign-in client set")
        self.flash("/accounts/google", "ok", "Saved. Now open a Gmail account, choose Authentication: OAuth2 and click Save.")

    def google_remove(self, f):
        if f.get("confirm") != "yes":
            return self.flash("/accounts/google", "err", "tick sure to forget the client")
        try:
            self.app.site.remove_google()
        except OSError as e:
            return self.flash("/accounts/google", "err", f"cannot remove: {e}")
        log.info("Google sign-in client removed")
        self.flash("/accounts", "ok", "Google client forgotten; OAuth2 is no longer offered.")

    def loopback_base(self):
        """http://127.0.0.1:PORT as the browser used it, or None if not this machine's own address."""
        host = self.headers.get("Host", "")
        name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
        if name in ("127.0.0.1", "localhost", "[::1]"):
            return f"http://{host}"
        return None

    def google_start(self, sess, a, existing):
        site = self.app.site
        cfg = site.google_cfg()
        editing = existing is not None
        if not cfg or not cfg.get("client_secret"):
            return self.flash("/accounts/google", "err",
                              "OAuth2 needs this one-time setup first; then save the account again.")
        base = self.loopback_base()
        if not base:
            return self.account_page(sess, a["name"] if editing else None, values=a, msg=(
                "err", "Google only returns to this computer's own address: open the admin page at "
                       "http://127.0.0.1:PORT/ (or in the desktop) and sign in from there."))
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(24)
        redirect = base + "/oauth/google/callback"
        sess["oauth"] = {"state": state, "verifier": verifier, "redirect": redirect, "account": a,
                         "until": time.time() + 600}
        q = {"client_id": cfg["client_id"], "redirect_uri": redirect, "response_type": "code",
             "scope": GOOGLE_SCOPE, "access_type": "offline", "prompt": "consent", "state": state,
             "code_challenge": challenge, "code_challenge_method": "S256", "login_hint": a["username"]}
        log.info("account %s: Google sign-in started", a["name"])
        self.redirect(cfg["auth_uri"] + "?" + urllib.parse.urlencode(q))

    def google_callback(self, sess):
        q = self.query()
        o = sess.pop("oauth", None)
        if not o or o["until"] < time.time() or not secrets.compare_digest(q.get("state", ""), o["state"]):
            return self.flash("/accounts", "err", "That Google sign-in was not started here, or took too long; start it again.")
        a = o["account"]
        if q.get("error"):
            return self.flash("/accounts/edit", "err", f"Google sign-in not done: {q['error']}", name=a["name"])
        site = self.app.site
        try:
            r = google_token_request(site.google_cfg(), {"grant_type": "authorization_code", "code": q.get("code", ""),
                                                         "code_verifier": o["verifier"], "redirect_uri": o["redirect"]})
        except (GoogleAuthError, OSError, ValueError) as e:
            return self.flash("/accounts/edit", "err", f"Google sign-in failed: {e}", name=a["name"])
        refresh = r.get("refresh_token")
        if not refresh:
            return self.flash("/accounts/edit", "err", "Google gave no lasting sign-in; click Save to try again.",
                              name=a["name"])
        who = jwt_claims(r.get("id_token", "")).get("email", "")
        if who and who.lower() != a["username"].lower():
            return self.flash("/accounts/edit", "err", f"Signed in to Google as {who}, but the account's login is "
                              f"{a['username']}: nothing saved. Click Save and pick {a['username']}.", name=a["name"])
        a = dict(a, auth="google")
        if not sess.get("default_pw"):
            a["enabled"] = True
        try:
            site.save_account(a, refresh)
        except OSError as e:
            return self.flash("/accounts", "err", f"cannot save: {e}")
        log.info("account %s: signed in with Google", a["name"])
        kind, text = self.google_test(a)
        if kind == "ok":
            text = "Signed in with Google and tested: " + text + "." + (
                " The fetcher starts within a few seconds." if a["enabled"] else
                " Change the default admin password, then tick Fetching on and Save.")
        else:
            text = "Google sign-in stored, but the test failed: " + text
        self.flash("/accounts/edit", kind, text, name=a["name"])

    def google_test(self, a):
        """Sign in to the account's IMAP server with its stored Google sign-in: (kind, message)."""
        site = self.app.site
        try:
            with open(site.secret_path(a["name"]), encoding="utf-8") as fh:
                tok = google_access_token(site.google_cfg(), fh.read().strip())
            folders = imap_login(a["host"], a.get("port", 993 if a["tls"] == "ssl" else 143),
                                 a["username"], None, a["tls"], a.get("tls_verify", True), True,
                                 oauth_token=tok)
            return "ok", f"{a['username']} reached {a['host']}. Folders: " + ", ".join(folders[:40])
        except Exception as e:
            return "err", f"Sign-in failed: {e}"

    # --- the Thunderbird relay
    def relay_servers(self):
        """[(profile, server dict)] the desktop's Thunderbird can relay (not the hub's own accounts)."""
        out = []
        for label, pj in self.desktop_profiles():
            try:
                with open(pj, encoding="utf-8", errors="replace") as fh:
                    servers = parse_tb_prefs(fh.read())
            except OSError as e:
                log.info("cannot read %s: %s", pj, e)
                continue
            out += [(label, sv) for sv in servers if sv["host"] != RELAY_HUB_HOST]
        return out

    @staticmethod
    def relay_status():
        try:
            with open(os.path.join(DESKTOP_HOME, ".mailhub-relay-status"), encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            return None
        n = 0
        while n < len(lines) and re.match(r"^[a-z]+=", lines[n]):
            n += 1
        st = dict(ln.split("=", 1) for ln in lines[:n])
        st["report"] = lines[n:]
        return st

    @staticmethod
    def tbwatch_status():
        """What mailhub-tbwatch (the desktop's delivery of Thunderbird's messages) last reported."""
        try:
            with open(os.path.join(DESKTOP_HOME, ".mailhub-tbwatch-status"), encoding="utf-8") as f:
                return dict(ln.split("=", 1) for ln in f.read().splitlines() if "=" in ln)
        except OSError:
            return None

    def relay_page(self, sess, msg=None):
        site = self.app.site
        current = {(r.get("profile"), r.get("server")): r.get("deliver") for r in site.relays()}
        users = site.users()
        rows = ""
        servers = self.relay_servers()
        for i, (profile, sv) in enumerate(servers):
            cur = current.get((profile, sv["key"]), "")
            opts = "<option value=''>off</option>" + "".join(
                f"<option value='{esc(u)}'{' selected' if u == cur else ''}>{esc(u)}</option>" for u in users)
            rows += (f"<tr><td><b>{esc(sv['label'] or sv['email'] or sv['host'])}</b></td>"
                     f"<td>{esc(sv['username'])} @ {esc(sv['host'])}</td>"
                     f"<td><input type=hidden name=s{i} value='{esc(profile)}/{esc(sv['key'])}'>"
                     f"<select name=d{i}>{opts}</select></td></tr>")
        st = self.relay_status()
        want = hashlib.sha256(open(site.relay_path(), "rb").read()).hexdigest()[:16] \
            if os.path.exists(site.relay_path()) else None
        if want is None:
            status = ""
        elif st and st.get("applied") == want:
            status = (f'<p class="{"ok" if st.get("ok") == "1" else "err"}">Applied in the desktop at '
                      f'{esc(st.get("when", "?"))}.</p>' +
                      ("<pre>" + esc("\n".join(st["report"])) + "</pre>" if st["report"] else ""))
        else:
            status = "<p class=muted>Waiting for the desktop to apply it (a few seconds; Thunderbird restarts).</p>"
        tw = self.tbwatch_status()
        if tw and want is not None:
            status += (f"<p>Delivered to the hub so far: {esc(tw.get('delivered', '0'))} messages"
                       + (f"; the last at {esc(tw['last'])}" if tw.get("last") else "") + ".</p>"
                       + (f"<p class=err>Last delivery failed: {esc(tw['error'])}</p>" if tw.get("error") else ""))
        table = (f"<table><tr><th>Thunderbird account</th><th>Login</th><th>New mail to</th></tr>{rows}</table>"
                 if rows else "<p class=muted>No mail accounts in the desktop's Thunderbird yet.</p>")
        body = f"""<h1>Thunderbird relay</h1>
<p>The desktop's Thunderbird is already signed in to these accounts. Choose a hub user for one and
Thunderbird keeps that account's mail on the desktop one file per message (the last 90 days of every
folder); each message it stores is delivered to the hub user, into the folder of the same name (Gmail's
Sent Mail to Sent; All Mail, Important, Starred, Spam, Trash and Drafts are left out). Nothing is set up at
the provider.</p>
<form method=post action="/relay/save"><fieldset><input type=hidden name=csrf value="{esc(sess['csrf'])}">
<input type=hidden name=n value={len(servers)}>{table}
<p><button>Save</button></p></fieldset></form>{status}
<p class=muted>After saving, Thunderbird restarts in the desktop and downloads the account's last 90 days
again (the copies it kept before are removed). That history is delivered once, marked
<code>X-Mailhub-Backfill: yes</code> when it is more than a day old; new mail follows within seconds of
Thunderbird receiving it. Thunderbird must be running in the desktop for mail to arrive this way.</p>"""
        self.page("Thunderbird relay", body, sess, "/accounts", msg)

    def relay_save(self, f, sess):
        if sess.get("default_pw"):
            return self.flash("/password", "err", "Change the default admin password before mail is relayed.")
        site = self.app.site
        known = {(p, sv["key"]): sv for p, sv in self.relay_servers()}
        users = set(site.users())
        relays = []
        try:
            n = int(f.get("n", "0"))
        except ValueError:
            n = 0
        for i in range(min(n, 200)):
            profile, _, key = f.get(f"s{i}", "").rpartition("/")
            deliver = f.get(f"d{i}", "")
            if not deliver:
                continue
            if (profile, key) not in known or deliver not in users:
                return self.flash("/relay", "err", "that account or user is not known; reload the page")
            sv = known[(profile, key)]
            relays.append({"profile": profile, "server": key, "deliver": deliver,
                           "label": sv["label"] or sv["email"] or sv["host"]})
        try:
            site.save_relays(relays)
        except OSError as e:
            return self.flash("/relay", "err", f"cannot save: {e}")
        log.info("relay: %s", ", ".join(f"{r['label']} -> {r['deliver']}" for r in relays) or "off")
        self.flash("/relay", "ok", "Saved." + ("" if relays else " Nothing is relayed."))

    # --- the users' filters
    def rules_page(self, sess, msg=None):
        site = self.app.site
        csrf = esc(sess["csrf"])
        R = rules_engine()
        sources = desktop_filter_sources()
        srcs = site.rules_sources()
        sections = ""
        for user in site.users():
            src = srcs.get(user, {})
            path = site.rules_path(user)
            if src.get("kind") == "desktop":
                lab = sources.get((src.get("profile"), src.get("server")), (src.get("label", "?"),))[0]
                where = f"followed from the desktop's Thunderbird: {esc(lab)}"
            elif src.get("kind") == "upload":
                where = f"uploaded ({esc(src.get('name', 'msgFilterRules.dat'))}, {esc(src.get('when', ''))})"
            elif src.get("kind") == HUB_FILTERS_KIND:
                where = f"edited in the desktop's Thunderbird (account <b>Hub filters: {esc(user)}</b>)"
            else:
                where = "none"
            if src.get("kind") != "desktop":
                where += (f"<br><span class=muted>In the desktop's Thunderbird: Tools → Message Filters, "
                          f"filters for <b>Hub filters: {esc(user)}</b>; what is saved there is used here "
                          f"within seconds.</span>")
            report = ""
            if os.path.exists(path) and R:
                try:
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        filters = R.parse_filters(fh.read())
                    active = sum(1 for x in filters if x.enabled and x.incoming)
                    probs = [(x.name, pr) for x in filters if x.enabled and x.incoming for pr in x.problems]
                    report = f"<p>{len(filters)} filters, {active} of them run on new mail.</p>"
                    if probs:
                        report += (f"<details><summary>{len(probs)} cannot run here</summary><ul>"
                                   + "".join(f"<li><b>{esc(n)}</b>: {esc(pr)}</li>" for n, pr in probs)
                                   + "</ul></details>")
                except OSError as e:
                    report = f"<p class=err>Cannot read the filters: {esc(e)}</p>"
            try:
                with open(os.path.join(site.rules_dir(), f"{user}.log"), encoding="utf-8", errors="replace") as fh:
                    recent = fh.read().splitlines()[-8:]
            except OSError:
                recent = []
            if recent:
                report += "<p class=muted>Last done:</p><pre>" + esc("\n".join(recent)) + "</pre>"
            opts = "<option value=''>choose an account</option>" + "".join(
                f"<option value='{esc(p)}/{esc(k)}'{' selected' if (p, k) == (src.get('profile'), src.get('server')) else ''}>"
                f"{esc(lab)}</option>" for (p, k), (lab, _) in sources.items())
            follow = (f'''<form method=post action="/rules/follow" class=inline><input type=hidden name=csrf value="{csrf}">
<input type=hidden name=user value="{esc(user)}"><select name=src>{opts}</select> <button>Follow</button></form>'''
                      if sources else "<span class=muted>No Thunderbird account in the desktop.</span>")
            upload = f'''<form method=post action="/rules/upload" enctype="multipart/form-data" class=inline>
<input type=hidden name=csrf value="{csrf}"><input type=hidden name=user value="{esc(user)}">
<input type=file name=rules accept=".dat" required> <button>Upload</button></form>'''
            remove = (f'''<form method=post action="/rules/remove" class=inline><input type=hidden name=csrf value="{csrf}">
<input type=hidden name=user value="{esc(user)}"> <label class=inline><input type=checkbox name=confirm value=yes> sure</label>
<button>No filters</button></form>''' if src or os.path.exists(path) else "")
            sections += (f"<h2>{esc(user)}</h2><p>Filters: {where}</p>{report}"
                         f"<p>From a desktop account: {follow}</p><p>Or a file: {upload}</p><p>{remove}</p>")
        body = f"""<h1>Rules</h1>
<p>Each user's Thunderbird message filters run here, on every new message in the user's Inbox, as
Thunderbird runs them: in order, those for incoming mail; Move to folder ends a message's filtering, as does
Stop execution. FiltaQuilla's conditions work (regular expressions on the subject, headers, body and
attachment names). Folders named in the filters are the folders of the same name here, made if missing.</p>
<p class=muted>Edit the filters in the desktop's Thunderbird (Tools → Message Filters): each user has an account
there, <b>Hub filters: USER</b>, holding the user's filters (it never gets mail, so Thunderbird does not run them
itself; its folders are the user's folders here). Changes saved there are used here within seconds; a file uploaded
here shows there after Thunderbird is started again, which happens by itself. FiltaQuilla is installed there, and
the tags <b>Agent</b> and <b>Agent draft</b> are in its tag list. <b>Follow</b> instead
keeps a user's filters in step with another account in the desktop's Thunderbird (checked every few seconds);
<b>Upload</b> takes a copy of a <code>msgFilterRules.dat</code> from any Thunderbird (it is in the account's folder
in the profile, e.g. <code>ImapMail/mail.example.com/</code>). Filters already there run on new mail only.
Thunderbird's own Reply and Forward actions are not run here; a filter that tags a message <b>Agent</b> hands it
to the mail agent (see <a href="/agent">Agent</a>).</p>
{sections or '<p class=muted>No users yet.</p>'}"""
        self.page("Rules", body, sess, "/rules", msg)

    # --- the mail agent
    def agent_page(self, sess, msg=None):
        site = self.app.site
        csrf = esc(sess["csrf"])
        hidden = f'<input type=hidden name=csrf value="{csrf}">'
        # Claude (the desktop's mailhub-agent)
        st = spool_json("status", "agent.json")
        if not st:
            claude = ("<p class=err>The desktop has not reported on the agent: is the desktop running? "
                      "(The agent runs there.)</p>")
        else:
            a = st.get("auth") or {}
            who = " ".join(str(x) for x in (a.get("email"), a.get("subscriptionType") and f"({a['subscriptionType']})") if x)
            if st.get("signed_in"):
                claude = f"<p class=ok>Claude Code is signed in{(' as ' + esc(who)) if who else ''}.</p>"
            else:
                claude = ("<p class=err>Claude Code is not signed in"
                          + (f": {esc(a.get('error'))}" if a.get("error") else "") + ". Messages for the agent wait"
                          " until it is.</p>")
            claude += (f"<p class=muted>{esc(st.get('version') or 'Claude Code')}; answered {st.get('answered', 0)},"
                       f" failed {st.get('failed', 0)} since the desktop started; {st.get('queued', 0)} waiting.</p>")
            last = st.get("last") or {}
            if last:
                claude += (f"<p class=muted>Last: {esc(last.get('when'))} "
                           + (esc(f"{last.get('action')}: {last.get('reason') or ''}") if last.get("ok")
                              else f"<span class=err>{esc(last.get('error'))}</span>") + "</p>")
        claude += f'''<form method=post action="/agent/login">{hidden}<button>Sign in Claude</button>
<span class=muted>opens the sign-in window in the Thunderbird desktop (attach to it with Xpra first), with
your Claude subscription; Firefox there opens for the sign-in.</span></form>'''
        # Thunderbird sending (the desktop's mailhub-tbsend + the add-on)
        ts = spool_json("status", "tbsend.json")
        if not ts:
            sending = "<p class=err>The desktop has not reported on sending.</p>"
        else:
            age = ago(ts.get("addon_polled"))
            if age is None:
                sending = "<p class=err>Thunderbird's Mail hub sender add-on has not been heard from.</p>"
            elif age > 120:
                sending = (f"<p class=err>Thunderbird's Mail hub sender add-on was last heard from "
                           f"{int(age // 60)} minutes ago: is Thunderbird running?</p>")
            else:
                sending = "<p class=ok>Thunderbird is sending (the Mail hub sender add-on is running).</p>"
            sending += (f"<p class=muted>Sent {ts.get('sent', 0)}, failed {ts.get('failed', 0)} since the desktop started;"
                        f" {ts.get('queued', 0)} waiting.</p>")
            last = ts.get("last") or {}
            if last:
                sending += (f"<p class=muted>Last: {esc(last.get('when'))} {esc(', '.join(last.get('to') or []))} "
                            f"{esc(last.get('subject'))}: " + ("sent" if last.get("ok") else
                                                              f"<span class=err>{esc(last.get('error'))}</span>") + "</p>")
        # drafts waiting for approval
        drafts = []
        for path in sorted(glob.glob(os.path.join(SPOOL, "drafts", "*.json")), key=os.path.getmtime):
            d = spool_json("drafts", os.path.basename(path))
            if isinstance(d, dict):
                drafts.append(d)
        dhtml = ""
        # the one a request for approval by email points at comes first, at the top of the page
        asked = self.query().get("draft", "")
        first = [d for d in drafts if asked and d.get("id") == asked]
        drafts = first + [d for d in drafts if d not in first]
        if asked and not first:
            msg = msg or ("err", "That one is not waiting any more: it was done or discarded (the Rules log says).")
        for d in drafts:
            o = d.get("original") or {}
            if d.get("post_at"):
                d["reason"] = (f"Held until {d.get('post_at_local')}, as {d.get('scheduled_by')} answered by email "
                               f"(Post it / Send does it now). " + str(d.get("reason") or ""))
            if d.get("kind") == "site":
                url = str(d.get("url") or "")
                link = (f'<a href="{esc(url)}" target=_blank rel=noopener>{esc(url[:90])}</a>'
                        if url.startswith("https://") else esc(url))
                dhtml += f'''<div class=card><form method=post action="/agent/draft">{hidden}
<input type=hidden name=id value="{esc(d.get('id'))}">
<p><b>{esc(d.get('user'))}</b>: on {esc(d.get('site'))}, <b>{esc(d.get('label') or d.get('action'))}</b> {link}<br>
<span class=muted>From the message from {esc(o.get('from'))}, {esc(o.get('date'))}: {esc(o.get('subject'))}.
{esc(d.get('reason') or '')}</span></p>
<textarea name=body rows=6 cols=90>{esc(d.get('text'))}</textarea><br>
<button name=op value=send>Post it</button> <button name=op value=discard>Discard</button>
<span class=muted>posted in your name by the desktop's browser</span></form></div>'''
                continue
            dhtml += f'''<div class=card><form method=post action="/agent/draft">{hidden}
<input type=hidden name=id value="{esc(d.get('id'))}">
<p><b>{esc(d.get('user'))}</b>: to {esc(', '.join(d.get('to') or []))} — <b>{esc(d.get('subject'))}</b><br>
<span class=muted>In reply to {esc(o.get('from'))}, {esc(o.get('date'))}. {esc(d.get('reason') or '')}</span></p>
<textarea name=body rows=10 cols=90>{esc(d.get('body'))}</textarea><br>
<button name=op value=send>Send</button> <button name=op value=discard>Discard</button></form></div>'''
        # per user
        sections = ""
        for user in site.users():
            cfg = site.agent_cfg(user) or {}
            on = cfg.get("enabled", False) if cfg else False
            addrs = cfg.get("addresses") or relayed_addresses(site, user)
            model = cfg.get("model", "opus")
            mopts = "".join(f"<option{' selected' if m == model else ''}>{m}</option>" for m in AGENT_MODELS)
            rules = site.agent_rules(user)
            rtable = ""
            for i, r in enumerate(rules):
                conds = f" {'or' if r.get('match') == 'any' else 'and'} ".join(
                    f"{c.get('field')} {c.get('op')} “{c.get('value')}”" for c in r.get("conditions", []))
                what = {"file": f"file in {r.get('folder')}", "canned reply": "fixed reply"}.get(r.get("action"), r.get("action"))
                text = (f"<details><summary>reply text</summary><pre>{esc(r.get('reply_text'))}</pre></details>"
                        if r.get("reply_text") else "")
                rtable += (f"<tr><td>{esc(r.get('name'))}</td><td>{esc(conds)}</td><td>{esc(what)}{text}</td>"
                           f"<td>{r.get('hits', 0)}</td><td class=muted>{esc(r.get('created', ''))}</td><td>"
                           f'<form method=post action="/agent/rule-delete" class=inline>{hidden}'
                           f'<input type=hidden name=user value="{esc(user)}"><input type=hidden name=n value="{i}">'
                           f'<input type=hidden name=name value="{esc(r.get("name"))}"><button>Delete</button></form></td></tr>')
            if rtable:
                rtable = ("<table><tr><th>Rule</th><th>If</th><th>Then</th><th>Used</th><th>Added</th><th></th></tr>"
                          + rtable + "</table>")
            else:
                rtable = "<p class=muted>The agent has added no rules yet.</p>"
            try:
                with open(os.path.join(site.rules_dir(), f"{user}.log"), encoding="utf-8", errors="replace") as fh:
                    recent = [l for l in fh.read().splitlines() if "agent" in l][-10:]
            except OSError:
                recent = []
            log_html = ("<p class=muted>Last done:</p><pre>" + esc("\n".join(recent)) + "</pre>") if recent else ""
            sections += f'''<h2>{esc(user)}</h2>
<form method=post action="/agent/save">{hidden}<input type=hidden name=user value="{esc(user)}">
<p><label><input type=checkbox name=enabled value=yes{' checked' if on else ''}> The agent answers {esc(user)}'s
mail tagged Agent</label></p>
<p>What the agent should know and do (who it answers for, what it may say, how to sign):<br>
<textarea name=instructions rows=10 cols=90>{esc(cfg.get('instructions', ''))}</textarea></p>
<p>The user's own addresses (never answered): <input name=addresses size=60 value="{esc(', '.join(addrs))}"></p>
<p>At most <input name=hourly_limit size=3 value="{esc(cfg.get('hourly_limit', 20))}"> messages an hour to the agent,
and <input name=sort_hourly_limit size=3 value="{esc(cfg.get('sort_hourly_limit', 60))}"> to sort (Agent-sort).
Model: <select name=model>{mopts}</select></p>
<p><label><input type=checkbox name=jobs value=yes{' checked' if cfg.get('jobs') else ''}> Track job offers</label>:
the agent keeps a register of the jobs offered and tells the same job from several agencies
(<a href="/agent/jobs?user={esc(user)}">Jobs</a>, {len(site.agent_jobs(user))} so far).</p>
<p>Ask for approval by email: <input name=approvers size=60 value="{esc(', '.join(cfg.get('approvers') or []))}">
<span class=muted>(addresses; empty: only on this page)</span><br>
Sent from <input name=approval_from size=40 value="{esc(cfg.get('approval_from', ''))}"> <span class=muted>(an
address of the Thunderbird account relayed to {esc(user)}; empty: its first)</span>,
times in <input name=timezone size=22 value="{esc(cfg.get('timezone') or 'UTC')}"> <span class=muted>(as
America/Los_Angeles)</span><br>
<span class=muted>Each thing waiting for approval is mailed to them in a message of its own, with the text that would
go out; they answer in their own words (yes, no, post it at midnight, say this instead...) or change the text in their
reply, the agent reads the answer, does it, and tells them what was done. Without an
answer it is sent again a day later.</span></p>
<p>Tell about LinkedIn connection requests, accepted invitations and messages by email:
<input name=alerts size=50 value="{esc(', '.join(cfg.get('alerts') or []))}"> <span class=muted>(addresses; empty:
nobody)</span>, except from <input name=alerts_skip size=30 value="{esc(', '.join(cfg.get('alerts_skip') or []))}">
<span class=muted>(people's names, with commas between)</span></p>
<p><button>Save</button></p></form>
<h3>The agent's rules</h3>{rtable}{log_html}'''
        expanding = expand_card()
        waiting = f"<h2>Waiting for approval</h2>{dhtml or '<p class=muted>Nothing waiting.</p>'}"
        body = f"""<h1>Agent</h1>{waiting if first else ''}
<p>The mail agent answers mail for you, with Claude (Claude Code in the Thunderbird desktop, signed in with your
own Claude subscription). Hand it mail with a filter in Thunderbird (Rules): as the last filter, <i>Match all
messages</i>, action <i>Tag message</i> with the tag <b>Agent</b> (the agent may send its reply) or
<b>Agent-draft</b> (every reply waits below for your approval). Even with Agent, Claude holds a reply for approval
when it is not sure.</p>
<p class=muted>Before asking Claude, the agent's own rules are tried: it adds one when a kind of mail recurs (leave it
for you, file it, or always send the same reply), so those cost nothing. It never answers old mail fetched as
history, mailing lists or bulk mail, automatic mail and bounces, no-reply addresses or your own addresses, a sender
it answered in the last day, or more than the hourly limit. Claude gets no tools: it reads the message and says what
to do; the hub only replies to the sender, files or tags the message, or adds a rule, and, for mail
expanded from a site (below), comments on the post or replies in the thread there, in your name. Replies go out through the
desktop's Thunderbird, from the account the message came in on, and are filed in its Sent folder.</p>
<h2>Claude</h2>{claude}
<h2>Sending</h2>{sending}
<h2>Expanding links</h2>{expanding}
{'' if first else waiting}
{sections or '<p class=muted>No users yet.</p>'}"""
        self.page("Agent", body, sess, "/agent", msg)

    def jobs_page(self, sess):
        """The jobs the agent has seen offered (Track job offers), with who offered each."""
        user = self.query().get("user", "")
        if user not in self.app.site.users():
            return self.flash("/agent", "err", "no such user")
        jobs = sorted(self.app.site.agent_jobs(user), key=lambda j: j.get("last", ""), reverse=True)
        rows = ""
        for j in jobs:
            srcs = [x for x in j.get("sources", []) if isinstance(x, dict)]
            miss = [k for k, n in (("rate", "rate"), ("job_id", "job id"), ("client", "end client")) if not j.get(k)]
            where = " · ".join(x for x in (j.get("location"), j.get("work_mode"),
                                           "needs relocating" if j.get("relocation") else "") if x)
            offers = "".join(
                f"<li>{esc((x.get('when') or '')[:10])} {esc(x.get('agency') or x.get('from'))}"
                f"{(' (' + esc(x.get('recruiter')) + ')') if x.get('recruiter') else ''}: {esc(x.get('subject'))}"
                f"{(' — rate ' + esc(x.get('rate'))) if x.get('rate') else ''}"
                f"{(' — id ' + esc(x.get('job_id'))) if x.get('job_id') else ''}</li>" for x in srcs)
            state = ("<span class=ok>rate, id and client given</span>" if not miss
                     else "<span class=muted>missing " + esc(", ".join(miss)) + "</span>")
            rows += (f"<tr><td>{esc(j.get('id'))}</td><td><b>{esc(j.get('title'))}</b><br>{esc(j.get('client') or '')}</td>"
                     f"<td>{esc(where)}</td><td>{esc(j.get('rate') or '')}<br>{esc(j.get('kind') or '')}"
                     f" {esc(j.get('duration') or '')}</td><td>{esc(j.get('job_id') or '')}</td>"
                     f"<td>{len(srcs)}<details><summary>who</summary><ul>{offers}</ul></details></td>"
                     f"<td>{state}</td></tr>")
        table = ("<table><tr><th>Job</th><th>Title, client</th><th>Where</th><th>Rate, kind</th><th>Client's id</th>"
                 "<th>Offers</th><th></th></tr>" + rows + "</table>") if rows else \
            "<p class=muted>No jobs recorded yet.</p>"
        cfg = self.app.site.agent_cfg(user) or {}
        note = "" if cfg.get("jobs") else ("<p class=err>Track job offers is off for this user "
                                           "(<a href=\"/agent\">Agent</a>): nothing new is recorded.</p>")
        body = (f"<h1>Jobs: {esc(user)}</h1><p>The jobs the agent has seen offered, newest first. One job offered by "
                f"several agencies is one row, with each offer under <i>who</i>.</p>{note}{table}"
                f"<p><a href=\"/agent\">Back to Agent</a></p>")
        self.page(f"Jobs: {user}", body, sess, "/agent")

    def agent_save(self, f):
        try:
            user = self._rules_user(f)
            addrs = [a.strip().lower() for a in re.split(r"[,\s]+", f.get("addresses", "")) if a.strip()]
            bad = [a for a in addrs if not re.match(r"^[^@\s]+@[^@\s]+$", a)]
            if bad:
                raise ValueError(f"not an address: {bad[0]}")
            try:
                limit = int(f.get("hourly_limit", "20"))
            except ValueError:
                raise ValueError("the hourly limit is a number")
            if not 1 <= limit <= 200:
                raise ValueError("the hourly limit is 1 to 200")
            model = f.get("model", "opus")
            if model not in AGENT_MODELS:
                raise ValueError("choose a model")
            instr = f.get("instructions", "").replace("\r\n", "\n").strip()
            if len(instr) > 20000:
                raise ValueError("the instructions are too long (20000 characters at most)")
            on = f.get("enabled") == "yes"
            approvers = [a.strip().lower() for a in re.split(r"[,\s]+", f.get("approvers", "")) if a.strip()]
            sender = f.get("approval_from", "").strip().lower()
            for a in approvers + ([sender] if sender else []):
                if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", a):
                    raise ValueError(f"not an address: {a}")
            if len(approvers) > 10:
                raise ValueError("at most 10 approvers")
            alerts = [a.strip().lower() for a in re.split(r"[,\s]+", f.get("alerts", "")) if a.strip()]
            for a in alerts:
                if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", a):
                    raise ValueError(f"not an address: {a}")
            if len(alerts) > 10:
                raise ValueError("at most 10 addresses for alerts")
            skip = [" ".join(x.split()) for x in f.get("alerts_skip", "").split(",") if x.strip()][:50]
            tz = f.get("timezone", "").strip() or "UTC"
            try:
                zoneinfo.ZoneInfo(tz)
            except (zoneinfo.ZoneInfoNotFoundError, ValueError):
                raise ValueError(f"not a time zone: {tz} (as America/Los_Angeles, Europe/London, UTC)")
            try:
                sort_limit = int(f.get("sort_hourly_limit", "60") or "60")
            except ValueError:
                raise ValueError("the sorting limit is a number")
            if not 1 <= sort_limit <= 500:
                raise ValueError("the sorting limit is 1 to 500")
            cfg = {"enabled": on, "instructions": instr, "addresses": addrs, "hourly_limit": limit, "model": model,
                   "approvers": approvers, "timezone": tz, "sort_hourly_limit": sort_limit,
                   "jobs": f.get("jobs") == "yes"}
            if sender:
                cfg["approval_from"] = sender
            if alerts:
                cfg["alerts"] = alerts
            if skip:
                cfg["alerts_skip"] = skip
            self.app.site.save_agent_cfg(user, cfg)
        except (ValueError, OSError) as e:
            return self.flash("/agent", "err", str(e))
        log.info("agent: settings saved for %s (%s)", user, "on" if on else "off")
        self.flash("/agent", "ok", f"Saved. The agent {'answers' if on else 'does not answer'} {user}'s mail tagged Agent.")

    def agent_login(self):
        try:
            os.makedirs(os.path.join(SPOOL, "status"), exist_ok=True)
            with open(os.path.join(SPOOL, "status", "claude-login-request"), "w") as fh:
                fh.write(time.strftime("%Y-%m-%dT%H:%M:%SZ\n", time.gmtime()))
            os.chmod(os.path.join(SPOOL, "status", "claude-login-request"), 0o666)
        except OSError as e:
            return self.flash("/agent", "err", f"cannot ask the desktop: {e}")
        self.flash("/agent", "ok", "The Claude sign-in window opens in the Thunderbird desktop in a few seconds.")

    def agent_draft(self, f):
        job_id = f.get("id", "")
        if not DRAFT_ID_RE.match(job_id):
            return self.flash("/agent", "err", "unknown draft; reload the page")
        path = os.path.join(SPOOL, "drafts", f"{job_id}.json")
        d = spool_json("drafts", f"{job_id}.json")
        if not isinstance(d, dict):
            return self.flash("/agent", "err", "that draft is gone; reload the page")
        user = d.get("user", "")
        if d.get("kind") == "site":
            return self.site_draft(f, d, path, user, job_id)
        try:
            if f.get("op") == "send":
                body = f.get("body", "").replace("\r\n", "\n").strip()
                if not body:
                    raise ValueError("the reply is empty")
                d.update(body=body, approved=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
                spool_write(os.path.join(SPOOL, "send", f"{job_id}.json"), d)
                os.unlink(path)
                self.app.site.rules_log(user, f"agent: draft to {', '.join(d.get('to') or [])} "
                                              f"{d.get('subject')!r} approved and sent to Thunderbird")
                text = "Sent to Thunderbird, which sends it in a few seconds."
            else:
                os.unlink(path)
                self.app.site.rules_log(user, f"agent: draft to {', '.join(d.get('to') or [])} "
                                              f"{d.get('subject')!r} discarded")
                text = "Discarded."
        except (ValueError, OSError) as e:
            return self.flash("/agent", "err", str(e))
        self.flash("/agent", "ok", text)

    def site_draft(self, f, d, path, user, job_id):
        what = f"{d.get('site')} {d.get('label') or d.get('action')} on {d.get('url')}"
        try:
            if f.get("op") == "send":
                text = f.get("body", "").replace("\r\n", "\n").strip()
                if not text:
                    raise ValueError("the text is empty")
                d.update(text=text, approved=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), created_t=time.time())
                spool_write(os.path.join(SPOOL, "act", "queue", f"{job_id}.json"), d)
                os.unlink(path)
                self.app.site.rules_log(user, f"agent: {what}: approved and sent to the desktop")
                msg = "Sent to the desktop, whose browser posts it in a few seconds; the Rules log says how it went."
            else:
                os.unlink(path)
                self.app.site.rules_log(user, f"agent: {what}: discarded")
                msg = "Discarded."
        except (ValueError, OSError) as e:
            return self.flash("/agent", "err", str(e))
        self.flash("/agent", "ok", msg)

    def agent_rule_delete(self, f):
        try:
            user = self._rules_user(f)
            rules = self.app.site.agent_rules(user)
            n = int(f.get("n", "-1"))
            if not 0 <= n < len(rules) or rules[n].get("name") != f.get("name"):
                raise ValueError("the rules changed meanwhile; reload the page")
            gone = rules.pop(n)
            self.app.site.save_agent_rules(user, rules)
            self.app.site.rules_log(user, f"agent: rule {gone.get('name')!r} deleted in the admin UI")
        except (ValueError, OSError) as e:
            return self.flash("/agent", "err", str(e))
        self.flash("/agent", "ok", f"Rule {gone.get('name')!r} deleted.")

    def _rules_user(self, f):
        user = f.get("user", "")
        if user not in self.app.site.users():
            raise ValueError("that user is not known; reload the page")
        return user

    def rules_follow(self, f):
        try:
            user = self._rules_user(f)
            profile, _, key = f.get("src", "").rpartition("/")
            found = desktop_filter_sources().get((profile, key))
            if not found:
                raise ValueError("choose one of the desktop's Thunderbird accounts")
            self.app.site.save_rules_source(user, {"kind": "desktop", "profile": profile, "server": key,
                                                   "label": found[0]})
            sync_rules(self.app.site)
        except (ValueError, OSError) as e:
            return self.flash("/rules", "err", str(e))
        log.info("rules: %s follows the desktop's %s", user, found[0])
        self.flash("/rules", "ok", f"{user}'s filters now follow {found[0]}.")

    def rules_upload(self, f):
        try:
            user = self._rules_user(f)
            data = f.get("rules")
            if not isinstance(data, bytes) or not data.strip():
                raise ValueError("choose a msgFilterRules.dat to upload")
            R = rules_engine()
            if R and not R.parse_filters(data.decode("utf-8", "replace")):
                raise ValueError("no filters in that file: is it Thunderbird's msgFilterRules.dat?")
            self.app.site.save_rules_source(user, {"kind": "upload", "name": "msgFilterRules.dat",
                                                   "when": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())})
            self.app.site.write_rules(user, data)
        except (ValueError, OSError) as e:
            return self.flash("/rules", "err", str(e))
        log.info("rules: filters uploaded for %s", user)
        self.flash("/rules", "ok", f"{user}'s filters uploaded; they run on new mail from now on.")

    def rules_remove(self, f):
        try:
            user = self._rules_user(f)
            if f.get("confirm") != "yes":
                raise ValueError("tick 'sure' to remove the filters")
            self.app.site.save_rules_source(user, None)
        except (ValueError, OSError) as e:
            return self.flash("/rules", "err", str(e))
        log.info("rules: filters removed for %s", user)
        self.flash("/rules", "ok", f"{user} has no filters now.")

    def desktop_profiles(self):
        """[(label, prefs.js path)] for the Thunderbird profiles in the desktop."""
        out = []
        for pj in sorted(glob.glob(os.path.join(DESKTOP_HOME, ".thunderbird", "*", "prefs.js"))):
            out.append((os.path.basename(os.path.dirname(pj)), pj))
        return out

    def import_page(self, sess, f=None):
        found, msg, code = [], None, 200
        site = self.app.site
        if f is not None:                       # an uploaded prefs.js
            data = f.get("prefs")
            if not isinstance(data, bytes) or not data.strip():
                msg, code = ("err", "choose Thunderbird's prefs.js to upload"), 400
            else:
                found = [("uploaded file", parse_tb_prefs(data.decode("utf-8", "replace")))]
                if not found[0][1]:
                    msg = ("err", "no mail accounts in that file: is it a Thunderbird prefs.js?")
        else:
            for label, pj in self.desktop_profiles():
                try:
                    with open(pj, encoding="utf-8", errors="replace") as fh:
                        found.append((f"this hub's desktop, profile {label}", parse_tb_prefs(fh.read())))
                except OSError as e:
                    found.append((f"profile {label}", []))
                    log.info("cannot read %s: %s", pj, e)
        have = {(a.get("host", "").lower(), a.get("username", "").lower()) for a, _ in site.accounts()}
        taken = {a.get("name") for a, _ in site.accounts()}
        sections = ""
        for where, servers in found:
            rows = ""
            for sv in servers:
                who = esc(sv["username"]) + " @ " + esc(sv["host"]) + (f":{sv['port']}" if sv["port"] else "")
                label = esc(sv["label"] or sv["email"])
                if sv["type"] != "imap":
                    act, note = "<span class=muted>not imported</span>", "POP3: the hub fetches over IMAP only"
                elif (sv["host"].lower(), sv["username"].lower()) in have:
                    act, note = "<span class=muted>already here</span>", ""
                else:
                    name = account_name_for(sv, taken)
                    taken.add(name)
                    note = ("Thunderbird signs in with the provider's web sign-in (OAuth); "
                            "here use an app password" if sv["oauth"] else "")
                    q = {"import": 1, "name": name, "host": sv["host"], "tls": sv["tls"],
                         "username": sv["username"]}
                    if sv["oauth"]:
                        q["oauth"] = 1
                    if sv["port"]:
                        q["port"] = sv["port"]
                    act = f'<a href="/accounts/edit?{esc(urllib.parse.urlencode(q))}">Add…</a>'
                rows += (f"<tr><td><b>{label}</b></td><td>{who}</td><td>{esc(sv['tls'])}</td>"
                         f"<td class=muted>{esc(note)}</td><td>{act}</td></tr>")
            sections += (f"<h2>{esc(where)}</h2><table><tr><th>Account</th><th>Login</th><th>Security</th>"
                         f"<th></th><th></th></tr>{rows or '<tr><td colspan=5>No mail accounts.</td></tr>'}</table>")
        if f is None and not found:
            sections = "<p class=muted>No Thunderbird profile in this hub's desktop.</p>"
        body = f"""<h1>Import from Thunderbird</h1>
<p>Only the settings are read (server, security, login), never Thunderbird's saved passwords:
each account is added with its own password here, which the fetcher keeps.</p>
{sections}
<h2>From another Thunderbird</h2>
<form method=post action="/accounts/import" enctype="multipart/form-data"><fieldset>
<input type=hidden name=csrf value="{esc(sess['csrf'])}">
<label><span>prefs.js</span><input type=file name=prefs accept=".js" required></label>
<p class=muted>It is in the Thunderbird profile folder (Help → Troubleshooting Information → Profile Folder).</p>
<button>Read it</button></fieldset></form>"""
        self.page("Import", body, sess, "/accounts", msg, code)

    def oauth_note(self, v, name, stored_auth):
        """One line under OAuth2, as Thunderbird does it: Save opens Google's sign-in."""
        signed = bool(name) and stored_auth == "google" and os.path.exists(self.app.site.secret_path(name))
        if not self.app.site.google_cfg():
            text = ("No Google client is set up on this hub: choose Normal password (a Gmail app password), "
                    "or delete this account if the desktop's Thunderbird relays its mail.")
        elif signed:
            text = ("Signed in with Google. "
                    "<button name=action value=google>Sign in again</button>")
        else:
            text = "Save opens Google's sign-in page; you come back here when it is done."
        return f'<p class=hint data-auth=google{"" if v.get("auth") == "google" else " hidden"}>{text}</p>', signed

    @staticmethod
    def gmail_hint(v):
        """Gmail takes an app password over IMAP (its web sign-in is the other way)."""
        if not is_gmail(v.get("host")):
            return ""
        return (f'<p class=hint>Gmail with a normal password takes an app password: turn on '
                f'<a href="https://myaccount.google.com/signinoptions/twosv" target=_blank rel=noopener>2-Step '
                f'Verification</a>, then create one at <a href="https://myaccount.google.com/apppasswords" '
                f'target=_blank rel=noopener>myaccount.google.com/apppasswords</a> and paste it here '
                f'(its spaces are dropped).</p>')

    def account_page(self, sess, name, values=None, msg=None):
        site = self.app.site
        a, src = (site.account(name) if name else (None, None))
        if name and a is None:
            return self.flash("/accounts", "err", f"no account {name}")
        if src == "fetch.toml":
            return self.flash("/accounts", "err", f"{name} is defined in fetch.toml; edit it there")
        v = dict(a or {"tls": "ssl", "folders": ["INBOX"], "after": "keep", "initial": "new",
                       "idle": True, "enabled": True, "poll_seconds": 300})
        if values:
            v.update(values)
        targets = site.users() + (["route"] if site.fetch_cfg().get("routes") else [])

        def sel(key, opts):
            cur = str(v.get(key, ""))
            return f"<select name={key}>" + "".join(
                f"<option value='{esc(o)}'{' selected' if o == cur else ''}>{esc(t)}</option>" for o, t in opts) + "</select>"

        def chk(key):
            return f"<input type=checkbox name={key} value=yes{' checked' if v.get(key, True) else ''}>"

        new = a is None
        if new and "auth" not in (values or {}) and is_gmail(v.get("host")) and site.google_cfg():
            v["auth"] = "google"                # as Thunderbird: Gmail signs in with OAuth2
        note, signed = self.oauth_note(v, None if new else name, (a or {}).get("auth", "password"))
        gcfg = site.google_cfg()
        if gcfg:
            u = urllib.parse.urlsplit(gcfg["auth_uri"])
            if u.scheme in ("https", "http") and re.fullmatch(r"[A-Za-z0-9.-]+(:\d+)?", u.netloc):
                self.form_targets = [f"{u.scheme}://{u.netloc}"]
        name_field =(f"<input type=text name=name value='{esc(v.get('name', ''))}' required>"
                      f"<input type=hidden name=new value=1>" if new else
                      f"<b>{esc(name)}</b><input type=hidden name=name value='{esc(name)}'>")
        stored = (not new) and os.path.exists(site.secret_path(name))
        pw_note = "leave empty to keep the stored one" if stored else "stored for the fetcher only, never shown"
        del_form = "" if new else f"""<h2>Delete</h2><form method=post action="/accounts/delete">
<input type=hidden name=csrf value="{esc(sess['csrf'])}"><input type=hidden name=name value="{esc(name)}">
<label class=inline><input type=checkbox name=confirm value=yes> sure</label> <button>Delete this account</button>
<p class=muted>Mail already fetched stays in the users' mailboxes.</p></form>"""
        body = f"""<h1>{'Add an account' if new else 'Account ' + esc(name)}</h1>
<form method=post action="/accounts/save"><fieldset><input type=hidden name=csrf value="{esc(sess['csrf'])}">
<label><span>Name</span>{name_field}</label>
<label><span>IMAP server</span><input type=text name=host value="{esc(v.get('host', ''))}" required placeholder="imap.example.com"></label>
<label><span>Security</span>{sel('tls', [('ssl', 'SSL/TLS (993)'), ('starttls', 'STARTTLS (143)'), ('none', 'none (LAN only)')])}</label>
<label><span>Port</span><input type=number name=port min=1 max=65535 value="{esc(v.get('port', ''))}" placeholder="default"></label>
<label><span>Check certificate</span>{chk('tls_verify')}</label>
<label><span>Login</span><input type=text name=username value="{esc(v.get('username', ''))}" required autocomplete=off></label>
<label{'' if site.google_cfg() or v.get('auth') == 'google' else ' hidden'}><span>Authentication</span>{sel('auth', [('password', 'Normal password'), ('google', 'OAuth2 (Google)')])}</label>
<div data-auth=password{'' if v.get('auth', 'password') == 'password' else ' hidden'}>
<label><span>Password</span><input type=password name=password autocomplete=new-password> <span class=muted>{pw_note}</span></label>
{self.gmail_hint(v)}</div>
{note}
<label><span>Folders</span><input type=text name=folders value="{esc(', '.join(v.get('folders', ['INBOX'])))}"> <span class=muted>comma-separated</span></label>
<label><span>Deliver to</span>{sel('deliver', [(t, t) for t in targets])}</label>
<label><span>After fetching</span>{sel('after', [('keep', 'keep on the server, unread'), ('delete', 'delete from the server')])}</label>
<label><span>First run</span>{sel('initial', [('new', 'only mail arriving from now'), ('all', 'import the existing mail too')])}</label>
<label><span>Push (IDLE)</span>{chk('idle')} <span class=muted>else poll every</span>
<input type=number name=poll_seconds min=30 value="{esc(v.get('poll_seconds', 300))}" style="width:6em"> s</label>
<label><span>Fetching on</span>{chk('enabled')}</label>
<button name=action value=save>Save</button>
<button name=action value=test data-auth=password{'' if v.get('auth', 'password') == 'password' else ' hidden'} title="Sign in with these settings and save them only if that works">Test and save</button>
{f'<button name=action value=test data-auth=google{"" if v.get("auth") == "google" else " hidden"}>Test sign-in</button>' if signed else ''}
</fieldset></form>{del_form}"""
        self.page("Account", body, sess, "/accounts", msg)

    def _account_from_form(self, f):
        name = f.get("name", "").strip()
        if not ACCT_RE.match(name):
            raise ValueError("account names: letters, digits, . _ - (up to 64)")
        host = f.get("host", "").strip()
        if not HOST_RE.match(host):
            raise ValueError("the server name is not valid")
        tls = f.get("tls", "ssl")
        if tls not in ("ssl", "starttls", "none"):
            raise ValueError("bad security setting")
        username = f.get("username", "").strip()
        if not username or any(c in username for c in "\r\n"):
            raise ValueError("a login is needed")
        folders = [x.strip() for x in f.get("folders", "INBOX").split(",") if x.strip()] or ["INBOX"]
        if any(any(c in x for c in "\r\n\"\\") for x in folders):
            raise ValueError("folder names cannot hold quotes, backslashes or line breaks")
        site = self.app.site
        deliver = f.get("deliver", "")
        if deliver != "route" and deliver not in site.users():
            raise ValueError("choose a mail user to deliver to")
        if deliver == "route" and not site.fetch_cfg().get("routes"):
            raise ValueError("deliver = route needs [routes] in fetch.toml")
        auth = f.get("auth", "password")
        if auth not in ("password", "google"):
            raise ValueError("bad sign-in setting")
        a = {"name": name, "enabled": f.get("enabled") == "yes", "host": host, "tls": tls, "auth": auth,
             "username": username, "password_file": site.secret_path(name), "folders": folders,
             "deliver": deliver, "after": f.get("after") if f.get("after") in ("keep", "delete") else "keep",
             "initial": f.get("initial") if f.get("initial") in ("new", "all") else "new",
             "idle": f.get("idle") == "yes"}
        if f.get("tls_verify") != "yes":
            a["tls_verify"] = False
        if f.get("port", "").strip():
            p = int(f["port"])
            if not 0 < p < 65536:
                raise ValueError("port out of range")
            a["port"] = p
        ps = int(f.get("poll_seconds") or 300)
        a["poll_seconds"] = max(ps, 30)
        return a

    def account_save(self, f, sess):
        if sess.get("default_pw") and f.get("enabled") == "yes":
            return self.flash("/password", "err",
                              "Change the default admin password before a mail account fetches.")
        site = self.app.site
        try:
            a = self._account_from_form(f)
        except ValueError as e:
            known = site.account(f.get("name", ""))[0] is not None
            return self.account_page(sess, f.get("name") if known else None,
                                     values=self._form_values(f), msg=("err", str(e)))
        existing, src = site.account(a["name"])
        if existing is not None and f.get("new"):
            return self.account_page(sess, None, values=a, msg=("err", f"{a['name']} already exists"))
        editing = existing is not None
        if src == "fetch.toml":
            return self.flash("/accounts", "err", f"{a['name']} is defined in fetch.toml; edit it there")
        password = f.get("password", "")
        if re.search(r"(^|\.)(gmail|googlemail)\.com$", a["host"].lower()):
            password = password.replace(" ", "")   # app passwords are shown in groups of four
        if any(c in password for c in "\r\n"):
            return self.account_page(sess, a["name"] if editing else None, values=a,
                                     msg=("err", "a password cannot hold a line break"))
        google = a.get("auth") == "google"
        if google:
            if password:
                return self.account_page(sess, a["name"] if editing else None, values=a,
                                         msg=("err", "with OAuth2, leave the password empty"))
            if existing is not None and existing.get("auth", "password") != "google":
                # switching from a password: the stored one is replaced at sign-in
                pass
            token_there = editing and existing.get("auth") == "google" and os.path.exists(site.secret_path(a["name"]))
            if f.get("action") == "test":
                if not token_there:
                    return self.account_page(sess, a["name"] if editing else None, values=a, msg=(
                        "err", "Not signed in to Google yet: click Save, which signs in and tests it."))
                return self.account_page(sess, a["name"], values=a, msg=self.google_test(a))
            if f.get("action") == "google" or not token_there:
                # as Thunderbird: saving an OAuth2 account without a sign-in opens Google's.
                # Keep the settings first (fetching off until signed in), so nothing is lost.
                if not token_there:
                    a["enabled"] = False
                    try:
                        site.save_account(a)
                    except OSError as e:
                        return self.flash("/accounts", "err", f"cannot save: {e}")
                if not site.google_cfg().get("client_secret"):
                    return self.flash("/accounts/edit", "err", f"Saved {a['name']}, fetching off: no Google client "
                                      "is set up on this hub, so OAuth2 cannot sign in. Choose Normal password.",
                                      name=a["name"])
                return self.google_start(sess, a, existing)
            try:
                site.save_account(a)
            except OSError as e:
                return self.flash("/accounts", "err", f"cannot save: {e}")
            log.info("account %s %s (Google sign-in)", a["name"], "changed" if editing else "added")
            return self.flash("/accounts", "ok", f"Saved {a['name']}.")
        if f.get("action") == "google":
            return self.account_page(sess, a["name"] if editing else None, values=a,
                                     msg=("err", "choose Authentication: OAuth2 first"))
        if editing and existing.get("auth") == "google" and not password:
            return self.account_page(sess, a["name"], values=a,
                                     msg=("err", "switching to a password: enter it"))
        if not editing and a["name"] in [x.get("name") for x, _ in site.accounts()]:
            return self.account_page(sess, None, values=a, msg=("err", f"{a['name']} already exists"))
        tested = ""
        if f.get("action") == "test":
            # Test and save: sign in with what was typed (or the stored password), and save only if
            # it works, so a typed password is never lost to a test.
            pw = password
            if not pw and editing and os.path.exists(site.secret_path(a["name"])):
                with open(site.secret_path(a["name"]), encoding="utf-8") as fh:
                    pw = fh.read().strip()
            if not pw:
                return self.account_page(sess, a["name"] if editing else None, values=a,
                                         msg=("err", "enter the password to test"))
            try:
                folders = imap_login(a["host"], a.get("port", 993 if a["tls"] == "ssl" else 143),
                                     a["username"], pw, a["tls"], a.get("tls_verify", True), True)
            except Exception as e:
                return self.account_page(sess, a["name"] if editing else None, values=a, msg=(
                    "err", f"Sign-in failed: {e}. Nothing was saved"
                    + ("; enter the password again." if password else ".")))
            missing = [x for x in a["folders"] if x not in folders]
            if missing:
                return self.account_page(sess, a["name"] if editing else None, values=a, msg=(
                    "err", "Signed in. Folders: " + ", ".join(folders[:40]) +
                    f". Not found: {', '.join(missing)}. Nothing was saved: fix Folders, "
                    + ("enter the password again " if password else "") + "and test again."))
            tested = "Signed in. Folders: " + ", ".join(folders[:40]) + ". "
        if not editing and not password:
            return self.account_page(sess, None, values=a, msg=("err", "a new account needs its password"))
        try:
            site.save_account(a, password or None)
        except OSError as e:
            return self.flash("/accounts", "err", f"cannot save: {e}")
        log.info("account %s %s", a["name"], "changed" if editing else "added")
        self.flash("/accounts", "ok", f"{tested}Saved {a['name']}; the fetcher reloads within a few seconds.")

    @staticmethod
    def _form_values(f):
        v = {k: f[k] for k in ("name", "host", "tls", "auth", "username", "deliver", "after", "initial", "port",
                               "poll_seconds") if k in f}
        v["folders"] = [x.strip() for x in f.get("folders", "").split(",") if x.strip()]
        for k in ("enabled", "idle", "tls_verify"):
            v[k] = f.get(k) == "yes"
        return v

    def account_delete(self, f):
        name = f.get("name", "")
        a, src = self.app.site.account(name)
        if a is None or src == "fetch.toml":
            return self.flash("/accounts", "err", f"cannot delete {name} here")
        if f.get("confirm") != "yes":
            return self.flash("/accounts", "err", "tick 'sure' to delete an account")
        try:
            self.app.site.delete_account(name)
        except OSError as e:
            return self.flash("/accounts", "err", str(e))
        log.info("account %s deleted", name)
        self.flash("/accounts", "ok", f"Deleted {name}.")

    # --- desktop keys
    # --- backups (the host's side: deploy/hubctl.sh, the mailhub-backup image)
    def backup_state(self):
        """(destinations from backup.toml, status.json's destinations, pending requests)"""
        dests = self.app.site.backup_destinations()
        st = {}
        try:
            with open(os.path.join(CTL_DIR, "status.json"), encoding="utf-8") as f:
                st = json.load(f).get("destinations", {})
        except (OSError, ValueError):
            pass
        try:
            pending = [n for n in os.listdir(os.path.join(CTL_DIR, "requests")) if n.endswith(".json")]
            pending += os.listdir(os.path.join(CTL_DIR, "requests", ".work"))
        except OSError:
            pending = []
        return dests, st, pending

    def backup_problems(self):
        if (self.app.site.hold() or {}).get("reason") == "standby":
            return []           # (its backups are the other hub's to make)
        dests, st, _ = self.backup_state()
        out = []
        for d in dests:
            if not d.get("enabled", True):
                continue
            s = st.get(d["name"], {})
            if s.get("drill_error"):
                out.append(f"{d['name']}: the restore drill failed")
            if s.get("last_error"):
                out.append(f"{d['name']}: the last backup failed")
            elif time.time() - (s.get("last_ok") or s.get("verified") or s.get("added", time.time())) > BACKUP_STALE:
                out.append(f"{d['name']}: no backup for two days")
        return out

    def backup_request(self, action, dest="", snapshot=""):
        d = os.path.join(CTL_DIR, "requests")
        os.makedirs(d, exist_ok=True)
        name = f"{time.time():.6f}-{secrets.token_hex(4)}.json"
        self.app.site.write_atomic(os.path.join(d, name), json.dumps(
            {"action": action, "destination": dest, "snapshot": snapshot, "at": int(time.time())}))

    def backup_page(self, sess, msg=None, shown_password=None):
        csrf = esc(sess["csrf"])
        dests, st, pending = self.backup_state()
        when = os.environ.get("MAILHUB_BACKUP_TIME", "03:30")
        ready = os.path.isdir(CTL_DIR) and os.access(CTL_DIR, os.W_OK)
        body = ["<h1>Backup</h1>",
                "<p>Every night at about " + esc(when) + " the hub backs up its mail, the outside accounts' "
                "passwords, what has been fetched, the desktop's Thunderbird and Chromium profiles (not their "
                "caches), its ssh host keys and the site directory, encrypted with each destination's password "
                "(<a href=\"/help/pod-mail-backup\">how it works</a>). Kept: the last 7 days, 4 weeks and 12 months.</p>"]
        if not ready:
            body.append('<div class="msg err">The host\'s side of backups is not installed here: run '
                        '<code>deploy/install.sh</code> again.</div>')
        if shown_password:
            body.append('<div class="msg ok">The backup password for this destination is<pre>'
                        f'{esc(shown_password)}</pre>Keep it somewhere outside the hub (a password manager, paper): '
                        'without it the backups cannot be read. It is not shown again.</div>')
        if pending:
            body.append('<meta http-equiv=refresh content=5><p class=muted>Working on it… (this page reloads '
                        'itself)</p>')
        rows = ""
        for d in dests:
            n = d["name"]
            s = st.get(n, {})
            if s.get("running"):
                state = f"<b>{esc(s['running'])}…</b>"
            elif s.get("pair_error"):
                state = f'<span class=err>pairing failed: {esc(s["pair_error"])}</span>'
            elif d.get("kind") == "hub" and not s.get("paired"):
                state = "<span class=muted>pairing…</span>"
            elif s.get("verify_error"):
                state = f'<span class=err>cannot be used: {esc(s["verify_error"])}</span>'
            elif s.get("last_error"):
                state = f'<span class=err>failed {esc(since(s.get("last_error_at", 0)))}: {esc(s["last_error"])}</span>'
            elif s.get("last_ok"):
                state = (f'ok, {esc(since(s["last_ok"]))}: {s.get("files", 0)} files, '
                         f'{esc(nbytes(s.get("bytes", 0)))}, {esc(nbytes(s.get("added", 0)))} new')
            elif s.get("verified"):
                state = "ready; no backup yet"
            else:
                state = "<span class=muted>not checked yet</span>"
            if s.get("drill_error"):
                state += f'<br><span class=err>restore drill failed: {esc(s["drill_error"])}</span>'
            elif s.get("last_drill_ok"):
                state += (f'<br><span class=muted>restore drill {esc(since(s["last_drill_ok"]))}: snapshot '
                          f'{esc(s.get("drill_snapshot", ""))}, {s.get("drill_messages", 0)} messages '
                          f'(the hub had {s.get("drill_live", 0)})</span>')
            if s.get("last_check_error"):
                state += f'<br><span class=err>check failed: {esc(s["last_check_error"])}</span>'
            elif s.get("last_check_ok"):
                state += f'<br><span class=muted>checked {esc(since(s["last_check_ok"]))}</span>'
            if not d.get("enabled", True):
                state = "<span class=muted>off</span> " + state

            def button(action, label, extra=""):
                return (f'<form method=post action="/backup/{action}" class=inline><input type=hidden name=csrf '
                        f'value="{csrf}"><input type=hidden name=name value="{esc(n)}">{extra}<button>{label}</button></form>')
            acts = (button("run", "Back up now") + " " + button("snapshots", "Snapshots") + " " +
                    button("check", "Check") + " " + button("drill", "Drill") + " " +
                    button("toggle", "Turn off" if d.get("enabled", True) else "Turn on") + " " +
                    button("remove", "Remove", '<label class=inline><input type=checkbox name=confirm value=yes> sure</label> '))
            if d.get("kind") == "hub" and d.get("mode") == "mirror":
                state += "<br><span class=muted>a mirror: the other hub can restore these backups</span>"
            rows += (f"<tr><td><b>{esc(n)}</b></td><td>{esc(self.app.site.backup_where(d))}</td>"
                     f"<td>{state}</td><td>{acts}</td></tr>")
        if rows:
            body.append("<h2>Destinations</h2><table><tr><th>Name</th><th>Where</th><th>State</th><th></th></tr>"
                        f"{rows}</table>")
            if len(dests) > 1:
                body.append(f'<form method=post action="/backup/run"><input type=hidden name=csrf value="{csrf}">'
                            '<button>Back up to all now</button></form>')
        else:
            body.append('<div class="msg err">No backups yet: add a destination below.</div>')
        show = self.query().get("show", "")
        if show and any(d["name"] == show for d in dests):
            body.append(self.snapshots_html(show, st.get(show, {})))
        body.append(self.backup_forms(csrf))
        body.append(self.vault_html(csrf))
        try:
            with open(os.path.join(CTL_DIR, "backup.log"), encoding="utf-8") as f:
                tail = f.read().splitlines()[-25:]
            body.append(f"<h2>Log</h2><pre>{esc(chr(10).join(tail))}</pre>")
        except OSError:
            pass
        self.page("Backup", "".join(body), sess, "/backup", msg or self.msg_from_query())

    def snapshots_html(self, name, s):
        try:
            with open(os.path.join(CTL_DIR, f"snapshots-{name}.json"), encoding="utf-8") as f:
                snaps = json.load(f)
        except (OSError, ValueError):
            if s.get("snapshots_error"):
                return f'<h2>Snapshots of {esc(name)}</h2><p class=err>{esc(s["snapshots_error"])}</p>'
            return f"<h2>Snapshots of {esc(name)}</h2><p class=muted>Not listed yet.</p>"
        csrf = esc(self.session()[1]["csrf"])
        rows = "".join(f"<tr><td><code>{esc(x['id'])}</code></td><td>{esc(x['time'].replace('T', ' '))}</td>"
                       f"<td>{esc(x['host'])}{' <i>before a restore</i>' if 'before-restore' in x.get('tags', []) else ''}</td>"
                       f"<td>{x.get('files') or ''}</td><td>{esc(nbytes(x.get('bytes') or 0))}</td>"
                       f'<td><form method=post action="/backup/restore" class=inline><input type=hidden name=csrf value="{csrf}">'
                       f'<input type=hidden name=name value="{esc(name)}"><input type=hidden name=snapshot value="{esc(x["id"])}">'
                       f'<label class=inline><input type=checkbox name=confirm value=yes> replace this hub with it</label> '
                       f'<button>Restore</button></form></td></tr>'
                       for x in snaps.get("snapshots", []))
        return (f"<h2>Snapshots of {esc(name)}</h2><p class=muted>Listed {esc(since(snaps.get('at', 0)))}. "
                "Restoring replaces this hub's mail, settings, passwords and desktop with the snapshot's "
                "(a snapshot of the hub as it is is taken first), then puts the hub on hold until you resume it. "
                "The admin pages stop for a minute or two; then sign in as an admin of the restored hub.</p>"
                f"<table><tr><th>Snapshot</th><th>Taken (UTC)</th><th>Hub</th><th>Files</th><th>Size</th><th></th></tr>{rows}</table>")

    def backup_forms(self, csrf, purpose="backup"):
        pw = ("<label><span>Backup password</span><input type=password name=password autocomplete=new-password "
              "minlength=12></label><label><span>Again</span><input type=password name=password2 "
              "autocomplete=new-password></label><label><span></span><span><input type=checkbox name=generate "
              "value=yes> make one for me (shown once)</span></label>")
        hidden = '<input type=hidden name=purpose value=restore>' if purpose == "restore" else ""
        if purpose == "restore":
            pw = ("<label><span>Backup password</span><input type=password name=password autocomplete=off></label>"
                  "<input type=hidden name=restore value=yes>")
        out = ([] if purpose == "restore" else
               ["<h2>Add a destination</h2>",
                "<p>Each destination is a restic repository, encrypted with its own password. Keep the password "
                "somewhere outside the hub too: it is needed to restore on a new machine.</p>"]) + ["",
               f"""<h3>Cloudflare R2, or another S3 service</h3>
<form method=post action="/backup/add"><fieldset><input type=hidden name=csrf value="{csrf}">{hidden}<input type=hidden name=kind value=s3>
<label><span>Name</span><input type=text name=name value="r2" pattern="[a-z0-9][a-z0-9-]{{0,31}}"></label>
<label><span>Endpoint</span><input type=url name=url placeholder="https://ACCOUNT-ID.r2.cloudflarestorage.com"></label>
<label><span>Bucket</span><input type=text name=bucket placeholder="pod-mail-backup"></label>
<label><span>Folder in it</span><input type=text name=prefix placeholder="(optional)"></label>
<label><span>Access key ID</span><input type=text name=key_id autocomplete=off></label>
<label><span>Secret access key</span><input type=password name=secret autocomplete=off></label>
<label><span>CA certificate</span><textarea name=ca rows=2 placeholder="only for a private S3 server whose certificate is signed by a CA of its own"></textarea></label>
{pw}<button>{"List its snapshots" if purpose == "restore" else "Save and check"}</button></fieldset></form>
<p class=muted>For R2: in Cloudflare's dashboard, R2 → Create bucket, then Manage API tokens → Create API token with
<i>Object Read &amp; Write</i> on that bucket; it shows the access key ID, the secret and the endpoint.</p>"""]
        out.append(f"""<h3>Another hub</h3>
<form method=post action="/backup/add"><fieldset><input type=hidden name=csrf value="{csrf}">{hidden}<input type=hidden name=kind value=hub>
<label><span>Name</span><input type=text name=name value="otherhub" pattern="[a-z0-9][a-z0-9-]{{0,31}}"></label>
<label><span>Pairing code</span><textarea name=code rows=3 placeholder="pmpair1:… from the other hub's Backup page"></textarea></label>
{pw}<button>{"Pair, then list its snapshots" if purpose == "restore" else "Pair and save"}</button></fieldset></form>
<p class=muted>On the other hub, <b>Backup → Make a pairing code</b> (it works once, for an hour).
{"To restore from it, the code is the one made there for this hub's backups (<i>A new code for it</i>)."
 if purpose == "restore" else "The backups are encrypted with the password here: the other hub keeps them and cannot "
 "read them, unless its code made it a mirror."}</p>""")
        allowed = [d for d in os.environ.get("MAILHUB_BACKUP_DIRS", "").split(":") if d]
        if allowed:
            opts = "".join(f"<option>{esc(d)}</option>" for d in allowed)
            out.append(f"""<h3>A directory on the hub's machine</h3>
<form method=post action="/backup/add"><fieldset><input type=hidden name=csrf value="{csrf}">{hidden}<input type=hidden name=kind value=local>
<label><span>Name</span><input type=text name=name value="disk" pattern="[a-z0-9][a-z0-9-]{{0,31}}"></label>
<label><span>In</span><select name=dir>{opts}</select></label>
<label><span>Directory</span><input type=text name=sub value="pod-mail" pattern="[a-z0-9][a-z0-9-]{{0,31}}"></label>
{pw}<button>{"List its snapshots" if purpose == "restore" else "Save and check"}</button></fieldset></form>
<p class=muted>The directories offered are those <code>MAILHUB_BACKUP_DIRS</code> names (to <code>deploy/install.sh</code>):
a disk or a network share, best not the disk the hub is on.</p>""")
        else:
            out.append("<p class=muted>A directory on the hub's machine (a second disk, a network share) can be a "
                       "destination once <code>deploy/install.sh</code> is given it in <code>MAILHUB_BACKUP_DIRS</code>.</p>")
        return "".join(out)

    def backup_add(self, f, sess):
        site = self.app.site
        try:
            restore = f.get("purpose") == "restore"
            gen = f.get("generate") == "yes" and not restore
            pw = secrets.token_urlsafe(24) if gen else f.get("password", "")
            if not gen and not restore and pw != f.get("password2", ""):
                raise ValueError("the two passwords differ")
            if len(pw) < 12:
                raise ValueError("the backup password needs at least 12 characters")
            d = site.save_backup_destination(f, pw)
        except (ValueError, OSError, tomllib.TOMLDecodeError) as e:
            if f.get("purpose") == "restore":
                return self.flash("/start", "err", str(e))
            return self.backup_page(sess, ("err", str(e)))
        if d["kind"] == "hub":
            self.backup_request("pair", d["name"])
        if restore:
            self.backup_request("snapshots", d["name"])
            log.info("backup destination %s (%s) added to restore from, by %s", d["name"], d["kind"], sess["user"])
            return self.redirect("/backup?" + urllib.parse.urlencode({"show": d["name"]}))
        # (pairing makes the repository; then a first backup)
        self.backup_request("backup" if d["kind"] == "hub" else "verify", d["name"])
        log.info("backup destination %s (%s) saved by %s", d["name"], d["kind"], sess["user"])
        return self.backup_page(sess, ("ok", f"Saved {d['name']}; checking that it can be reached…"),
                                shown_password=pw if gen else None)

    def backup_restore(self, f, sess):
        name, snap = f.get("name", ""), f.get("snapshot", "")
        if name not in [d["name"] for d in self.app.site.backup_destinations()] \
                or not re.fullmatch(r"[0-9a-f]{8,64}", snap):
            return self.flash("/backup", "err", "no such snapshot")
        if f.get("confirm") != "yes":
            return self.redirect("/backup?" + urllib.parse.urlencode(
                {"show": name, "k": "err", "m": "tick 'replace this hub with it' to restore"}))
        self.backup_request("restore", name, snap)
        log.info("restore of snapshot %s from %s asked for by %s", snap, name, sess["user"])
        self.page("Restoring", f"<h1>Restoring</h1><p>Snapshot <code>{esc(snap)}</code> of {esc(name)} is being "
                  "restored: first a snapshot of the hub as it is, then the hub stops, the snapshot is put in, and "
                  "the hub starts again, on hold. These pages are away meanwhile (a minute or two, more for a lot of "
                  "mail).</p><p>Then <a href=\"/login\">sign in</a> as an admin of the restored hub, check it, and "
                  "press Resume.</p><meta http-equiv=refresh content=\"20;url=/login\">", sess, "/backup")

    def vault_html(self, csrf, for_start=False):
        site = self.app.site
        addr = site.vault_address()
        if not addr:
            return ("<h2>Other hubs' backups</h2><p class=muted>This hub can keep other hubs' backups, and be a "
                    "mirror of one, once <code>deploy/install.sh</code> gives it a vault "
                    "(<code>MAILHUB_VAULT_PUBLISH</code>, or <code>MAILHUB_IMAPS_PUBLISH</code>).</p>")
        st = site.vault_status()
        standby = site.standby_of()
        rows = ""
        for c in st.get("clients", []):
            u = c.get("user", "")
            mode = "a mirror" if c.get("mode") == "mirror" else "keeps its backups"
            acts = (f'<form method=post action="/vault/code" class=inline><input type=hidden name=csrf value="{csrf}">'
                    f'<input type=hidden name=for value="{esc(u)}"><input type=hidden name=mode value="{esc(c.get("mode", "space"))}">'
                    '<button>A new code for it</button></form>')
            if c.get("mode") == "mirror":
                on = standby == u
                acts += (f' <form method=post action="/vault/standby" class=inline><input type=hidden name=csrf '
                         f'value="{csrf}"><input type=hidden name=client value="{esc(u)}"><input type=hidden name=on '
                         f'value="{0 if on else 1}"><button>{"Stop being its standby" if on else "Be its standby"}</button></form>')
                if on:
                    acts += (f' <form method=post action="/vault/standby" class=inline><input type=hidden name=csrf '
                             f'value="{csrf}"><input type=hidden name=client value="{esc(u)}"><input type=hidden '
                             'name=on value=now><button>Restore its newest now</button></form>')
            rows += (f"<tr><td><b>{esc(c.get('name', ''))}</b> <span class=muted>{esc(c.get('host', ''))}</span>"
                     f"{' <i>(this hub is its standby)</i>' if standby == u else ''}</td><td>{esc(mode)}</td>"
                     f"<td>{esc(since(c['last_upload'])) if c.get('last_upload') else 'nothing yet'}</td>"
                     f"<td>{c.get('snapshots', 0)}</td><td>{esc(nbytes(c.get('bytes', 0)))}</td><td>{acts}</td></tr>")
        out = [] if for_start else [
            "<h2>Other hubs' backups</h2>",
            f"<p>This hub's vault, at <code>{esc(addr)}</code> (host key <code>{esc(st.get('fingerprint', '…'))}</code>), "
            "keeps other hubs' backups, encrypted with their passwords. A hub that pairs as a <b>mirror</b> also "
            "hands over its password, so that this hub can restore its backups and be its standby.</p>"]
        if rows and not for_start:
            out.append("<table><tr><th>Hub</th><th>Kind</th><th>Last upload</th><th>Snapshots</th><th>Size</th><th></th></tr>"
                       f"{rows}</table>")
        if st.get("code") and not for_start:
            out.append(f"<p class=muted>A pairing code is waiting to be used ({esc(st['code'].get('mode', ''))}), "
                       f"until {esc(time.strftime('%H:%M', time.localtime(st['code'].get('expires', 0))))}.</p>")
        if for_start:
            out.append(f'<form method=post action="/vault/code"><input type=hidden name=csrf value="{csrf}">'
                       '<input type=hidden name=mode value=mirror><input type=hidden name=standby value=yes>'
                       '<button>Make a pairing code for the other hub</button></form>')
        else:
            out.append(f'<form method=post action="/vault/code"><fieldset><input type=hidden name=csrf value="{csrf}">'
                       '<label><span>For a hub that</span><select name=mode><option value=space>keeps its backups here'
                       '</option><option value=mirror>is mirrored here (hands over its password)</option></select></label>'
                       '<button>Make a pairing code</button></fieldset></form>')
        return "".join(out)

    def vault_code(self, f, sess):
        site = self.app.site
        mode, for_user = f.get("mode", "space"), f.get("for", "")
        standby = f.get("standby") == "yes"
        try:
            code, exp = site.make_pairing_code(mode, for_user, standby)
        except (ValueError, OSError) as e:
            return self.flash("/start" if standby else "/backup", "err", str(e))
        if standby:
            site.mark_started()
        log.info("pairing code (%s%s) made by %s", mode, f" for {for_user}" if for_user else "", sess["user"])
        what = ("This hub becomes the other hub's standby once that hub has paired with it and sent its first "
                "backup: it then restores it, on hold, and each one after (every 15 minutes it looks)."
                if standby else
                "The other hub then sends its backups here" + (", and this hub can restore them." if mode == "mirror" else
                                                               ", encrypted: this hub cannot read them."))
        self.page("Pairing code", f"""<h1>Pairing code</h1>
<p>On the other hub: <b>Backup → Another hub</b>, and paste this in <i>Pairing code</i>. It works once, until
{esc(time.strftime('%H:%M', time.localtime(exp)))}.</p><pre class=wrap>{esc(code)}</pre><p>{esc(what)}</p>
<p><a href="/backup">Back to Backup</a></p>""", sess, "/backup")

    def vault_standby(self, f, sess):
        site = self.app.site
        u, on = f.get("client", ""), f.get("on", "")
        clients = {c.get("user"): c for c in site.vault_status().get("clients", [])}
        if u not in clients or clients[u].get("mode") != "mirror":
            return self.flash("/backup", "err", "not a mirror kept here")
        if on == "now":
            self.backup_request("standby")
            return self.flash("/backup", "ok", "Looking for a new snapshot to restore…")
        site.set_standby(u if on == "1" else "")
        log.info("standby of %s %s by %s", u, "on" if on == "1" else "off", sess["user"])
        if on == "1":
            self.backup_request("standby")
            return self.flash("/backup", "ok", f"This hub is now {clients[u].get('name', u)}'s standby: it restores "
                              "its newest backup now, and each one after; it is on hold meanwhile.")
        return self.flash("/backup", "ok", "This hub is not a standby any more (what it restored stays, on hold).")

    def hold_promote(self, f, sess):
        hold = self.app.site.hold() or {}
        if hold.get("reason") != "standby":
            return self.redirect("/users")
        if f.get("confirm") != "yes":
            return self.flash("/users", "err", "Stop the other hub first, then tick that it is stopped.")
        self.app.site.set_standby("")
        self.backup_request("resume")
        log.info("standby promoted by %s", sess["user"])
        return self.flash("/users", "ok", "Promoted: this hub is the one in use; fetching, peer sync and the "
                          "desktop start in a few seconds, and backups run again.")

    def hold_resume(self, sess):
        if not self.app.site.hold():
            return self.redirect("/users")
        self.backup_request("resume")
        log.info("resume asked for by %s", sess["user"])
        return self.flash("/users", "ok", "Resuming: fetching, peer sync and the desktop start again in a few seconds.")

    # --- the first page of a new hub
    def start_page(self, sess):
        csrf = esc(sess["csrf"])
        body = f"""<h1>A new hub</h1><p>What is this hub to be?</p>
<div class=card><h2>A new hub</h2><p>Start empty: add mail users and the outside accounts to fetch, and set up
backups.</p><form method=post action="/start/new"><input type=hidden name=csrf value="{csrf}">
<button>Start a new hub</button></form></div>
<div class=card><h2>Restored from a backup</h2><p>This hub becomes the one that was backed up: its mail, users,
accounts, passwords, filters, agent and desktop. Give the backup's destination and password (the password
kept outside the old hub); its snapshots are listed, to choose one. The restored hub starts on hold: it
fetches nothing and its desktop stays off until you resume it, so that it does not do what the old hub may
still be doing.</p>{self.backup_forms(csrf, purpose="restore")}</div>
<div class=card><h2>A mirror of another hub</h2><p>A standby copy of a hub that keeps running: it receives that
hub's backups and restores each one, on hold, ready to take over (Promote). On the other hub,
<b>Backup → Another hub</b> needs this hub's pairing code.</p>{self.mirror_start_html(csrf)}</div>
<p class=muted><a href="/help/pod-mail-backup">Backups, restoring and mirrors</a></p>"""
        self.page("A new hub", body, sess, "/start", self.msg_from_query())

    def mirror_start_html(self, csrf):
        return self.vault_html(csrf, for_start=True)

    def start_new(self, sess):
        self.app.site.mark_started()
        log.info("new hub: started empty by %s", sess["user"])
        return self.flash("/users", "ok", "A new hub. Add its mail users and accounts, then Backup.")

    def backup_action(self, action, f, sess):
        site = self.app.site
        name = f.get("name", "")
        names = [d["name"] for d in site.backup_destinations()]
        if action == "run" and not name:
            self.backup_request("backup")
            return self.flash("/backup", "ok", "Backing up to every destination that is on…")
        if name not in names:
            return self.flash("/backup", "err", "no such destination")
        if action == "run":
            self.backup_request("backup", name)
            return self.flash("/backup", "ok", f"Backing up to {name}…")
        if action == "snapshots":
            self.backup_request("snapshots", name)
            return self.redirect("/backup?" + urllib.parse.urlencode({"show": name}))
        if action == "check":
            self.backup_request("check", name)
            return self.flash("/backup", "ok", f"Checking {name} (a part of its data)…")
        if action == "drill":
            self.backup_request("drill", name)
            return self.flash("/backup", "ok", f"Restore drill of {name}: its newest snapshot is restored "
                              "into a scratch directory, not the hub, and checked…")
        if action == "toggle":
            try:
                on = site.toggle_backup_destination(name)
            except (ValueError, OSError) as e:
                return self.flash("/backup", "err", str(e))
            return self.flash("/backup", "ok", f"{name} is {'on' if on else 'off'}.")
        if action == "remove":
            if f.get("confirm") != "yes":
                return self.flash("/backup", "err", "tick 'sure' to remove a destination")
            try:
                site.remove_backup_destination(name)
            except (ValueError, OSError) as e:
                return self.flash("/backup", "err", str(e))
            log.info("backup destination %s removed by %s", name, sess["user"])
            return self.flash("/backup", "ok", f"Removed {name}. Its backups are still where they were; "
                                               "they can be read with its password.")
        return self.send(404, "not found", "text/plain")

    def keys_page(self, sess):
        csrf = esc(sess["csrf"])
        rows = ""
        site = self.app.site
        opts = site.signin_opts()
        for kt, b64, comment in site.desktop_keys():
            fp = fingerprint(b64)
            last = self.app.last_signin.get(fp)
            seen = (time.strftime("%Y-%m-%d %H:%M", time.localtime(last)) if last
                    else '<span class=muted>not since the admin service started</span>')
            rows += f"""<tr><td>{esc(comment) or '<span class=muted>no comment</span>'}</td><td><code>{esc(fp)}</code></td><td>{esc(kt)}</td><td>{seen}</td><td>
<form method=post action="/keys/delete" class=inline><input type=hidden name=csrf value="{csrf}">
<input type=hidden name=fp value="{esc(fp)}"> <label class=inline><input type=checkbox name=confirm value=yes> sure</label>
<button>Remove</button></form></td></tr>"""
        addr = os.environ.get("MAILHUB_DESKTOP", "")
        attach = (f"<p>To connect: <code>xpra attach ssh://tb@{esc(addr.rpartition(':')[0])}:{esc(addr.rpartition(':')[2])}/</code>"
                  " on the hub's host, or add <code>--ssh=\"ssh -J you@host\"</code> from elsewhere.</p>") if addr else ""
        try:
            with open(os.path.join(SPOOL, "status", "desktop-server")) as f:
                server = f.read().strip()
        except OSError:
            server = ""
        if addr and server == "tightvnc":
            attach += (f"<p>The desktop runs in TightVNC, so a VNC viewer can show the whole of it: "
                       f"<code>ssh -p {esc(addr.rpartition(':')[2])} -N -L 5900:127.0.0.1:5900 tb@{esc(addr.rpartition(':')[0])}</code>"
                       ", then the viewer on <code>localhost:5900</code> (no VNC password: the key is the way in).</p>")
        cmd = self.signin_command()
        chk = lambda k: f"<input type=checkbox name={k} value=yes{' checked' if opts[k] else ''}>"
        how = ""
        if cmd and opts["ssh_signin"]:
            how = (f"<p>To sign in here with one of these keys, from any machine that holds it:</p><pre>{esc(cmd)}</pre>"
                   "<p class=muted>It prints a one-time link (good for five minutes) to open on that machine, and keeps "
                   "the way to these pages open (local port 8080) until you end it with Ctrl-C. In the desktop's own "
                   "browser the same link works too.</p>")
        signin = f"""<h2>Admin sign-in with these keys</h2>
<form method=post action="/keys/signin"><fieldset><input type=hidden name=csrf value="{csrf}">
<label class=inline>{chk('trust_desktop')} Trust the desktop: pages opened in the Thunderbird desktop are signed in as
<b>{esc(site.key_admin() or 'the admin')}</b> without a password</label><br>
<label class=inline>{chk('ssh_signin')} One-time sign-in links over ssh (<code>signin@</code> with a desktop key)</label><br>
<button>Save</button></fieldset></form>
<p class=muted>Trusting the desktop means anything running in it (Thunderbird, the mail agent, a web page open in
its browser) can reach these pages too. Turned off, the desktop signs in like anywhere else.</p>
{how}"""
        body = f"""<h1>Desktop keys</h1>
<p>These ssh keys may open the Thunderbird desktop (Xpra over ssh, as user <code>tb</code>){' and sign in to these pages' if (opts['trust_desktop'] or opts['ssh_signin']) else ''}.
A change applies to the next sign-in; no restart. They are the desktop's own list: adding a key here does not let it into the host.</p>
<p class=muted>Whoever holds one of these keys sees Thunderbird, and the mail accounts set up in it.
<code>deploy/install.sh</code> copies in the host user's own public keys each time it runs, except those removed here.</p>
{attach}
<h2>Known ssh users</h2>
<table><tr><th>Who (the key's comment)</th><th>Fingerprint</th><th>Type</th><th>Last admin sign-in by link</th><th></th></tr>{rows or '<tr><td colspan=5>No keys: nobody can open the desktop.</td></tr>'}</table>
{signin}
<h2>Add keys</h2><form method=post action="/keys/add"><fieldset><input type=hidden name=csrf value="{csrf}">
<label><span>Public keys</span><textarea name=keys rows=4 cols=80 placeholder="ssh-ed25519 AAAA... you@laptop" required></textarea></label>
<p class=muted>One per line: the contents of <code>~/.ssh/id_ed25519.pub</code> or similar. Never the private key.</p>
<button>Add</button></fieldset></form>"""
        self.page("Desktop keys", body, sess, "/keys", self.msg_from_query())

    def key_add(self, f):
        try:
            added, dupes = self.app.site.add_keys(f.get("keys", ""))
        except (ValueError, OSError) as e:
            return self.flash("/keys", "err", str(e))
        for kt, b64, comment in added:
            log.info("desktop key added: %s %s", fingerprint(b64), comment)
        text = f"Added {len(added)} key{'s' * (len(added) != 1)}."
        if dupes:
            text += f" {len(dupes)} already there."
        self.flash("/keys", "ok", text)

    def signin_save(self, f, sess):
        site = self.app.site
        want = {k: f.get(k) == "yes" for k in SIGNIN_OPTS}
        try:
            with site.lock():
                for k, v in want.items():
                    site.set_admin_option(k, v)
                site.sync_link_key()
        except (ValueError, OSError, tomllib.TOMLDecodeError) as e:
            return self.flash("/keys", "err", f"cannot save: {e}")
        if not want["trust_desktop"]:
            self.app.sessions.drop_via("the desktop")
        log.info("admin sign-in by %s: trust_desktop=%s ssh_signin=%s", sess["user"],
                 want["trust_desktop"], want["ssh_signin"])
        self.flash("/keys", "ok", "Saved: the desktop is " + ("trusted" if want["trust_desktop"] else "not trusted")
                   + "; sign-in links over ssh are " + ("on." if want["ssh_signin"] else "off."))

    def key_delete(self, f):
        try:
            if f.get("confirm") != "yes":
                raise ValueError("tick 'sure' to remove a key")
            kt, b64, comment = self.app.site.delete_key(f.get("fp", ""))
        except (ValueError, OSError) as e:
            return self.flash("/keys", "err", str(e))
        log.info("desktop key removed: %s %s", fingerprint(b64), comment)
        self.flash("/keys", "ok", f"Removed {fingerprint(b64)}{' (' + comment + ')' if comment else ''}.")


# ---------------------------------------------------------------- main

def cmd_passwd(site, name, stdin):
    name = name.lower()
    if stdin or not sys.stdin.isatty():
        pw = sys.stdin.readline().rstrip("\n")
    else:
        pw = getpass.getpass(f"password for {name}: ")
        if pw != getpass.getpass("again: "):
            sys.exit("the two passwords differ")
    if len(pw) < MIN_PASSWORD:
        sys.exit(f"passwords need at least {MIN_PASSWORD} characters")
    added = site.set_password(name, hash_password(pw))
    site.password_changed(name)
    print(f"{'added' if added else 'changed'} {name}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("serve", help="run the web interface (default)")
    s.add_argument("--listen", default=os.environ.get("MAILHUB_ADMIN_LISTEN", "0.0.0.0:8080"))
    p = sub.add_parser("passwd", help="add a mail user or set its password")
    p.add_argument("name")
    p.add_argument("--stdin", action="store_true", help="read the password from stdin")
    sub.add_parser("users", help="list the mail users")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    site = Site()
    if args.cmd == "passwd":
        return cmd_passwd(site, args.name, args.stdin)
    if args.cmd == "users":
        print("\n".join(site.users()))
        return
    listen = getattr(args, "listen", None) or os.environ.get("MAILHUB_ADMIN_LISTEN", "0.0.0.0:8080")
    cfg = site.admin_cfg()
    host, _, port = listen.rpartition(":")
    Handler.app = App(site, cfg.get("store_host", "store"), int(cfg.get("store_port", 143)),
                      bool(cfg.get("secure_cookie", False)))
    srv = http.server.ThreadingHTTPServer((host or "0.0.0.0", int(port)), Handler)
    log.info("listening on %s; admins: %s", listen, ", ".join(Handler.app.admins()) or "(none yet)")
    if site.make_default_admin():
        log.info("new hub: made admin %s with password %s; it must be changed before mail accounts fetch",
                 DEFAULT_ADMIN, DEFAULT_PASSWORD)
    elif site.default_admin_waiting():
        log.info("admin %s still has the default password", DEFAULT_ADMIN)
    if site.setup_needed():
        log.info("no admin can sign in yet: set one up at /setup?token=%s", site.setup_token())
    else:
        site.drop_setup_token()
    try:
        site.sync_link_key()          # for the desktop's signin login
    except OSError as e:
        log.warning("cannot write %s: %s", site.link_key_path, e)
    opts = site.signin_opts()
    log.info("admin sign-in without a password: desktop %s, ssh links %s",
             "trusted" if opts["trust_desktop"] else "not trusted", "on" if opts["ssh_signin"] else "off")
    threading.Thread(target=rules_sync_loop, args=(site,), daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
