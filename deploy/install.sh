#!/bin/bash
# Install a pod-mail hub for the current user as rootless Podman Quadlet
# services (systemd --user): the store, the fetcher, the admin web interface,
# and the peer-sync sidecar when the site has a peers.toml. Run it again
# after a git pull to rebuild and update.
#
#   deploy/install.sh SITE_DIR [--start]
#
# SITE_DIR holds the site's configuration and is mounted as /etc/mailhub:
#   users        passwd-file of mail users (see README); may start empty
#   admin.toml   admins = ["name", ...]: mail users who may use the admin UI
#   fetch.toml   optional, fetcher settings and hand-written accounts
#   accounts.d/  outside accounts added in the admin UI
#   peers.toml   optional, peers to sync with (see store/peers.example.toml)
#   sieve/       optional, Sieve scripts
# Passwords named in peers.toml/fetch.toml as /run/secrets/<name> are Podman
# secrets; create them yourself, for example
#   printf '%s' 'THE-PASSWORD' | podman secret create <name> -
# This script never reads or prints a secret's value.
#
# Environment:
#   MAILHUB_IMAP_PUBLISH   where IMAP is published (default 127.0.0.1:10143;
#                          empty: not published)
#   MAILHUB_ADMIN_PUBLISH  where the admin UI is published (default
#                          127.0.0.1:10180; empty: no admin UI)
#   MAILHUB_NAME           prefix for units, containers and volumes (default mailhub)
#
# For the services to run without a login session: loginctl enable-linger.
set -eu
HERE=$(cd "$(dirname "$0")/.." && pwd)
[ $# -ge 1 ] || { sed -n '2,29p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
SITE=$(cd "$1" && pwd)
START=${2:-}
N=${MAILHUB_NAME:-mailhub}
IMAP=${MAILHUB_IMAP_PUBLISH-127.0.0.1:10143}
ADMIN=${MAILHUB_ADMIN_PUBLISH-127.0.0.1:10180}
IMG=localhost/mailhub-store:latest
FIMG=localhost/mailhub-fetch:latest
Q=${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd
die() { echo "install: $*" >&2; exit 1; }

[ -f "$SITE/users" ] || touch "$SITE/users"
mkdir -p "$SITE/accounts.d"
[ -f "$SITE/admin.toml" ] || cat > "$SITE/admin.toml" <<'EOF'
# Mail users who may sign in to the admin web interface, with their mail
# password. Set the first one's password from the command line:
#   podman exec -it mailhub-admin mailhub-admin passwd NAME
admins = []
EOF
# Dovecot's auth process, the sidecar (uid 5000) and the fetcher (uid 5001)
# read the site files
chmod 755 "$SITE" "$SITE/accounts.d"; chmod 644 "$SITE/users" "$SITE/admin.toml"
for f in peers.toml fetch.toml; do [ -f "$SITE/$f" ] && chmod 644 "$SITE/$f"; done

echo "== build $IMG $FIMG"
podman build -q -t $IMG "$HERE/store" >/dev/null
podman build -q -t $FIMG "$HERE/fetcher" >/dev/null

# Podman secrets named by password_file = "/run/secrets/<name>" in a config;
# prints Secret= lines and sets SECRET_ARGS for a trial run.
secret_lines() { # file uid require_run_secrets
  local names
  names=$(podman run --rm -v "$SITE:/etc/mailhub:ro,z" --entrypoint python3 $IMG -c '
import sys, tomllib
c = tomllib.load(open(sys.argv[1], "rb"))
for p in c.get("peer", []) + c.get("account", []):
    f = p.get("password_file", "")
    if f.startswith("/run/secrets/"):
        print(f[len("/run/secrets/"):])
    elif sys.argv[2] == "1":
        raise SystemExit(f"{p.get(\"name\")}: password_file must be /run/secrets/<name>")
' "/etc/mailhub/$1" "$3") || die "$1: cannot read the password files"
  SECRET_ARGS=(); SECRET_LINES=
  for s in $(echo "$names" | sort -u); do
    podman secret exists "$s" || die "Podman secret '$s' ($1) does not exist; create it: printf '%s' 'THE-PASSWORD' | podman secret create $s -"
    SECRET_ARGS+=(--secret "$s,uid=$2,mode=0400"); SECRET_LINES+="Secret=$s,uid=$2,mode=0400"$'\n'
  done
}

mkdir -p "$Q"
cat > "$Q/$N.network" <<EOF
# pod-mail: private network of the hub's containers (written by deploy/install.sh)
[Network]
NetworkName=$N
EOF
for v in mail secrets fetch-state; do
  cat > "$Q/$N-$v.volume" <<EOF
# pod-mail volume (written by deploy/install.sh)
[Volume]
VolumeName=$N-$v
EOF
done

doveadm_secret=
podman secret exists $N-doveadm && doveadm_secret="Secret=$N-doveadm,target=mailhub-doveadm,mode=0400"
cat > "$Q/$N-store.container" <<EOF
# pod-mail store: Dovecot 2.4 + Sieve (written by deploy/install.sh)
[Unit]
Description=pod-mail store ($N)

[Container]
Image=$IMG
ContainerName=$N-store
Network=$N.network
NetworkAlias=store
Volume=$N-mail.volume:/srv/mail
Volume=$SITE:/etc/mailhub:z
${IMAP:+PublishPort=$IMAP:143}
$doveadm_secret

[Service]
Restart=always

[Install]
WantedBy=default.target
EOF
units="$N-store"

# fetcher: fetch.toml (optional) + accounts.d; restarts itself on changes
SECRET_LINES=; SECRET_ARGS=()
if [ -f "$SITE/fetch.toml" ]; then
  secret_lines fetch.toml 5001 0
fi
podman run --rm -v "$SITE:/etc/mailhub:ro,z" -v $N-secrets:/var/lib/mailhub/secrets:ro \
  ${SECRET_ARGS[@]+"${SECRET_ARGS[@]}"} $FIMG --check || die "fetch.toml/accounts.d do not validate"
cat > "$Q/$N-fetch.container" <<EOF
# pod-mail fetcher: outside IMAP accounts -> store (written by deploy/install.sh)
[Unit]
Description=pod-mail fetcher ($N)
Requires=$N-store.service
After=$N-store.service

[Container]
Image=$FIMG
ContainerName=$N-fetch
Network=$N.network
Volume=$SITE:/etc/mailhub:ro,z
Volume=$N-fetch-state.volume:/state:U
Volume=$N-secrets.volume:/var/lib/mailhub/secrets:ro
${SECRET_LINES}
[Service]
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF
units="$units $N-fetch"

if [ -n "$ADMIN" ]; then
  cat > "$Q/$N-admin.container" <<EOF
# pod-mail admin web interface (written by deploy/install.sh)
[Unit]
Description=pod-mail admin ($N)
Requires=$N-store.service
After=$N-store.service

[Container]
Image=$IMG
ContainerName=$N-admin
Network=$N.network
Volume=$SITE:/etc/mailhub:z
Volume=$N-secrets.volume:/var/lib/mailhub/secrets
PublishPort=$ADMIN:8080
Exec=admin

[Service]
Restart=always

[Install]
WantedBy=default.target
EOF
  units="$units $N-admin"
else
  rm -f "$Q/$N-admin.container"
fi

if [ -f "$SITE/peers.toml" ]; then
  secret_lines peers.toml 5000 1
  podman run --rm --user 5000 -v "$SITE:/etc/mailhub:ro,z" ${SECRET_ARGS[@]+"${SECRET_ARGS[@]}"} $IMG peersync --check \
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
Volume=$SITE:/etc/mailhub:ro,z
${SECRET_LINES}Exec=peersync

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
[ -n "$ADMIN" ] && grep -q '^admins = \[\]' "$SITE/admin.toml" && cat <<EOF
== admin UI on http://$ADMIN/ (from elsewhere: ssh -L ${ADMIN##*:}:$ADMIN <this host>)
   no admins yet: add one to $SITE/admin.toml, then set its password:
     podman exec -it $N-admin mailhub-admin passwd NAME
EOF
exit 0
