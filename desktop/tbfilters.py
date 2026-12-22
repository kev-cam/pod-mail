#!/usr/bin/python3
# mailhub desktop: the hub users' filters in the desktop's Thunderbird, for its
# Message Filters editor.
#   mailhub-tbfilters needed    exit 0 if Thunderbird must be stopped to bring them in
#   mailhub-tbfilters apply     bring them in (Thunderbird must not be running)
#
# The store keeps, in the spool, filters/USER.dat (a user's filters, their
# folders pointed at the account below) and filters/USER.json (the account's
# host, name and folders). For each, every profile gets an account
# "Hub filters: USER": a local account (like Local Folders) that never gets
# mail, so Thunderbird never runs these filters itself; its folders are the
# user's mailboxes on the hub (empty here), for the editor's folder lists.
# Its filter file is the hub's copy; what is changed in the editor is copied
# back to the hub by the admin service, which finds the files in
# ~/.mailhub-tbfilters.json ("populated": the copy last put there, so that an
# unchanged file is not copied back). A change on the hub (a file uploaded in
# the admin UI) needs Thunderbird stopped, as it reads its filters at start;
# `needed` says when. An account whose user is no longer listed goes.
# Settings only: no password is read or written. Part of pod-mail, GPLv3.
import glob
import hashlib
import json
import os
import re
import shutil
import sys

SPOOL = os.environ.get("MAILHUB_SPOOL", "/var/spool/mailhub")
TBDIR = os.environ.get("MAILHUB_TBDIR", os.path.expanduser("~/.thunderbird"))
STATE = os.environ.get("MAILHUB_TBFILTERS_STATE",
                       os.path.join(os.path.dirname(os.path.abspath(TBDIR)), ".mailhub-tbfilters.json"))
PREF_RE = re.compile(r'^user_pref\("([^"]+)",\s*(.*)\);\s*$')
USER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MARK = "mailhub_filters"            # mail.server.KEY.mailhub_filters = the hub user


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

    def keys(self, kind):
        """The NAMEs of mail.KIND.NAME.* prefs."""
        out = set()
        for k in self.values:
            m = re.match(rf"^mail\.{kind}\.([A-Za-z0-9_]+)\.", k)
            if m:
                out.add(m.group(1))
        return out

    def accounts(self):
        return [a for a in str(self.get("mail.accountmanager.accounts", "")).split(",") if a]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def exports():
    """{user: (meta, filter file bytes)} from the spool."""
    out = {}
    for j in sorted(glob.glob(os.path.join(SPOOL, "filters", "*.json"))):
        try:
            with open(j, encoding="utf-8") as f:
                meta = json.load(f)
            with open(j[:-5] + ".dat", "rb") as f:
                data = f.read()
        except (OSError, ValueError):
            continue
        user = meta.get("user")
        if (not isinstance(user, str) or not USER_RE.match(user) or meta.get("host") != f"hub-{user}"
                or sha(data) != meta.get("sha")):
            continue                     # half written, or not ours: next time
        out[user] = (meta, data)
    return out


def profiles():
    return sorted(os.path.dirname(p) for p in glob.glob(os.path.join(TBDIR, "*", "prefs.js")))


def hub_servers(prefs):
    """{user: server key} of the "Hub filters" accounts in a profile."""
    return {prefs.get(f"mail.server.{k}.{MARK}"): k for k in prefs.keys("server")
            if isinstance(prefs.get(f"mail.server.{k}.{MARK}"), str)}


def server_dir(profile, prefs, key):
    rel = prefs.get(f"mail.server.{key}.directory-rel", "")
    if isinstance(rel, str) and rel.startswith("[ProfD]"):
        d = os.path.join(profile, rel[len("[ProfD]"):])
        if os.path.realpath(d).startswith(os.path.realpath(profile) + os.sep):
            return d
    return None


def read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st.get("accounts"), dict) else {"accounts": {}}
    except (OSError, ValueError, AttributeError):
        return {"accounts": {}}


def save_state(st):
    new = json.dumps(st, indent=1, sort_keys=True) + "\n"
    try:
        with open(STATE, encoding="utf-8") as f:
            if f.read() == new:
                return
    except FileNotFoundError:
        pass
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(new)
    os.chmod(tmp, 0o644)
    os.replace(tmp, STATE)


def filter_file(profile, prefs, key):
    d = server_dir(profile, prefs, key)
    return os.path.join(d, "msgFilterRules.dat") if d else None


def needed():
    """What would need Thunderbird stopped; [] if nothing. Records, on the
    way, a file the editor made equal to the hub's copy as the one put there."""
    ex, st, why = exports(), load_state(), []
    for profile in profiles():
        pname = os.path.basename(profile)
        try:
            prefs = Prefs(os.path.join(profile, "prefs.js"))
        except OSError:
            continue
        have = hub_servers(prefs)
        for user in sorted(set(have) - set(ex)):
            why.append(f"{pname}: {user} is no longer a hub user")
        for user, (meta, data) in ex.items():
            key = have.get(user)
            if not key:
                why.append(f"{pname}: no account for {user} yet")
                continue
            path = filter_file(profile, prefs, key)
            entry = st["accounts"].get(f"{pname}/{user}", {})
            now = read(path) if path else None
            if now is not None and sha(now) == meta["sha"]:
                if entry.get("populated") != meta["sha"]:
                    entry["populated"] = meta["sha"]
                    st["accounts"][f"{pname}/{user}"] = entry
            elif meta["sha"] != entry.get("populated"):
                why.append(f"{pname}: {user}'s filters changed on the hub")
    save_state(st)
    return why


