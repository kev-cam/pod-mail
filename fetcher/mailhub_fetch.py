#!/usr/bin/env python3
"""mailhub fetcher: collect mail from many IMAP accounts into the mailhub store.

For each (account, folder) a worker thread logs in, imports what is new,
then waits with IMAP IDLE (push) or polls, and repeats. Each message is
delivered over LMTP to a store user, chosen either by the account
("deliver = <user>") or by the address it was sent to ("deliver = route",
using the [routes] table; this is the catch-all/alias funnel).

The fetcher prepends three headers so Sieve can file by them:
  X-Mailhub-Account:   account name
  X-Mailhub-Recipient: the address that selected the route (or "")
  X-Mailhub-Source:    host/folder/uidvalidity/uid

After every delivery an event (JSON) is appended to the events log and,
if configured, POSTed to webhooks and fed to a hook command on stdin.

Configuration is TOML (see config.example.toml). Passwords are read from
files (password_file), never from the config itself, and are never logged.

Copyright (c) 2026 D. Kevin Cameron. Licensed under GPLv3; see LICENSE.
"""
import argparse
import email.header
import email.parser
import email.policy
import email.utils
import fnmatch
import imaplib
import json
import logging
import os
import signal
import smtplib
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("mailhub-fetch")
HEADER_PARSER = email.parser.BytesHeaderParser(policy=email.policy.compat32)
RECIPIENT_HEADERS = ("Delivered-To", "X-Original-To", "Envelope-To",
                     "X-Envelope-To", "X-Forwarded-To", "To", "Cc")


# ---------------------------------------------------------------- state

