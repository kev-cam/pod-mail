#!/bin/sh
# sshd AuthorizedKeysCommand: the keys for user tb are the hub's desktop
# keys (SITE/desktop-keys/authorized_keys, managed in the admin UI), whose
# directory is mounted read-only at /etc/mailhub-ssh.
[ "${1:-}" = tb ] || exit 0
exec cat /etc/mailhub-ssh/authorized_keys 2>/dev/null
