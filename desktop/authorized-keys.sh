#!/bin/sh
# sshd AuthorizedKeysCommand: the keys for user tb are the host user's
# authorized_keys, mounted read-only at /etc/mailhub-ssh/authorized_keys.
[ "${1:-}" = tb ] || exit 0
exec cat /etc/mailhub-ssh/authorized_keys 2>/dev/null