def make_folders(d, folders):
    """Empty local folders (mbox files; NAME.sbd holds the subfolders of NAME)."""
    for f in folders:
        parts = [p for p in f.split("/") if p and p not in (".", "..")]
        if not parts:
            continue
        where = d
        for p in parts[:-1]:
            if not os.path.exists(os.path.join(where, p)):
                open(os.path.join(where, p), "a").close()
            where = os.path.join(where, p + ".sbd")
            os.makedirs(where, exist_ok=True)
        if not os.path.exists(os.path.join(where, parts[-1])):
            open(os.path.join(where, parts[-1]), "a").close()


def add_account(prefs, meta):
    taken = prefs.keys("server")
    n = 1
    while f"server{n}" in taken:
        n += 1
    key = f"server{n}"
    accounts = prefs.accounts()
    n = 1
    while f"account{n}" in accounts or f"account{n}" in prefs.keys("account"):
        n += 1
    acct = f"account{n}"
    host = meta["host"]
    prefs.set(f"mail.server.{key}.type", "none")
    prefs.set(f"mail.server.{key}.hostname", host)
    prefs.set(f"mail.server.{key}.userName", "nobody")
    prefs.set(f"mail.server.{key}.name", meta["name"])
    prefs.set(f"mail.server.{key}.directory-rel", f"[ProfD]Mail/{host}")
    prefs.set(f"mail.server.{key}.{MARK}", meta["user"])
    prefs.set(f"mail.account.{acct}.server", key)
    prefs.set("mail.accountmanager.accounts", ",".join(accounts + [acct]))
    return key


def remove_account(profile, prefs, key):
    d = server_dir(profile, prefs, key)
    accounts = prefs.accounts()
    mine = [a for a in prefs.keys("account") if prefs.get(f"mail.account.{a}.server") == key]
    for k in [k for k in prefs.values if k.startswith(f"mail.server.{key}.")]:
        prefs.delete(k)
    for a in mine:
        for k in [k for k in prefs.values if k.startswith(f"mail.account.{a}.")]:
            prefs.delete(k)
    prefs.set("mail.accountmanager.accounts", ",".join(a for a in accounts if a not in mine))
    if d and os.path.isdir(d):
        shutil.rmtree(d)


def write_file(path, data):
    old = read(path)
    if old == data:
        return False
    if old is not None:
        with open(path + ".mailhub-prev", "wb") as f:   # the copy it replaced, just in case
            f.write(old)
    tmp = path + ".mailhub-tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return True


def apply():
    ex, st, report = exports(), load_state(), []
    seen = set()
    for profile in profiles():
        pname = os.path.basename(profile)
        prefs = Prefs(os.path.join(profile, "prefs.js"))
        have = hub_servers(prefs)
        for user in sorted(set(have) - set(ex)):
            remove_account(profile, prefs, have.pop(user))
            st["accounts"].pop(f"{pname}/{user}", None)
            report.append(f"{pname}: removed Hub filters: {user}")
        for user, (meta, data) in sorted(ex.items()):
            key = have.get(user)
            new = not key
            if new:
                key = add_account(prefs, meta)
                report.append(f"{pname}: added {meta['name']}")
            prefs.set(f"mail.server.{key}.name", meta["name"])
            d = server_dir(profile, prefs, key)
            if not d:
                report.append(f"{pname}: {meta['name']}: its folder is outside the profile; left alone")
                continue
            os.makedirs(d, exist_ok=True)
            make_folders(d, meta.get("folders") or [])
            path = os.path.join(d, "msgFilterRules.dat")
            entry = st["accounts"].setdefault(f"{pname}/{user}", {})
            if new or entry.get("populated") != meta["sha"]:
                if write_file(path, data):
                    report.append(f"{pname}: {user}'s filters brought in from the hub")
                entry["populated"] = meta["sha"]
            entry.update({"user": user, "profile": pname, "server": key,
                          "file": os.path.relpath(path, TBDIR)})
            seen.add(f"{pname}/{user}")
        prefs.save()
    for k in [k for k in st["accounts"] if k not in seen]:
        del st["accounts"][k]
    save_state(st)
    return report


def main():
    cmd = sys.argv[1:2]
    if cmd == ["needed"]:
        why = needed()
        for w in why:
            print(w)
        sys.exit(0 if why else 1)
    if cmd == ["apply"]:
        for line in apply():
            print(line)
        return
    sys.exit("usage: mailhub-tbfilters needed|apply")


if __name__ == "__main__":
    main()
