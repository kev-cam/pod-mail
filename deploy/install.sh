#!/bin/bash
# Install a pod-mail hub for the current user as rootless Podman Quadlet
# services (systemd --user): the store, the fetcher, the admin web interface,
# and the peer-sync sidecar when the site has a peers.toml. Run it again
# after a git pull to rebuild and update.
#
#   deploy/install.sh SITE_DIR [--start] [--admin NAME]
#
# Run it as the ordinary user the hub belongs to (not root, not through su:
# log in as that user, e.g. over ssh). --start starts (or restarts) the
# services and, while no admin can sign in, prints a one-time link to set
# the first admin up in the browser. --admin NAME does it on the command
# line instead: makes NAME an admin and asks for its mail password. SITE_DIR
# is created if missing. A first install is therefore just:
#   deploy/install.sh ~/mailhub-site --start
#
# SITE_DIR holds the site's configuration and is mounted as /etc/mailhub:
#   users        passwd-file of mail users (see README); may start empty
#   admin.toml   admins = ["name", ...]: mail users who may use the admin UI
#   fetch.toml   optional, fetcher settings and hand-written accounts
#   accounts.d/  outside accounts added in the admin UI
#   desktop-keys/ ssh keys that may open the Thunderbird desktop: managed in
#                the admin UI; each run copies in your own public keys
#                (~/.ssh/*.pub and the plain lines of ~/.ssh/authorized_keys),
#                except keys removed in the UI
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
#   MAILHUB_IMAPS_PUBLISH  where IMAP over TLS is published for other machines,
#                          e.g. 192.168.1.20:10993 (default empty: not
#                          published). The store makes a self-signed
#                          certificate for this host's name and that address.
#   MAILHUB_ADMIN_PUBLISH  where the admin UI is published (default
#                          127.0.0.1:10180; empty: no admin UI)
#   MAILHUB_ADMIN_URL      the admin UI's address in the agent's requests for
#                          approval by email, when people reach it another way
#                          (a proxy, say) than MAILHUB_ADMIN_PUBLISH
#   MAILHUB_DESKTOP_PUBLISH  where the Thunderbird desktop's ssh is published
#                          (default 127.0.0.1:2222; empty: no desktop)
#   MAILHUB_DESKTOP_SERVER the desktop's session: auto (the default: our
#                          TightVNC, Xtightvnc -xpra, when the image has it,
#                          else Xpra), tightvnc or xpra
#   MAILHUB_VNC_GEOMETRY   the TightVNC session's screen (default 2560x1440)
#   MAILHUB_XPRA_HOSTS     more find-xpra hosts.d directories to list the
#                          desktop in (it always goes in your own)
#   MAILHUB_LOCAL_KEYS     files to copy desktop keys from (default
#                          ~/.ssh/*.pub ~/.ssh/authorized_keys; "none": none)
#   MAILHUB_EXPAND_BROWSER the DevTools port of a Chromium of yours, running
#                          on this machine with --remote-debugging-port=PORT,
#                          for link expansion to use instead of the desktop's
#                          own (kept in SITE/expand-browser; "none": back to
#                          the desktop's). It is reached through a socket in
#                          SITE/cdp, not a network.
#   MAILHUB_NAME           prefix for units, containers and volumes (default mailhub)
#   MAILHUB_IMAGE_TAG      tag of the images built and run (default latest)
#   MAILHUB_BACKUP_TIME    when the nightly backup runs (default 03:30, local time)
#   MAILHUB_BACKUP_DIRS    host directories (a second disk, a share) that backups
#                          may be kept in, colon-separated (default none)
#   MAILHUB_VAULT_PUBLISH  where the vault, which keeps other hubs' backups
#                          (and makes this hub a mirror of one), is published
#                          for them (default: MAILHUB_IMAPS_PUBLISH's address,
#                          port 10022; empty: no vault)
#   MAILHUB_VAULT_ADDRESS  the name or address other hubs reach the vault at,
#                          put in its pairing codes (default: the published
#                          address, or this host's name when that is 0.0.0.0)
#
# It also installs the documents (docs/) as manual pages in ~/.local/share/man
# (man pod-mail) and as the admin interface's Help.
#
# For the services to run without a login session: loginctl enable-linger.
set -eu
HERE=$(cd "$(dirname "$0")/.." && pwd)
usage() { sed -n '2,/^set -eu/{/^#/p}' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
[ $# -ge 1 ] || usage
case "$1" in -*) usage;; esac
mkdir -p "$1"
SITE=$(cd "$1" && pwd); shift
START= ADMIN_NAME=
while [ $# -gt 0 ]; do
  case "$1" in
    --start) START=--start;;
    --admin) [ $# -ge 2 ] || usage; ADMIN_NAME=$(echo "$2" | tr A-Z a-z); START=--start; shift;;
    *) usage;;
  esac
  shift