class State:
    """sqlite: per-folder UID progress, and Message-IDs already delivered."""

    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            create table if not exists folder(
              account text, folder text, uidvalidity integer, last_uid integer,
              primary key(account, folder));
            create table if not exists delivered(
              user text, message_id text, account text, at real,
              primary key(user, message_id));
            create table if not exists seen(
              account text, folder text, uidvalidity integer, uid integer,
              primary key(account, folder, uidvalidity, uid));
        """)
        self.db.commit()

    def folder(self, account, folder):
        with self.lock:
            r = self.db.execute("select uidvalidity, last_uid from folder where account=? and folder=?",
                                (account, folder)).fetchone()
        return r if r else (None, None)

    def set_folder(self, account, folder, uidvalidity, last_uid):
        with self.lock:
            self.db.execute("insert or replace into folder values(?,?,?,?)",
                            (account, folder, uidvalidity, last_uid))
            self.db.commit()

    def already(self, user, message_id):
        if not message_id:
            return False
        with self.lock:
            return self.db.execute("select 1 from delivered where user=? and message_id=?",
                                   (user, message_id)).fetchone() is not None

    def record(self, user, message_id, account, folder, uidvalidity, uid):
        with self.lock:
            if message_id:
                self.db.execute("insert or ignore into delivered values(?,?,?,?)",
                                (user, message_id, account, time.time()))
            self.db.execute("insert or ignore into seen values(?,?,?,?)",
                            (account, folder, uidvalidity, uid))
            self.db.commit()


# ---------------------------------------------------------------- routing

class Router:
    """[routes]: ordered glob rules on recipient addresses, plus a default user."""

    def __init__(self, cfg):
        self.default = cfg.get("default")
        self.rules = [(r["match"].lower(), r["user"]) for r in cfg.get("rule", [])]

    def route(self, headers):
        """Return (user, matched_address). Checks recipient headers in order."""
        addrs = []
        for h in RECIPIENT_HEADERS:
            for v in headers.get_all(h, []):
                for _, a in email.utils.getaddresses([v]):
                    if a and "@" in a:
                        addrs.append(a.lower())
        for a in addrs:
            for pat, user in self.rules:
                if fnmatch.fnmatchcase(a, pat):
                    return user, a
        return self.default, (addrs[0] if addrs else "")


# ---------------------------------------------------------------- events

class Events:
    def __init__(self, cfg):
        self.path = cfg.get("log", "/state/events.jsonl")
        self.webhooks = cfg.get("webhooks", [])
        self.command = cfg.get("command", "")
        self.lock = threading.Lock()

    def emit(self, ev):
        line = json.dumps(ev, ensure_ascii=False)
        with self.lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        for url in self.webhooks:
            threading.Thread(target=self._post, args=(url, line), daemon=True).start()
        if self.command:
            threading.Thread(target=self._run, args=(line,), daemon=True).start()

    @staticmethod
    def _post(url, line):
        try:
            req = urllib.request.Request(url, data=line.encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).close()
        except Exception as e:  # a dead webhook must not stop delivery
            log.warning("webhook %s failed: %s", url, e)

    def _run(self, line):
        try:
            subprocess.run(self.command, shell=True, input=line.encode(), timeout=60, check=False)
        except Exception as e:
            log.warning("hook command failed: %s", e)


# ---------------------------------------------------------------- delivery

def lmtp_deliver(store, user, sender, data):
    with smtplib.LMTP(store.get("lmtp_host", "store"), int(store.get("lmtp_port", 24)), timeout=60) as s:
        refused = s.sendmail(sender or "", [user], data)
    if refused:
        raise RuntimeError(f"LMTP refused {user}: {refused}")


def header_text(headers, name):
    v = headers.get(name, "")
    try:
        return str(email.header.make_header(email.header.decode_header(v))) if v else ""
    except Exception:
        return v


# ---------------------------------------------------------------- Google sign-in

GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_SECRET_NAME = ".google-client-secret"


class GoogleTokens:
    """Access tokens for accounts with auth = "google": the account's
    password_file holds the refresh token; the OAuth client is SITE/google.toml
    plus the client secret beside the accounts' secrets."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cache = {}           # account name -> (token, expires)

    @staticmethod
    def client(acct):
        site = os.environ.get("MAILHUB_SITE", "/etc/mailhub")
        with open(os.path.join(site, "google.toml"), "rb") as f:
            cfg = tomllib.load(f)
        with open(os.path.join(os.path.dirname(acct["password_file"]), GOOGLE_SECRET_NAME), encoding="utf-8") as f:
            cfg["client_secret"] = f.read().strip()
        return cfg

    def token(self, acct):
        name = acct["name"]
        with self.lock:
            tok, until = self.cache.get(name, (None, 0))
            if tok and until > time.time() + 60:
                return tok
            cfg = self.client(acct)
            with open(acct["password_file"], encoding="utf-8") as f:
                refresh = f.read().strip()
            body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": refresh,
                                           "client_id": cfg["client_id"],
                                           "client_secret": cfg["client_secret"]}).encode()
            req = urllib.request.Request(cfg.get("token_uri", GOOGLE_TOKEN_URI), body,
                                         {"Content-Type": "application/x-www-form-urlencoded"})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    reply = json.loads(r.read())
            except urllib.error.HTTPError as e:
                try:
                    err = json.loads(e.read()).get("error", e.code)
                except ValueError:
                    err = e.code
                if err == "invalid_grant":
                    raise RuntimeError("Google sign-in expired or was withdrawn: sign in again "
                                       "(admin UI: edit the account, Save and sign in with Google)")
                raise RuntimeError(f"Google token endpoint: {err}")
            tok = reply["access_token"]
            self.cache[name] = (tok, time.time() + int(reply.get("expires_in", 3600)))
            return tok

    def drop(self, acct):
        with self.lock:
            self.cache.pop(acct["name"], None)


GOOGLE = GoogleTokens()


# ---------------------------------------------------------------- worker

