#!/usr/bin/python3
# mailhub desktop: make the desktop's Thunderbird pass its mail to the hub.
#   mailhub-relay-apply RELAY_TOML [THUNDERBIRD_DIR [WATCH_JSON]]
#   mailhub-relay-apply --version
#
# Thunderbird must not be running (it rewrites prefs.js when it exits).
# RELAY_TOML (written by the admin UI) lists, per Thunderbird profile and
# incoming server, the hub mail user its mail goes to:
#
#   [[relay]]
#   profile = "abcd1234.default"
#   server = "server3"
#   deliver = "simguru"
#
# For each relayed (IMAP) server this
#   - makes Thunderbird keep its messages on this computer one file each
#     (the Maildir message store), for the last 90 days of every folder; the
#     copies it kept before (one mbox file per folder) are removed, and it
#     downloads them again,
#   - lists the server's folder directory in WATCH_JSON (default
#     .mailhub-watch.json beside THUNDERBIRD_DIR), for mailhub-tbwatch, which
#     delivers each message file to the hub user.
# It also takes away what an earlier version set up: the "mailhub relay"
# copy filter and the "Mail hub (user)" accounts. Other filters and accounts
# are kept. Settings only: Thunderbird's saved passwords are never read or
# written. Running it again with the same file changes nothing.
import glob
import json
import os
import re
import shutil
import sys
import tomllib

VERSION = "2 (Maildir cache)"
HUB_HOST = os.environ.get("MAILHUB_STORE_HOST", "store")
FILTER_NAME = "mailhub relay"
MAILDIR = "@mozilla.org/msgstore/maildirstore;1"
MAX_AGE_DAYS = 90
KEEP_FILES = ("msgFilterRules.dat",)
PREF_RE = re.compile(r'^user_pref\("([^"]+)",\s*(.*)\);\s*$')


class Prefs:
    """prefs.js kept line by line, so everything not touched stays as it was."""

    def __init__(self, path):
        self.path = path
        with open(path, encoding="utf-8") as f:
            self.lines = f.read().splitlines()
        self.index, self.values = {}, {}
        for i, line in enumerate(self.lines):
            m = PREF_RE.match(line)
            if m:
                try:
                    self.values[m.group(1)] = json.loads(m.group(2))
                    self.index[m.group(1)] = i
                except ValueError:
                    pass
        self.changed = False

    def get(self, k, default=None):
        return self.values.get(k, default)

    def set(self, k, v):
        if k in self.values and self.values[k] == v and type(self.values[k]) is type(v):
            return
        line = f"user_pref({json.dumps(k)}, {json.dumps(v)});"
        if k in self.index:
            self.lines[self.index[k]] = line
        else:
            self.index[k] = len(self.lines)
            self.lines.append(line)
        self.values[k] = v
        self.changed = True

    def delete(self, k):
        if k in self.index:
            self.lines[self.index.pop(k)] = None
            del self.values[k]
            self.changed = True

    def save(self):
        if not self.changed:
            return False
        tmp = self.path + ".mailhub-tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(l for l in self.lines if l is not None) + "\n")
        os.replace(tmp, self.path)
        return True

    def servers(self):
        keys = set()
        for k in self.values:
            m = re.match(r"^mail\.server\.([A-Za-z0-9_]+)\.type$", k)
            if m:
                keys.add(m.group(1))
        return sorted(keys, key=lambda x: (len(x), x))


def server_dir(prefs, key, profile):
    rel = prefs.get(f"mail.server.{key}.directory-rel")
    if isinstance(rel, str) and rel.startswith("[ProfD]"):
        return os.path.join(profile, rel[len("[ProfD]"):])
    absdir = prefs.get(f"mail.server.{key}.directory")
    if isinstance(absdir, str) and absdir:
        return absdir
    return os.path.join(profile, "ImapMail", str(prefs.get(f"mail.server.{key}.hostname", key)))


def inside(path, root):
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path != root and path.startswith(root + os.sep)


def remove_hub_accounts(prefs, profile):
    """Take away the "Mail hub (user)" accounts an earlier version added."""
    gone = []
    for key in prefs.servers():
        if prefs.get(f"mail.server.{key}.mailhub_relay") is not True:
            continue
        d = server_dir(prefs, key, profile)
        for k in [k for k in prefs.values if k.startswith(f"mail.server.{key}.")]:
            prefs.delete(k)
        accounts = [a for a in str(prefs.get("mail.accountmanager.accounts", "")).split(",") if a]
        mine = [a for a in accounts if prefs.get(f"mail.account.{a}.server") == key]
        for a in mine:
            for k in [k for k in prefs.values if k.startswith(f"mail.account.{a}.")]:
                prefs.delete(k)
        prefs.set("mail.accountmanager.accounts", ",".join(a for a in accounts if a not in mine))
        if inside(d, profile) and os.path.isdir(d):
            shutil.rmtree(d)
        gone.append(key)
    return gone


