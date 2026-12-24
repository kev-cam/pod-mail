#!/bin/sh
# Start Dovecot in the foreground. Configuration that belongs to the site
# (users, global Sieve) is mounted at /etc/mailhub.
set -eu
# Sidecar mode: two-way sync of the local users with peers (see peers.toml).
if [ "${1:-}" = peersync ]; then
  shift
  exec /usr/local/bin/mailhub-peersync "$@"
fi
# Admin mode: the web interface for users and outside accounts.
if [ "${1:-}" = admin ]; then
  shift
  [ $# -gt 0 ] || set -- serve
  exec /usr/local/bin/mailhub-admin "$@"
fi
mkdir -p /srv/mail /etc/mailhub/sieve /run/dovecot
chown vmail:vmail /srv/mail
[ -f /etc/mailhub/users ] || { echo "mailhub-store: /etc/mailhub/users missing" >&2; exit 1; }
[ -f /etc/mailhub/sieve/before.sieve ] || printf 'require ["fileinto"];\n' > /etc/mailhub/sieve/before.sieve
# Deliveries run as vmail, which cannot write the compiled global script next
# to it, so compile it here (as root) on every start; a broken script is
# reported but does not stop the store.
sievec /etc/mailhub/sieve/before.sieve ||
  echo "mailhub-store: /etc/mailhub/sieve/before.sieve does not compile" >&2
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
# Accept syncs from peers only when a doveadm password is provided
# (podman secret mailhub-doveadm). Dovecot reads the password from the file.
DOVEADM_SECRET=${MAILHUB_DOVEADM_SECRET:-/run/secrets/mailhub-doveadm}
mkdir -p /run/mailhub
if [ -s "$DOVEADM_SECRET" ]; then
  cat > /run/mailhub/doveadm.conf <<EOF
doveadm_password = <$DOVEADM_SECRET
service doveadm {
  inet_listener doveadm {
    port = 12345
  }
}
EOF
else
  rm -f /run/mailhub/doveadm.conf
fi
# IMAP over TLS for the network: a self-signed certificate kept in the site
# (SITE/tls), made again when the host's names change.
if [ -n "${MAILHUB_TLS_SAN:-}" ]; then
  t=/etc/mailhub/tls
  mkdir -p "$t"
  # (san holds what the certificate was made for; "2" = valid from a day
  # back, for clients whose clocks are behind the host's)
  if [ ! -s "$t/cert.pem" ] || [ ! -s "$t/key.pem" ] || [ "$(cat "$t/san" 2>/dev/null)" != "2 $MAILHUB_TLS_SAN" ]; then
    cn=${MAILHUB_TLS_SAN%%,*}; cn=${cn#*:}
    nb=$(date -u -d @$(($(date +%s) - 86400)) +%Y%m%d%H%M%SZ)
    (umask 077; openssl req -x509 -newkey rsa:3072 -sha256 -not_before "$nb" -days 3650 -nodes \
      -keyout "$t/key.pem" -out "$t/cert.pem" -subj "/CN=$cn/O=pod-mail hub" \
      -addext "subjectAltName=$MAILHUB_TLS_SAN" 2>/dev/null)
    chmod 644 "$t/cert.pem"
    printf '2 %s\n' "$MAILHUB_TLS_SAN" > "$t/san"
    echo "mailhub-store: new TLS certificate for $MAILHUB_TLS_SAN"
  fi
  cat > /run/mailhub/tls.conf <<EOF
ssl = yes
ssl_server_cert_file = $t/cert.pem
ssl_server_key_file = $t/key.pem
service imap-login {
  inet_listener imaps {
    port = 993
    ssl = yes
  }
}
EOF
else
  echo 'ssl = no' > /run/mailhub/tls.conf
fi
doveconf -n >/dev/null
# The users' Thunderbird filters (SITE/rules/USER.dat) on their new mail,
# and the agent's side of it (SITE/agent/USER.json). The spool is shared
# with the desktop (which sends and asks Claude, as user tb) and the admin
# service, so its folders are open to all three.
mkdir -p /etc/mailhub/rules /etc/mailhub/agent
for d in "" send send/active send/sent send/failed drafts agent agent/queue agent/result expand expand/queue expand/result act act/queue act/result filters status; do
  mkdir -p /var/spool/mailhub/$d && chmod 777 /var/spool/mailhub/$d
done
(
  sleep 3
  while :; do
    mailhub-rules serve || true
    echo "mailhub-store: mailhub-rules ended; starting it again in 10 s" >&2
    sleep 10
  done
) &
exec dovecot -F
