#!/usr/bin/python3
# mailhub desktop: make the desktop's Thunderbird relay new mail into the hub.
#   mailhub-relay-apply RELAY_TOML [THUNDERBIRD_DIR]
#
# Thunderbird must not be running (it rewrites prefs.js when it exits).
# RELAY_TOML (written by the admin UI) lists, per Thunderbird profile and
# incoming server, the hub mail user its new mail goes to:
#
#   [[relay]]
#   profile = "abcd1234.default"
#   server = "server3"
#   deliver = "simguru"
#
# For each profile this
#   - adds an IMAP account for each hub user named (server "store", port 143,
#     normal password: Thunderbird asks for it once and keeps it itself),
#   - gives each relayed server a "mailhub relay" message filter that copies
#     every new message to that user's INBOX on the hub, and removes it from
#     servers no longer relayed,
#   - turns off offline copies ("Keep messages for this account on this
#     computer") on the relayed servers and the hub accounts: the provider and
#     the hub hold the mail, Thunderbird only passes it on.
# Settings only: Thunderbird's saved passwords are never read or written.
# Running it again with the same file changes nothing.
import glob
import json
import os
import re
import sys
import tomllib

HUB_HOST = os.environ.get("MAILHUB_STORE_HOST", "store")
FILTER_NAME = "mailhub relay"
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

    def save(self):
        if not self.changed:
            return False
        tmp = self.path + ".mailhub-tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(self.lines) + "\n")
        os.replace(tmp, self.path)
        return True

    def servers(self):
        keys = set()
        for k in self.values:
            m = re.match(r"^mail\.server\.([A-Za-z0-9_]+)\.type$", k)
            if m:
                keys.add(m.group(1))
        return sorted(keys, key=lambda x: (len(x), x))

    def free(self, kind):
        used = {int(m.group(1)) for k in self.values
                for m in [re.match(rf"^mail\.{kind}\.{kind}(\d+)\.", k)] if m}
        n = 1
        while n in used:
            n += 1
        return f"{kind}{n}"


def server_dir(prefs, key, profile):
    rel = prefs.get(f"mail.server.{key}.directory-rel")
    if isinstance(rel, str) and rel.startswith("[ProfD]"):
        return os.path.join(profile, rel[len("[ProfD]"):])
    absdir = prefs.get(f"mail.server.{key}.directory")
    if isinstance(absdir, str) and absdir:
        return absdir
    return os.path.join(profile, "ImapMail", str(prefs.get(f"mail.server.{key}.hostname", key)))


def hub_server(prefs, user):
    """The key of the hub account for user, added if missing."""
    for key in prefs.servers():
        if (prefs.get(f"mail.server.{key}.hostname") == HUB_HOST
                and prefs.get(f"mail.server.{key}.userName") == user
                and prefs.get(f"mail.server.{key}.type") == "imap"):
            break
    else:
        key = prefs.free("server")
        account = prefs.free("account")
        for k, v in (("type", "imap"), ("hostname", HUB_HOST), ("realhostname", HUB_HOST), ("port", 143),
                     ("socketType", 0), ("authMethod", 3), ("userName", user), ("realuserName", user),
                     ("name", f"Mail hub ({user})"), ("directory-rel", f"[ProfD]ImapMail/{HUB_HOST}-{user}"),
                     ("login_at_startup", True), ("check_new_mail", False), ("mailhub_relay", True)):
            prefs.set(f"mail.server.{key}.{k}", v)
        prefs.set(f"mail.account.{account}.server", key)
        accounts = [a for a in str(prefs.get("mail.accountmanager.accounts", "")).split(",") if a]
        prefs.set("mail.accountmanager.accounts", ",".join(accounts + [account]))
    prefs.set(f"mail.server.{key}.offline_download", False)
    return key


def without_relay_filter(text):
    """The filter file without our block (blocks start at a name= line)."""
    out, skip = [], False
    for line in text.splitlines():
        if line.startswith("name="):
            skip = line == f'name="{FILTER_NAME}"'
        if not skip:
            out.append(line)
    return out


def set_filter(path, target):
    """Give the server's filter file our block copying to target (a folder URI), or none."""
    try:
        with open(path, encoding="utf-8") as f:
            old = f.read()
    except FileNotFoundError:
        old = ""
    lines = without_relay_filter(old)
    if not any(l.startswith("version=") for l in lines):
        lines = ['version="9"', 'logging="no"'] + lines
    if target:
        lines += [f'name="{FILTER_NAME}"', 'enabled="yes"', 'type="17"', 'action="Copy to folder"',
                  f'actionValue="{target}"', 'condition="ALL"']
    new = "\n".join(lines) + "\n"
    if new == old or (not target and not old):
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".mailhub-tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(new)
    os.replace(tmp, path)
    return True


def apply(relays, tbdir):
    report = []
    for pj in sorted(glob.glob(os.path.join(tbdir, "*", "prefs.js"))):
        profile = os.path.dirname(pj)
        pname = os.path.basename(profile)
        prefs = Prefs(pj)
        mine = {r["server"]: r["deliver"] for r in relays if r.get("profile") == pname}
        changed = []
        for key in prefs.servers():
            if prefs.get(f"mail.server.{key}.type") not in ("imap", "pop3"):
                continue
            if prefs.get(f"mail.server.{key}.hostname") == HUB_HOST:
                continue
            user = mine.get(key)
            target = None
            if user:
                hub = hub_server(prefs, user)
                target = f"imap://{user}@{HUB_HOST}/INBOX"
                prefs.set(f"mail.server.{key}.offline_download", False)
                report.append(f"{pname}: {prefs.get(f'mail.server.{key}.name', key)} -> {user} ({hub})")
            if set_filter(os.path.join(server_dir(prefs, key, profile), "msgFilterRules.dat"), target):
                changed.append(key)
        missing = set(mine) - set(prefs.servers())
        for key in sorted(missing):
            report.append(f"{pname}: no server {key} in this profile")
        if prefs.save() or changed:
            report.append(f"{pname}: updated")
    return report


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: mailhub-relay-apply RELAY_TOML [THUNDERBIRD_DIR]")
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
    for line in apply(relays, tbdir):
        print(line)


if __name__ == "__main__":
    main()