done
N=${MAILHUB_NAME:-mailhub}
IMAP=${MAILHUB_IMAP_PUBLISH-127.0.0.1:10143}
IMAPS=${MAILHUB_IMAPS_PUBLISH-}
HOSTNAME_=$(hostname)
FQDN=$(hostname -f 2>/dev/null || true)
TLS_SAN=
if [ -n "$IMAPS" ]; then
  TLS_SAN="DNS:$HOSTNAME_"
  case "$FQDN" in ""|"$HOSTNAME_"|localhost*) ;; *) TLS_SAN="$TLS_SAN,DNS:$FQDN";; esac
  ia=${IMAPS%:*}; ia=${ia#[}; ia=${ia%]}
  case "$ia" in ""|0.0.0.0|::) ;; *:*|[0-9]*) TLS_SAN="$TLS_SAN,IP:$ia";; *) TLS_SAN="$TLS_SAN,DNS:$ia";; esac
fi
ADMIN=${MAILHUB_ADMIN_PUBLISH-127.0.0.1:10180}
ADMIN_URL=${MAILHUB_ADMIN_URL:-}
if [ -n "$ADMIN" ] && [ -z "$ADMIN_URL" ]; then
  case "$ADMIN" in 0.0.0.0:*|\[::\]:*) ADMIN_URL=http://${FQDN:-$HOSTNAME_}:${ADMIN##*:};; *) ADMIN_URL=http://$ADMIN;; esac
fi
TAG=${MAILHUB_IMAGE_TAG:-latest}
IMG=localhost/mailhub-store:$TAG
FIMG=localhost/mailhub-fetch:$TAG
DIMG=localhost/mailhub-desktop:$TAG
BIMG=localhost/mailhub-backup:$TAG
BACKUP_TIME=${MAILHUB_BACKUP_TIME:-03:30}
BACKUP_DIRS=${MAILHUB_BACKUP_DIRS:-}
if [ -n "${MAILHUB_VAULT_PUBLISH+x}" ]; then
  VAULT_PUB=$MAILHUB_VAULT_PUBLISH
else
  VAULT_PUB=
  va=${IMAPS%:*}
  case "$va" in ""|0.0.0.0|::|"[::]"|127.*|localhost) ;; *) VAULT_PUB=$va:10022;; esac
