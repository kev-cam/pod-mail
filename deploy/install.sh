#!/bin/bash
# Install a pod-mail hub for the current user as rootless Podman Quadlet
# services (systemd --user): the store, and the peer-sync sidecar when the
# site has a peers.toml. Run it again after a git pull to rebuild and update.
#
#   deploy/install.sh SITE_DIR [--start]
#
# SITE_DIR holds the site's configuration and is mounted as /etc/mailhub:
#   users        passwd-file of mail users (see README)
#   peers.toml   optional, peers to sync with (see store/peers.example.toml)
#   sieve/       optional, Sieve scripts
# Peer passwords are Podman secrets named after the password_file in
# peers.toml (/run/secrets/<name>); create them yourself, for example
#   printf '%s' 'THE-PASSWORD' | podman secret create <name> -
# This script never reads or prints a secret's value.
#
# Environment:
#   MAILHUB_IMAP_PUBLISH  where IMAP is published (default 127.0.0.1:10143;
#                         empty: not published)
#   MAILHUB_NAME          prefix for units, container and volume (default mailhub)
#
# For the services to run without a login session: loginctl enable-linger.
set -eu
HERE=$(cd "$(dirname "$0")/.." && pwd)
[ $# -ge 1 ] || { sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
SITE=$(cd "$1" && pwd)
START=${2:-}
N=${MAILHUB_NAME:-mailhub}
IMAP=${MAILHUB_IMAP_PUBLISH-127.0.0.1:10143}
IMG=localhost/mailhub-store:latest
Q=${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd
die() { echo "install: $*" >&2; exit 1; }

[ -f "$SITE/users" ] || die "$SITE/users missing (one line per mail user, see README)"
# Dovecot's auth process and the sidecar (uid 5000) read the site files
chmod 755 "$SITE"; chmod 644 "$SITE/users"
[ -f "$SITE/peers.toml" ] && chmod 644 "$SITE/peers.toml"

echo "== build $IMG"
podman build -q -t $IMG "$HERE/store" >/dev/null

mkdir -p "$Q"
cat > "$Q/$N-mail.volume" <<EOF
# pod-mail: the Maildirs (written by deploy/install.sh)
[Volume]
VolumeName=$N-mail
EOF

doveadm_secret=
podman secret exists $N-doveadm && doveadm_secret="Secret=$N-doveadm,target=mailhub-doveadm,mode=0400"
cat > "$Q/$N-store.container" <<EOF
# pod-mail store: Dovecot 2.4 + Sieve (written by deploy/install.sh)
[Unit]
Description=pod-mail store ($N)

[Container]
Image=$IMG
ContainerName=$N-store
Volume=$N-mail.volume:/srv/mail
Volume=$SITE:/etc/mailhub:Z
${IMAP:+PublishPort=$IMAP:143}
$doveadm_secret

[Service]
Restart=always

[Install]
WantedBy=default.target
EOF

units="$N-store"
if [ -f "$SITE/peers.toml" ]; then
  # secrets named by password_file = "/run/secrets/<name>"
  secrets=$(podman run --rm -v "$SITE:/etc/mailhub:ro,Z" --entrypoint python3 $IMG -c '
import tomllib
c = tomllib.load(open("/etc/mailhub/peers.toml", "rb"))
for p in c.get("peer", []):
    f = p.get("password_file", "")
    if f.startswith("/run/secrets/"):
        print(f[len("/run/secrets/"):])
    else:
        raise SystemExit(f"peer {p.get(\"name\")}: password_file must be /run/secrets/<name>")
') || die "peers.toml: cannot read the password files"
  args=(); lines=
  for s in $(echo "$secrets" | sort -u); do
    podman secret exists "$s" || die "Podman secret '$s' (peers.toml) does not exist; create it: printf '%s' 'THE-PASSWORD' | podman secret create $s -"
    args+=(--secret "$s,uid=5000,mode=0400"); lines+="Secret=$s,uid=5000,mode=0400"$'\n'
  done
  podman run --rm --user 5000 -v "$SITE:/etc/mailhub:ro,Z" "${args[@]}" $IMG peersync --check \
    || die "peers.toml does not validate"
  cat > "$Q/$N-peersync.container" <<EOF
# pod-mail peer sync sidecar (written by deploy/install.sh)
[Unit]
Description=pod-mail peer sync ($N)
Requires=$N-store.service
After=$N-store.service

[Container]
Image=$IMG
ContainerName=$N-peersync
User=5000
Volume=$N-mail.volume:/srv/mail
Volume=$SITE:/etc/mailhub:ro,Z
${lines}Exec=peersync

[Service]
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF
  units="$units $N-peersync"
else
  rm -f "$Q/$N-peersync.container"
fi

systemctl --user daemon-reload
echo "== units: $units (in $Q)"
if [ "$START" = --start ]; then
  systemctl --user restart $units
  sleep 3
  systemctl --user --no-pager --lines=0 status $units | grep -E '^\S|Active:'
else
  echo "start with: systemctl --user restart $units"
fi
