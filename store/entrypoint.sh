#!/bin/sh
# Start Dovecot in the foreground. Configuration that belongs to the site
# (users, global Sieve) is mounted at /etc/mailhub.
set -eu
mkdir -p /srv/mail /etc/mailhub/sieve /run/dovecot
chown vmail:vmail /srv/mail
[ -f /etc/mailhub/users ] || { echo "mailhub-store: /etc/mailhub/users missing" >&2; exit 1; }
[ -f /etc/mailhub/sieve/before.sieve ] || printf 'require ["fileinto"];\n' > /etc/mailhub/sieve/before.sieve
# Per-user Sieve scripts may be dropped in /etc/mailhub/sieve/users/<user>.sieve;
# they are installed as the user's active script on start.
if [ -d /etc/mailhub/sieve/users ]; then
  for f in /etc/mailhub/sieve/users/*.sieve; do
    [ -e "$f" ] || continue
    u=$(basename "$f" .sieve)
    d=/srv/mail/$u/sieve
    mkdir -p "$d"
    cp "$f" "$d/main.sieve"
    ln -sf sieve/main.sieve "/srv/mail/$u/.dovecot.sieve"
    chown -R vmail:vmail "/srv/mail/$u"
  done
fi
doveconf -n >/dev/null
exec dovecot -F