fi
VAULT_ADDR=
if [ -n "$VAULT_PUB" ]; then
  case "$VAULT_PUB" in *:[0-9]*) ;; *) echo "install: MAILHUB_VAULT_PUBLISH: ADDRESS:PORT" >&2; exit 1;; esac
  va=${VAULT_PUB%:*}; va=${va#[}; va=${va%]}
  case "$va" in ""|0.0.0.0|::) va=${FQDN:-$HOSTNAME_};; esac
  VAULT_ADDR=${MAILHUB_VAULT_ADDRESS:-$va}:${VAULT_PUB##*:}
fi
SHARE=${XDG_DATA_HOME:-$HOME/.local/share}/pod-mail/$N
rm -rf "${SHARE%/*}/help"     # (where the documents were before each hub had its own)
DESKTOP=${MAILHUB_DESKTOP_PUBLISH-127.0.0.1:2222}
Q=${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd
die() { echo "install: $*" >&2; exit 1; }

# --- preflight: a rootless Podman with Quadlet, and a real login session
ME=$(id -un)
[ "$(id -u)" != 0 ] || die "run this as the user the hub belongs to, not root"
command -v podman >/dev/null || die "podman is not installed (Debian: sudo apt install podman)"
pv=$(podman version --format '{{.Client.Version}}' 2>/dev/null || echo 0)
[ "$(printf '%s\n4.4\n' "${pv%%-*}" | sort -V | head -1)" = 4.4 ] || die "podman $pv is too old; Quadlet needs 4.4 or later"
grep -q "^$ME:" /etc/subuid && grep -q "^$ME:" /etc/subgid \
  || die "$ME has no subordinate uids for rootless Podman: sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 $ME"
systemctl --user show-environment >/dev/null 2>&1 \
  || die "no systemd user session for $ME: log in as $ME directly (ssh $ME@host or machinectl shell $ME@), not with su or sudo"
[ -z "$ADMIN_NAME" ] || echo "$ADMIN_NAME" | grep -Eq '^[a-z0-9][a-z0-9._-]{0,63}$' \
  || die "--admin: user names are lower-case letters, digits, . _ - (up to 64)"
if [ "$(loginctl show-user "$ME" -p Linger --value 2>/dev/null)" != yes ]; then
  loginctl enable-linger "$ME" 2>/dev/null && echo "== enabled linger: the services keep running after you log out" \
    || echo "install: WARNING: the services stop when $ME logs out; to keep them: sudo loginctl enable-linger $ME" >&2
fi

[ -f "$SITE/users" ] || touch "$SITE/users"
mkdir -p "$SITE/accounts.d"
mkdir -p -m 700 "$SITE/setup"; rm -f "$SITE/.setup-token"   # (older installs kept the key there)
mkdir -p "$SITE/relay"; chmod 755 "$SITE/relay"   # the Thunderbird relay settings (admin UI)
mkdir -p "$SITE/rules"; chmod 755 "$SITE/rules"   # the users' Thunderbird filters (admin UI: Rules)
[ -f "$SITE/admin.toml" ] || cat > "$SITE/admin.toml" <<'EOF'
# Mail users who may sign in to the admin web interface, with their mail
# password. The first one is set up in the browser, with the link
# deploy/install.sh prints.
admins = []
EOF
# Dovecot's auth process, the sidecar (uid 5000) and the fetcher (uid 5001)
# read the site files
chmod 755 "$SITE" "$SITE/accounts.d"; chmod 644 "$SITE/users" "$SITE/admin.toml"
for f in peers.toml fetch.toml; do [ -f "$SITE/$f" ] && chmod 644 "$SITE/$f"; done

echo "== build $IMG $FIMG"
podman build -q -t $IMG "$HERE/store" >/dev/null
podman build -q -t $FIMG "$HERE/fetcher" >/dev/null
podman build -q -t $BIMG "$HERE/backup" >/dev/null

# the documents: manual pages, and HTML for the admin interface's Help
# (made in the store image, which has Python; the host needs none)
mkdir -p "$SHARE/help.new" "$SHARE/man.new"
podman run --rm --entrypoint sh -v "$HERE:/src:ro,z" -v "$SHARE:/out:z" $IMG -c \
  'python3 /src/deploy/mdlite.py html /out/help.new /src/README.md /src/docs/*.md &&
   python3 /src/deploy/mdlite.py man /out/man.new /src/README.md /src/docs/*.md' \
  || die "the documents did not convert (deploy/mdlite.py)"
rm -rf "$SHARE/help"; mv "$SHARE/help.new" "$SHARE/help"
MANDIR=${XDG_DATA_HOME:-$HOME/.local/share}/man
for d in "$SHARE/man.new"/man*; do
  mkdir -p "$MANDIR/${d##*/}"; rm -f "$MANDIR/${d##*/}"/pod-mail*; cp "$d"/* "$MANDIR/${d##*/}/"
done
rm -rf "$SHARE/man.new"
echo "== manual pages: man pod-mail ($MANDIR)"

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
for v in mail secrets fetch-state spool ${VAULT_PUB:+vault}; do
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
Volume=$N-spool.volume:/var/spool/mailhub
${IMAP:+PublishPort=$IMAP:143}
${IMAPS:+PublishPort=$IMAPS:993}
${TLS_SAN:+Environment=MAILHUB_TLS_SAN=$TLS_SAN}
# for the requests for approval by email
Environment=MAILHUB_HOST=$HOSTNAME_
${ADMIN_URL:+Environment=MAILHUB_ADMIN_URL=$ADMIN_URL}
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
NetworkAlias=admin
Volume=$SITE:/etc/mailhub:z
Volume=$N-secrets.volume:/var/lib/mailhub/secrets
Volume=$N-spool.volume:/var/spool/mailhub
${DESKTOP:+Volume=$N-desktop-home.volume:/var/lib/mailhub/desktop-home:ro}
Volume=$SHARE/help:/usr/share/doc/pod-mail/help:ro,z
Volume=$SHARE/ctl:/var/lib/mailhub/ctl:z
Environment=MAILHUB_BACKUP_TIME=$BACKUP_TIME
Environment=MAILHUB_BACKUP_DIRS=$BACKUP_DIRS
Environment=MAILHUB_VAULT=$VAULT_ADDR
PublishPort=$ADMIN:8080
Environment=MAILHUB_DESKTOP=$DESKTOP
# for the Mail setup page
Environment=MAILHUB_IMAP=$IMAP
Environment=MAILHUB_IMAPS=$IMAPS
Environment=MAILHUB_HOST=$HOSTNAME_
Environment=MAILHUB_FQDN=$FQDN
# (the image's /srv/mail volume: the admin has no mail, so none)
PodmanArgs=--image-volume=ignore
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

if [ -n "$DESKTOP" ]; then
  case "${MAILHUB_LOCAL_KEYS-}" in
    none) sh "$HERE/deploy/desktop-keys.sh" "$SITE/desktop-keys" /dev/null;;
    "")   sh "$HERE/deploy/desktop-keys.sh" "$SITE/desktop-keys";;
    *)    sh "$HERE/deploy/desktop-keys.sh" "$SITE/desktop-keys" $MAILHUB_LOCAL_KEYS;;
  esac
  grep -q '^[a-z]' "$SITE/desktop-keys/authorized_keys" \
    || echo "install: no desktop keys yet: add one under Desktop keys in the admin UI" >&2
  echo "== build $DIMG (Thunderbird, TightVNC + Xpra; the first build takes a while)"
  podman build -q -t $DIMG "$HERE/desktop" >/dev/null
  for v in desktop-home desktop-hostkeys; do
    cat > "$Q/$N-$v.volume" <<EOF
