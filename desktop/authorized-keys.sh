#!/bin/sh
# sshd AuthorizedKeysCommand: the keys for user tb are the hub's desktop
# keys (SITE/desktop-keys/authorized_keys, managed in the admin UI), whose
# directory is mounted read-only at /etc/mailhub-ssh. The same keys may log
# in as signin (admin sign-in links) while the admin service keeps the key
# for those links, that is while ssh_signin is on in its admin.toml.
case "${1:-}" in
  tb) ;;
  signin) [ -s /run/mailhub-signin/key ] || exit 0;;
  *) exit 0;;
esac
exec cat /etc/mailhub-ssh/authorized_keys 2>/dev/null