class FolderWorker(threading.Thread):
    def __init__(self, hub, acct, folder):
        super().__init__(daemon=True, name=f"{acct['name']}:{folder}")
        self.hub, self.acct, self.folder = hub, acct, folder
        self.name_ = acct["name"]
        self.keep = acct.get("after", "keep") == "keep"
        self.idle = acct.get("idle", True)
        self.poll = int(acct.get("poll_seconds", 300))
        self.idle_seconds = min(int(acct.get("idle_seconds", 25 * 60)), 29 * 60)
        self.stop = threading.Event()

    # --- connection
    def connect(self):
        a = self.acct
        host, mode = a["host"], a.get("tls", "ssl")
        port = int(a.get("port", 993 if mode == "ssl" else 143))
        ctx = ssl.create_default_context()
        if a.get("tls_verify", True) is False:
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        if mode == "ssl":
            m = imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=60)
        else:
            m = imaplib.IMAP4(host, port, timeout=60)
            if mode == "starttls":
                m.starttls(ssl_context=ctx)
        if a.get("auth") == "google":
            tok = GOOGLE.token(a)
            try:
                m.authenticate("XOAUTH2", lambda _: f"user={a['username']}\x01auth=Bearer {tok}\x01\x01".encode())
            except imaplib.IMAP4.error:
                GOOGLE.drop(a)            # a fresh token next time
                raise
        else:
            with open(a["password_file"], encoding="utf-8") as f:
                password = f.read().strip()
            m.login(a["username"], password)
        typ, data = m.select(self.quote(self.folder), readonly=self.keep)
        if typ != "OK":
            raise RuntimeError(f"cannot select {self.folder}: {data}")
        # UIDVALIDITY is only reported in the SELECT response.
        self.uidvalidity = self.resp_int(m, "UIDVALIDITY")
        return m

    @staticmethod
    def quote(name):
        return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'

    @staticmethod
    def resp_int(m, key):
        v = m.response(key)[1]
        return int(v[0]) if v and v[0] else None

    # --- import
    def sync(self, m):
        st = self.hub.state
        uidvalidity = self.uidvalidity
        old_v, last = st.folder(self.name_, self.folder)
        if old_v != uidvalidity:
            if old_v is None and self.acct.get("initial", "new") == "new":
                typ, data = m.uid("SEARCH", None, "ALL")
                uids = [int(x) for x in data[0].split()] if data and data[0] else []
                last = max(uids) if uids else 0
                log.info("%s: first run, starting after UID %d (initial=new)", self.name, last)
            else:
                if old_v is not None:
                    log.warning("%s: UIDVALIDITY changed %s -> %s; re-scanning (Message-ID dedupe applies)",
                                self.name, old_v, uidvalidity)
                last = 0
            st.set_folder(self.name_, self.folder, uidvalidity, last)
        typ, data = m.uid("SEARCH", None, f"UID {last + 1}:*")
        uids = sorted(u for u in (int(x) for x in (data[0].split() if data and data[0] else [])) if u > last)
        deleted = False
        for uid in uids:
            if self.stop.is_set():
                break
            typ, data = m.uid("FETCH", str(uid), "(BODY.PEEK[])")
            raw = next((d[1] for d in data if isinstance(d, tuple)), None)
            if raw is None:
                log.warning("%s: UID %d vanished before fetch", self.name, uid)
            else:
                self.deliver(uidvalidity, uid, raw)
                if not self.keep:
                    m.uid("STORE", str(uid), "+FLAGS.SILENT", r"(\Deleted)")
                    deleted = True
            st.set_folder(self.name_, self.folder, uidvalidity, uid)
        if deleted:
            m.expunge()
        return len(uids)

    def deliver(self, uidvalidity, uid, raw):
        hub = self.hub
        headers = HEADER_PARSER.parsebytes(raw)
        msgid = (headers.get("Message-ID") or "").strip()
        target = self.acct.get("deliver", "route")
        if target == "route":
            user, rcpt = hub.router.route(headers)
        else:
            user, rcpt = target, ""
        if not user:
            raise RuntimeError("no route and no [routes].default")
        if hub.dedupe and hub.state.already(user, msgid):
            log.info("%s: UID %d %s already delivered to %s, skipped", self.name, uid, msgid, user)
            hub.state.record(user, msgid, self.name_, self.folder, uidvalidity, uid)
            return
        source = f"{self.acct['host']}/{self.folder}/{uidvalidity}/{uid}"
        prefix = (f"X-Mailhub-Account: {self.name_}\r\n"
                  f"X-Mailhub-Recipient: {rcpt}\r\n"
                  f"X-Mailhub-Source: {source}\r\n").encode()
        sender = email.utils.parseaddr(headers.get("Return-Path", ""))[1]
        with hub.deliver_lock:     # a config reload waits for this pair to finish
            lmtp_deliver(hub.store, user, sender, prefix + raw)
            hub.state.record(user, msgid, self.name_, self.folder, uidvalidity, uid)
        log.info("%s: UID %d -> %s (%s)", self.name, uid, user, rcpt or "fixed")
        hub.events.emit({
            "event": "delivered", "time": time.time(), "account": self.name_, "folder": self.folder,
            "uidvalidity": uidvalidity, "uid": uid, "user": user, "recipient": rcpt,
            "message_id": msgid, "from": header_text(headers, "From"),
            "subject": header_text(headers, "Subject"),
        })

    # --- wait
    def wait(self, m):
        if self.idle and "IDLE" in m.capabilities:
            with m.idle(duration=self.idle_seconds) as idler:
                for typ, data in idler:
                    if typ in ("EXISTS", "RECENT") or self.stop.is_set():
                        break
        else:
            self.stop.wait(self.poll)
            m.noop()

    def run(self):
        backoff = 5
        while not self.stop.is_set():
            m = None
            try:
                m = self.connect()
                backoff = 5
                while not self.stop.is_set():
                    self.sync(m)
                    if self.hub.once:
                        self.stop.set()
                        break
                    self.wait(m)
            except Exception as e:
                if self.hub.once:
                    log.error("%s: %s", self.name, e)
                    self.hub.failed = True
                    self.stop.set()
                else:
                    log.warning("%s: %s; reconnecting in %ds", self.name, e, backoff)
                    self.stop.wait(backoff)
                    backoff = min(backoff * 2, 600)
            finally:
                if m is not None:
                    try:
                        m.logout()
                    except Exception:
                        pass