# pod-mail volume (written by deploy/install.sh)
[Volume]
VolumeName=$N-$v
EOF
  done
  # Link expansion in a browser of the owner's (MAILHUB_EXPAND_BROWSER): a
  # user service relays a socket in SITE/cdp to its DevTools port on this
  # machine's loopback; the desktop relays its own loopback port to the socket.
  SD=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
  if [ -n "${MAILHUB_EXPAND_BROWSER-}" ]; then
    case "$MAILHUB_EXPAND_BROWSER" in
      none) rm -f "$SITE/expand-browser";;
      *[!0-9]*|"") die "MAILHUB_EXPAND_BROWSER: a port number, or none";;
      *) echo "$MAILHUB_EXPAND_BROWSER" > "$SITE/expand-browser";;
    esac
  fi
  XB=$(cat "$SITE/expand-browser" 2>/dev/null || true)
  if [ -n "$XB" ]; then
    command -v socat >/dev/null || die "MAILHUB_EXPAND_BROWSER needs socat (Debian: sudo apt install socat)"
    mkdir -p -m 700 "$SITE/cdp" "$SD"
    cat > "$SD/$N-cdp.service" <<EOF
# pod-mail: the desktop's way to the DevTools port 127.0.0.1:$XB of the owner's browser (written by deploy/install.sh)
[Unit]
Description=pod-mail link expansion browser relay ($N)