def without_relay_filter(text):
    """The filter file without our block (blocks start at a name= line)."""
    out, skip = [], False
    for line in text.splitlines():
        if line.startswith("name="):
            skip = line == f'name="{FILTER_NAME}"'
        if not skip:
            out.append(line)
    return out


def drop_filter(path):
    """Take our copy filter out of a server's filter file."""
    try:
        with open(path, encoding="utf-8") as f:
            old = f.read()
    except FileNotFoundError:
        return False
    new = "\n".join(without_relay_filter(old)) + "\n"
    if new == old:
        return False
    tmp = path + ".mailhub-tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(new)
    os.replace(tmp, path)
    return True


def use_maildir(prefs, key, d, profile):
    """Keep this server's messages one file each; the mbox copies go."""
    if prefs.get(f"mail.server.{key}.storeContractID") == MAILDIR:
        return False
    if os.path.isdir(d) and inside(d, profile):
        for name in os.listdir(d):
            if name in KEEP_FILES:
                continue
            p = os.path.join(d, name)
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p)
            else:
                os.unlink(p)
    # the folder cache remembers the old files: Thunderbird builds it again
    for name in ("folderCache.json", "panacea.dat"):
        try:
            os.unlink(os.path.join(profile, name))
        except FileNotFoundError:
            pass
    prefs.set(f"mail.server.{key}.storeContractID", MAILDIR)
    return True


def apply(relays, tbdir):
    report, watch = [], []
    for pj in sorted(glob.glob(os.path.join(tbdir, "*", "prefs.js"))):
        profile = os.path.dirname(pj)
        pname = os.path.basename(profile)
        prefs = Prefs(pj)
        mine = {r["server"]: r for r in relays if r.get("profile") == pname}
        changed = False
        for key in remove_hub_accounts(prefs, profile):
            report.append(f"{pname}: removed the old hub account {key}")
        for key in prefs.servers():
            kind = prefs.get(f"mail.server.{key}.type")
            if kind not in ("imap", "pop3") or prefs.get(f"mail.server.{key}.hostname") == HUB_HOST:
                continue
            d = server_dir(prefs, key, profile)
            changed |= drop_filter(os.path.join(d, "msgFilterRules.dat"))
            r = mine.get(key)
            if not r:
                continue
            name = prefs.get(f"mail.server.{key}.name", key)
            if kind != "imap":
                report.append(f"{pname}: {name} is POP3; only IMAP accounts are relayed")
                continue
            if use_maildir(prefs, key, d, profile):
                report.append(f"{pname}: {name}: one file per message; Thunderbird downloads the last "
                              f"{MAX_AGE_DAYS} days again")
            prefs.set(f"mail.server.{key}.offline_download", True)
            prefs.set(f"mail.server.{key}.autosync_offline_stores", True)
            prefs.set(f"mail.server.{key}.autosync_max_age_days", MAX_AGE_DAYS)
            watch.append({"profile": pname, "server": key, "label": r.get("label") or name,
                          "dir": os.path.realpath(d), "deliver": r["deliver"]})
            report.append(f"{pname}: {name} -> {r['deliver']}")
        for key in sorted(set(mine) - set(prefs.servers())):
            report.append(f"{pname}: no server {key} in this profile")
        if prefs.save() or changed:
            report.append(f"{pname}: updated")
    return report, watch


def write_json(path, value):
    new = json.dumps(value, indent=1, sort_keys=True) + "\n"
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == new:
                return
    except FileNotFoundError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(new)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def main():
    if sys.argv[1:2] == ["--version"]:
        print(VERSION)
        return
    if len(sys.argv) < 2:
        sys.exit("usage: mailhub-relay-apply RELAY_TOML [THUNDERBIRD_DIR [WATCH_JSON]]")
    try:
        with open(sys.argv[1], "rb") as f:
            relays = tomllib.load(f).get("relay", [])
    except FileNotFoundError:
        relays = []
    for r in relays:
        if not (isinstance(r.get("profile"), str) and isinstance(r.get("server"), str)
                and re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", str(r.get("deliver", "")))):
            sys.exit(f"mailhub-relay-apply: bad entry {r!r}")
    tbdir = sys.argv[2] if len(sys.argv) > 2 else os.path.expanduser("~/.thunderbird")
    out = sys.argv[3] if len(sys.argv) > 3 else os.path.join(os.path.dirname(os.path.abspath(tbdir)),
                                                              ".mailhub-watch.json")
    report, watch = apply(relays, tbdir)
    write_json(out, {"watch": watch})
    for line in report:
        print(line)


if __name__ == "__main__":
    main()
