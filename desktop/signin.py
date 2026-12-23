#!/usr/bin/env python3
"""mailhub-signin: the forced command of the desktop's "signin" ssh login.

    ssh -p PORT -L 8080:admin:8080 signin@HOST

With one of the hub's desktop keys this prints a one-time link that signs in
to the admin pages (as the hub's admin, no password), good for a few minutes,
and then keeps the ssh connection, and so the -L way to the admin pages,
open until the client ends it (Ctrl-C).

The link is signed with the key the admin service keeps in its site's setup
directory; the desktop's root copies it to /run/mailhub-signin/key, which
only this login (Linux user signin) can read: not Thunderbird's user tb, nor
anything else running in the desktop. sshd tells it which key signed in
(ExposeAuthInfo), and the link names that key, so the admin page can say
whose sign-in it was and refuse a key taken out since.

Copyright (c) 2026 D. Kevin Cameron. Licensed under GPLv3; see LICENSE.
"""
import base64
import hashlib
import hmac
import os
import secrets
import sys
import time

KEY = os.environ.get("MAILHUB_SIGNIN_KEY", "/run/mailhub-signin/key")
SECONDS = 300


def key_fingerprint():
    """The SHA256 fingerprint of the public key this ssh login used."""
    path = os.environ.get("SSH_USER_AUTH", "")
    try:
        with open(path, encoding="ascii", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[0] == "publickey":
                    digest = hashlib.sha256(base64.b64decode(parts[2])).digest()
                    return base64.b64encode(digest).decode().rstrip("=")
    except (OSError, ValueError):
        pass
    return None


def token(key, fp, now):
    # the same as make_link_token in store/mailhub_admin.py
    fpb = fp.replace("+", "-").replace("/", "_")
    payload = f"{secrets.token_urlsafe(16)}.{int(now + SECONDS)}.{fpb}"
    mac = hmac.new(key.encode(), b"mailhub-signin\0" + payload.encode(), hashlib.sha256).digest()
    return payload + "." + base64.urlsafe_b64encode(mac).decode().rstrip("=")


def main():
    out = sys.stdout
    try:
        with open(KEY, encoding="ascii") as f:
            key = f.read().strip()
    except OSError:
        key = ""
    if not key:
        print("Sign-in links over ssh are turned off on this hub (admin pages, Desktop keys).", file=out)
        return 1
    fp = key_fingerprint()
    if not fp:
        print("mailhub-signin: cannot tell which key signed in", file=out)
        return 1
    link = f"http://127.0.0.1:8080/ssh-signin?t={token(key, fp, time.time())}"
    print(f"""Admin sign-in for this mail hub, with your key SHA256:{fp}

  {link}

Open it within {SECONDS // 60} minutes; it works once. It is for this ssh
connection's -L 8080:admin:8080 (or for the browser inside the hub's desktop).
If you gave -L another local port, change 8080 in the link to that port.

The way to the admin pages stays open until you end this with Ctrl-C.""", file=out, flush=True)
    try:
        while sys.stdin.buffer.read(4096):
            pass
    except (OSError, KeyboardInterrupt):
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