# ---------------------------------------------------------------- hub

class Hub:
    def __init__(self, cfg, once=False):
        self.store = cfg.get("store", {})
        self.router = Router(cfg.get("routes", {}))
        self.events = Events(cfg.get("events", {}))
        self.state = State(cfg.get("state", {}).get("path", "/state/fetch.sqlite"))
        self.dedupe = cfg.get("dedupe", True)
        self.once = once
        self.failed = False
        self.deliver_lock = threading.Lock()
        self.workers = []
        for a in cfg.get("account", []):
            if a.get("enabled", True) is False:
                continue
            for folder in a.get("folders", ["INBOX"]):
                self.workers.append(FolderWorker(self, a, folder))

    def run(self, reload_check=None):
        """Run the workers. Without --once, reload_check() is called every few
        seconds; when it returns True the process re-executes itself with the
        new configuration (the workers may be parked in IDLE for minutes, so
        a fresh process is the quickest clean restart)."""
        # As a container's PID 1, SIGTERM is ignored unless handled. Progress is
        # committed after every message, so stopping at any point is safe.
        def on_term(signum, frame):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, on_term)
        for w in self.workers:
            w.start()
        try:
            if self.once:
                for w in self.workers:
                    while w.is_alive():
                        w.join(1)
            else:
                while True:
                    time.sleep(RELOAD_SECONDS)
                    if reload_check and reload_check():
                        self.deliver_lock.acquire()     # held until exec
                        log.info("configuration changed; restarting")
                        logging.shutdown()
                        os.execv(sys.executable, [sys.executable] + sys.argv)
        except KeyboardInterrupt:
            for w in self.workers:
                w.stop.set()
        return 1 if self.failed else 0