[Service]
ExecStart=$(command -v socat) UNIX-LISTEN:$SITE/cdp/browser.sock,fork,unlink-early,mode=600 TCP:127.0.0.1:$XB
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload; systemctl --user enable -q $N-cdp.service
    echo "== link expansion uses the browser on 127.0.0.1:$XB"
  else
    [ -f "$SD/$N-cdp.service" ] && { systemctl --user disable -q --now $N-cdp.service 2>/dev/null || true; rm -f "$SD/$N-cdp.service"; }
  fi
  # The key directory is mounted (not the file), so the admin UI's
  # replace-by-rename is seen at the next sign-in.
  cat > "$Q/$N-desktop.container" <<EOF
# pod-mail desktop: Thunderbird in TightVNC or Xpra, over ssh with the keys in $SITE/desktop-keys (written by deploy/install.sh)
[Unit]
Description=pod-mail Thunderbird desktop ($N)
Requires=$N-store.service
After=$N-store.service

[Container]
Image=$DIMG
ContainerName=$N-desktop
Network=$N.network
# the admin service knows the desktop by this name (trust_desktop)
NetworkAlias=desktop
Volume=$SITE/desktop-keys:/etc/mailhub-ssh:ro,z
Volume=$SITE/setup:/etc/mailhub-setup:ro,z
Volume=$SITE/relay:/etc/mailhub-relay:ro,z
Volume=$N-desktop-home.volume:/home/tb
Volume=$N-desktop-hostkeys.volume:/etc/ssh/keys
Volume=$N-spool.volume:/var/spool/mailhub
${XB:+Volume=$SITE/cdp:/run/mailhub-cdp:z}
PublishPort=$DESKTOP:22
# for the welcome message in Thunderbird (mailhub-tbfilters)
Environment=MAILHUB_HELP_NAME=$N
Environment=MAILHUB_HELP_HOST=$(hostname)
Environment=MAILHUB_HELP_USER=$ME
Environment=MAILHUB_HELP_ADMIN=$ADMIN
Environment=MAILHUB_HELP_IMAP=$IMAP
Environment=MAILHUB_HELP_DESKTOP=$DESKTOP
${MAILHUB_DESKTOP_SERVER:+Environment=MAILHUB_DESKTOP_SERVER=$MAILHUB_DESKTOP_SERVER}
${MAILHUB_VNC_GEOMETRY:+Environment=MAILHUB_VNC_GEOMETRY=$MAILHUB_VNC_GEOMETRY}

[Service]
Restart=always
# not while the hub is on hold (restored, or a standby): its Thunderbird
# and agent would fetch and send as the other hub does
ExecCondition=/bin/sh -c 'test ! -e "$SITE/hold"'

[Install]
WantedBy=default.target
EOF
  units="$units ${XB:+$N-cdp }$N-desktop"
  # find-xpra (xpra-tools) reads host files from hosts.d at startup: list
  # this desktop there, for the installing user and any MAILHUB_XPRA_HOSTS
  # directories (say, a Windows user's, whose ssh= line is needed there).
  dhost=${DESKTOP%:*}; [ "$dhost" = 0.0.0.0 ] && dhost=127.0.0.1
  for d in "${XDG_CONFIG_HOME:-$HOME/.config}/find-xpra/hosts.d" ${MAILHUB_XPRA_HOSTS-}; do
    mkdir -p "$d" 2>/dev/null && { printf '%s\n' "# pod-mail desktop $N (written by deploy/install.sh)" \
      mode=ssh "host=$dhost" "ssh-port=${DESKTOP##*:}" username=tb port=100 > "$d/$N.xpra"; } 2>/dev/null \
      && echo "== find-xpra host: $d/$N.xpra" || echo "install: cannot write $d/$N.xpra" >&2
  done
else
  rm -f "$Q/$N-desktop.container"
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