def check(cfg):
    problems = []
    names = set()
    for a in cfg.get("account", []):
        n = a.get("name")
        if not n or n in names:
            problems.append(f"account name missing or repeated: {n!r}")
        names.add(n)
        for k in ("host", "username", "password_file"):
            if k not in a:
                problems.append(f"{n}: missing {k}")
        if a.get("tls", "ssl") not in ("ssl", "starttls", "none"):
            problems.append(f"{n}: tls must be ssl, starttls or none")
        if a.get("after", "keep") not in ("keep", "delete"):
            problems.append(f"{n}: after must be keep or delete")
        if a.get("deliver", "route") == "route" and not cfg.get("routes", {}).get("default") \
                and not cfg.get("routes", {}).get("rule"):
            problems.append(f"{n}: deliver=route but [routes] is empty")
        pf = a.get("password_file")
        if pf and not os.path.isfile(pf) and a.get("enabled", True):
            problems.append(f"{n}: password_file {pf} not found")
        if a.get("auth", "password") not in ("password", "google"):
            problems.append(f"{n}: auth must be password or google")
    return problems


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-c", "--config", default=os.environ.get("MAILHUB_FETCH_CONFIG", "/etc/mailhub/fetch.toml"))
    ap.add_argument("--once", action="store_true", help="import what is new, then exit")
    ap.add_argument("--check", action="store_true", help="validate the config and exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        cfg = load_config(args.config)
        problems = check(cfg)
    except (OSError, tomllib.TOMLDecodeError) as e:
        cfg, problems = None, [str(e)]
    if problems or args.check:
        for p in problems:
            print("config:", p, file=sys.stderr)
        sys.exit(1 if problems else 0)
    seen = [config_signature(args.config, cfg)]

    def changed():
        try:
            new = load_config(args.config)
        except (OSError, tomllib.TOMLDecodeError) as e:
            new = None
            err = [str(e)]
        sig = config_signature(args.config, new)
        if sig == seen[0]:
            return False
        seen[0] = sig
        err = check(new) if new is not None else err
        if err:     # keep running the old configuration until it is fixed
            for p in err:
                log.error("new configuration refused: %s", p)
            return False
        return True

    if os.path.exists(hold_path(args.config)):
        # (a restored hub, or a standby: another hub may be fetching these accounts)
        log.info("the hub is on hold (%s): no account is fetched until an admin resumes it",
                 hold_path(args.config))
        cfg = dict(cfg, account=[])
    elif not cfg.get("account") and not args.once:
        log.info("no accounts yet; waiting for %s or %s", args.config, accounts_dir(args.config, cfg))
    sys.exit(Hub(cfg, once=args.once).run(changed))


RELOAD_SECONDS = 3


def hold_path(path):
    return os.path.join(os.path.dirname(path) or ".", "hold")


def accounts_dir(path, cfg):
    return (cfg or {}).get("accounts_dir") or os.path.join(os.path.dirname(path) or ".", "accounts.d")


def load_config(path):
    """fetch.toml (optional when accounts.d has accounts) plus accounts.d/*.toml,
    each holding [[account]] blocks; mailhub-admin writes the latter."""
    try:
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
    except FileNotFoundError:
        cfg = {}
    d = accounts_dir(path, cfg)
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".toml"))
    except FileNotFoundError:
        names = []
    if not names and not cfg and not os.path.isdir(d):
        raise FileNotFoundError(f"neither {path} nor {d} exists")
    accts = list(cfg.get("account", []))
    for n in names:
        with open(os.path.join(d, n), "rb") as f:
            accts += tomllib.load(f).get("account", [])
    cfg["account"] = accts
    return cfg


def config_signature(path, cfg):
    """What a reload watches: the config files and the accounts' password files."""
    files = [path]
    d = accounts_dir(path, cfg)
    try:
        files += [os.path.join(d, n) for n in sorted(os.listdir(d)) if n.endswith(".toml")]
    except FileNotFoundError:
        pass
    files += [a.get("password_file", "") for a in (cfg or {}).get("account", [])]
    files.append(os.path.join(os.path.dirname(path) or ".", "google.toml"))
    files.append(hold_path(path))
    sig = []
    for p in files:
        try:
            st = os.stat(p)
            sig.append((p, st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            sig.append((p, None))
    return sig


if __name__ == "__main__":
    main()