# --- the vault: other hubs' backups (sftp, keys only; pairing codes from the
# admin pages). Not one of the units a restore stops.
mkdir -p -m 700 "$SHARE/ctl/vault"
if [ -n "$VAULT_PUB" ]; then
  cat > "$Q/$N-vault.container" <<EOF
# pod-mail vault: other hubs' backups (written by deploy/install.sh)
[Unit]
Description=pod-mail vault ($N)

[Container]
Image=$BIMG
ContainerName=$N-vault
Volume=$N-vault.volume:/vault
Volume=$SHARE/ctl/vault:/ctl:z
PublishPort=$VAULT_PUB:2222
Entrypoint=/usr/local/bin/mailhub-vault
Exec=serve

[Service]
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF
else
  rm -f "$Q/$N-vault.container" "$Q/$N-vault.volume"
fi

# --- backups: the host's side (deploy/hubctl.sh), a nightly timer, and a path
# unit for what the admin service asks for (files in SHARE/ctl/requests)
echo "$BACKUP_TIME" | grep -Eq '^[0-2][0-9]:[0-5][0-9]$' || die "MAILHUB_BACKUP_TIME: HH:MM"
IFS=: read -r -a bdirs <<< "$BACKUP_DIRS"
for d in "${bdirs[@]}"; do
  case "$d" in /*) [ -d "$d" ] && [ -w "$d" ] || die "MAILHUB_BACKUP_DIRS: $d is not a directory you can write";;
               "") ;; *) die "MAILHUB_BACKUP_DIRS: $d is not an absolute path";; esac
done
mkdir -p -m 700 "$SHARE/ctl/requests" "$SHARE/cache"
install -m 755 "$HERE/deploy/hubctl.sh" "$SHARE/hubctl.sh"
bvols="mail secrets fetch-state spool${DESKTOP:+ desktop-home desktop-hostkeys}"
{ printf 'N=%q\nSITE=%q\nSHARE=%q\nBIMG=%q\nBACKUP_DIRS=%q\n' "$N" "$SITE" "$SHARE" "$BIMG" "$BACKUP_DIRS"
  printf 'VOLS=%q\nUNITS=%q\nVAULT=%q\n' "$bvols" "$units" "${VAULT_PUB:+1}"; } > "$SHARE/hubctl.env"
# what was installed, kept with each backup: to rebuild a hub as it was
jstr() { printf '"%s"' "$(printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g')"; }
commit=$(git -C "$HERE" rev-parse HEAD 2>/dev/null || echo unknown)
[ -n "$(git -C "$HERE" status --porcelain 2>/dev/null)" ] && commit="$commit-dirty"
{ echo "{"
  echo " \"pod_mail_commit\": $(jstr "$commit"),"
  echo " \"tightvnc_ref\": $(jstr "$(sed -n 's/^ARG TIGHTVNC_REF=//p' "$HERE/desktop/Containerfile")"),"
  echo " \"hub\": $(jstr "$N"), \"host\": $(jstr "$HOSTNAME_"), \"installed\": $(jstr "$(date -u +%Y-%m-%dT%H:%M:%SZ)"),"
  echo " \"settings\": {\"MAILHUB_IMAP_PUBLISH\": $(jstr "$IMAP"), \"MAILHUB_IMAPS_PUBLISH\": $(jstr "$IMAPS"),"
  echo "  \"MAILHUB_ADMIN_URL\": $(jstr "${MAILHUB_ADMIN_URL:-}"),"
  echo "  \"MAILHUB_ADMIN_PUBLISH\": $(jstr "$ADMIN"), \"MAILHUB_DESKTOP_PUBLISH\": $(jstr "$DESKTOP"),"
  echo "  \"MAILHUB_BACKUP_TIME\": $(jstr "$BACKUP_TIME"), \"MAILHUB_BACKUP_DIRS\": $(jstr "$BACKUP_DIRS"),"
  echo "  \"MAILHUB_VAULT_PUBLISH\": $(jstr "$VAULT_PUB")}"
  echo "}"; } > "$SHARE/manifest.json"
SD=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
mkdir -p "$SD"
cat > "$SD/$N-backup.service" <<EOF
# pod-mail nightly backup (written by deploy/install.sh)
[Unit]
Description=pod-mail backup ($N)
After=$N-store.service

[Service]
Type=oneshot
ExecStart=$SHARE/hubctl.sh backup
EOF
cat > "$SD/$N-backup.timer" <<EOF
# pod-mail nightly backup (written by deploy/install.sh)
[Unit]
Description=pod-mail nightly backup ($N)

[Timer]
OnCalendar=*-*-* $BACKUP_TIME:00
RandomizedDelaySec=15m
Persistent=true

[Install]
WantedBy=timers.target
EOF
cat > "$SD/$N-drill.service" <<EOF
# pod-mail restore drill (written by deploy/install.sh)
[Unit]
Description=pod-mail restore drill ($N)
After=$N-store.service

[Service]
Type=oneshot
ExecStart=$SHARE/hubctl.sh drill
EOF
cat > "$SD/$N-drill.timer" <<EOF
# pod-mail monthly restore drill (written by deploy/install.sh)
[Unit]
Description=pod-mail monthly restore drill ($N)

[Timer]
OnCalendar=*-*-01 $BACKUP_TIME:00
RandomizedDelaySec=2h
Persistent=true

[Install]
WantedBy=timers.target
EOF
cat > "$SD/$N-ctl.service" <<EOF
# pod-mail: what the admin service asks of the host (written by deploy/install.sh)
[Unit]
Description=pod-mail host requests ($N)

[Service]
Type=oneshot
ExecStart=$SHARE/hubctl.sh requests
EOF
cat > "$SD/$N-ctl.path" <<EOF
# pod-mail: what the admin service asks of the host (written by deploy/install.sh)
[Unit]
Description=pod-mail host requests ($N)

[Path]
PathExistsGlob=$SHARE/ctl/requests/*.json
Unit=$N-ctl.service

[Install]
WantedBy=default.target
EOF

if [ -n "$VAULT_PUB" ]; then
  cat > "$SD/$N-standby.service" <<EOF
# pod-mail: a standby restores its mirror's newest snapshot (written by deploy/install.sh)
[Unit]
Description=pod-mail standby ($N)

[Service]
Type=oneshot
ExecStart=$SHARE/hubctl.sh standby
EOF
  cat > "$SD/$N-standby.timer" <<EOF
# pod-mail: a standby restores its mirror's newest snapshot (written by deploy/install.sh)
[Unit]
Description=pod-mail standby check ($N)

[Timer]
OnCalendar=*:0/15
Persistent=false

[Install]
WantedBy=timers.target
EOF
else
  systemctl --user disable -q --now $N-standby.timer 2>/dev/null || true
  rm -f "$SD/$N-standby.service" "$SD/$N-standby.timer"
fi

systemctl --user daemon-reload
systemctl --user enable -q --now $N-backup.timer $N-drill.timer $N-ctl.path ${VAULT_PUB:+$N-standby.timer}
echo "== units: $units (in $Q)"
if [ "$START" = --start ]; then
  # systemd remembers a network/volume unit as done even if the network or
  # volume was removed since: make it create them again
  podman network exists $N || systemctl --user restart $N-network.service
  for v in mail secrets fetch-state spool ${DESKTOP:+desktop-home desktop-hostkeys}; do
    podman volume exists $N-$v || systemctl --user restart $N-$v-volume.service
  done
  [ -n "$VAULT_PUB" ] && { podman volume exists $N-vault || systemctl --user restart $N-vault-volume.service; }
  systemctl --user restart $units ${VAULT_PUB:+$N-vault} || die "a service did not start; see: journalctl --user -u $N-store -n 30"
  sleep 3
  systemctl --user --no-pager --lines=0 status $units | grep -E '^\S|Active:'
else
  echo "start with: systemctl --user restart $units"
fi

if [ -n "$ADMIN_NAME" ]; then
  [ -n "$ADMIN" ] || die "--admin needs the admin UI (MAILHUB_ADMIN_PUBLISH is empty)"
  # admin.toml: one-line admins = [...] list
  if ! grep -Eq "^admins = \[.*\"$ADMIN_NAME\"" "$SITE/admin.toml"; then
    if grep -Eq '^admins = \[ *\]' "$SITE/admin.toml"; then
      sed -i -E "s/^admins = \[ *\]/admins = [\"$ADMIN_NAME\"]/" "$SITE/admin.toml"
    elif grep -Eq '^admins = \[.*\]' "$SITE/admin.toml"; then
      sed -i -E "s/^admins = \[/admins = [\"$ADMIN_NAME\", /" "$SITE/admin.toml"
    else
      die "cannot find a one-line 'admins = [...]' in $SITE/admin.toml; add $ADMIN_NAME by hand"
    fi
    echo "== $ADMIN_NAME is an admin ($SITE/admin.toml)"
  fi
  for i in $(seq 30); do
    [ "$(podman inspect -f '{{.State.Running}}' $N-admin 2>/dev/null)" = true ] && break; sleep 1
  done
  if grep -q "^$ADMIN_NAME:" "$SITE/users" && [ -t 0 ]; then
    read -r -p "$ADMIN_NAME already has a mail password; set a new one? [y/N] " a
    case "$a" in y*|Y*) ;; *) ADMIN_NAME=;; esac
  fi
  if [ -n "$ADMIN_NAME" ]; then
    if [ -t 0 ]; then
      podman exec -it $N-admin mailhub-admin passwd "$ADMIN_NAME" || die "password not set; retry: podman exec -it $N-admin mailhub-admin passwd $ADMIN_NAME"
    else  # password on stdin, one line
      podman exec -i $N-admin mailhub-admin passwd "$ADMIN_NAME" --stdin || die "password not set"
    fi
  fi
fi
if [ -n "$ADMIN" ]; then
  echo "== admin UI: http://$ADMIN/  (from another machine: ssh -L ${ADMIN##*:}:$ADMIN $ME@$(hostname))"
  if [ "$START" = --start ]; then
    # while no admin can sign in, the admin service keeps a one-time key
    for i in $(seq 15); do
      [ "$(podman inspect -f '{{.State.Running}}' $N-admin 2>/dev/null)" = true ] && break; sleep 1
    done
    sleep 2
    if [ -e "$SITE/setup/default-admin" ]; then
      echo "== new hub: sign in as admin, password admin (you must change it before mail accounts fetch)"
    elif [ -s "$SITE/setup/token" ]; then
      echo "== no admin yet: set one up in the browser (the link works once):"
      echo "   http://$ADMIN/setup?token=$(cat "$SITE/setup/token")"
      [ -n "$DESKTOP" ] && echo "   (or attach to the desktop: Firefox opens it there)"
    fi
  fi
fi
if [ -n "$DESKTOP" ]; then
  echo "== Thunderbird: xpra attach ssh://tb@${DESKTOP%:*}:${DESKTOP##*:}/   (keys: Desktop keys in the admin UI)"
  echo "   from another machine: xpra attach ssh://tb@${DESKTOP%:*}:${DESKTOP##*:}/ --ssh=\"ssh -J $ME@$(hostname)\""
  echo "   in Thunderbird the hub is IMAP server 'store', port 143, no encryption, your mail login"
  echo "   or a VNC viewer (the TightVNC session): ssh -p ${DESKTOP##*:} -N -L 5900:127.0.0.1:5900 tb@${DESKTOP%:*}, then localhost:5900"
fi
[ -n "$VAULT_PUB" ] && echo "== vault for other hubs' backups: $VAULT_ADDR (published on $VAULT_PUB); pairing codes: Backup in the admin UI"
if [ -n "$IMAPS" ]; then
  echo "== IMAP over TLS for other machines: $HOSTNAME_ port ${IMAPS##*:} (${IMAPS%:*}); settings: Users -> Mail setup"
fi
exit 0
