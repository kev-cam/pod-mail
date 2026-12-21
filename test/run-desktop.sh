#!/bin/bash
# Desktop test: Thunderbird in Xpra, reached over ssh with keys from a
# mounted authorized_keys file. A store, the desktop, and an Xpra client in
# a third container on a private network. Everything is removed afterwards
# (KEEP=1 leaves it running).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-desktop
P=mhd
KEEP=${KEEP:-0}
fail=0
ok()  { echo "PASS  $*"; }
bad() { echo "FAIL  $*"; fail=1; }

cleanup() {
  podman rm -f -t 2 $P-client $P-desktop $P-store >/dev/null 2>&1
  podman volume rm -f $P-home $P-hostkeys >/dev/null 2>&1
  podman network rm -f $NET >/dev/null 2>&1
  [ -n "${T:-}" ] && rm -rf "$T"
}

echo "== build"
podman build -q -t localhost/mailhub-store:dev "$HERE/store" >/dev/null || exit 1
podman build -q -t localhost/mailhub-desktop:dev "$HERE/desktop" >/dev/null || exit 1
podman build -q -t localhost/mailhub-xpraclient:dev "$HERE/test/xpraclient" >/dev/null || exit 1
cleanup
T=$(mktemp -d); chmod 755 "$T"
[ "$KEEP" = 1 ] || trap cleanup EXIT

mkdir -p "$T/hub"
printf 'simguru:{PLAIN}%s:5000:5000::/srv/mail/simguru::\n' "$(head -c 12 /dev/urandom | base64)" > "$T/hub/users"
chmod 644 "$T/hub/users"
for k in key other; do ssh-keygen -q -t ed25519 -N '' -C "test-$k" -f "$T/$k"; done
# like a host user's own file: 0600, and a comment line
{ echo "# test authorized_keys"; cat "$T/key.pub"; } > "$T/authorized_keys"; chmod 600 "$T/authorized_keys"

echo "== start"
podman network create $NET >/dev/null
podman run -d --name $P-store --network $NET -v "$T/hub:/etc/mailhub:z" localhost/mailhub-store:dev >/dev/null
podman run -d --name $P-desktop --network $NET -v "$T/authorized_keys:/etc/mailhub-ssh/authorized_keys:ro" \
  -v $P-home:/home/tb -v $P-hostkeys:/etc/ssh/keys -p 127.0.0.1:12222:22 localhost/mailhub-desktop:dev >/dev/null

SSHO=(-p 12222 -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=10)
as() { local key=$1 user=$2; shift 2; ssh -i "$T/$key" -o IdentitiesOnly=yes "${SSHO[@]}" "$user@127.0.0.1" "$@"; }
wait_for() { # timeout cmd...
  local end=$(( $(date +%s) + $1 )); shift
  while [ "$(date +%s)" -le $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 1; done; return 1
}
tb_running() { as key tb 'pgrep -x thunderbird || pgrep -f /usr/lib/thunderbird/thunderbird'; }

wait_for 40 tb_running && ok "ssh with the mounted key; Thunderbird running in the session" || bad "key login / Thunderbird"
as key tb 'xpra list' 2>/dev/null | grep -q 'LIVE session at :100' && ok "Xpra session :100 is live" || bad "xpra list"

as other tb true 2>/dev/null && bad "a key not in authorized_keys got in" || ok "a key not in authorized_keys is refused"
as key root true 2>/dev/null && bad "root login" || ok "root cannot sign in, even with the key"
ssh "${SSHO[@]}" -o PubkeyAuthentication=no -o PreferredAuthentications=password,keyboard-interactive \
  tb@127.0.0.1 true 2>/dev/null && bad "password login" || ok "no password or keyboard-interactive login"

cat "$T/other.pub" >> "$T/authorized_keys"       # as ssh-copy-id does: in place
as other tb true 2>/dev/null && ok "a key appended on the host works at once" || bad "appended key"
grep -v test-other "$T/authorized_keys" > "$T/ak.new"; cat "$T/ak.new" > "$T/authorized_keys"
as other tb true 2>/dev/null && bad "removed key still works" || ok "a key removed on the host is refused at once"

as key tb -W $P-store:143 </dev/null 2>/dev/null | head -c 4 | grep -q . && bad "port forwarding allowed" \
  || ok "ssh forwarding is refused"
as key tb "timeout 3 bash -c 'echo > /dev/tcp/$P-store/143'" 2>/dev/null && ok "the store's IMAP is reachable from the desktop" \
  || bad "store IMAP from the desktop"

# A real client: Xpra attaches over ssh (as a user's client would), from another container
podman run -d --name $P-client --network $NET -v "$T/key:/k:ro" localhost/mailhub-xpraclient:dev sh -c \
  "xvfb-run -a xpra attach ssh://tb@$P-desktop:22/ --ssh='ssh -i /k -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null' \
     --speaker=off --microphone=off --webcam=no --notifications=no --tray=no" >/dev/null
attached() { podman logs $P-client 2>&1 | grep -qi 'attached to'; }
if wait_for 60 attached; then ok "Xpra client attached over ssh"; else bad "xpra attach: $(podman logs $P-client 2>&1 | tail -5)"; fi
# with a client attached the Thunderbird window is shown: grab it
shot() { as key tb 'rm -f /tmp/shot.png; xpra screenshot /tmp/shot.png :100 >/dev/null 2>&1; stat -c %s /tmp/shot.png' 2>/dev/null > "$T/shot.size"
         [ "$(cat "$T/shot.size")" -gt 1000 ] 2>/dev/null; }
wait_for 30 shot && ok "the client is shown Thunderbird's window (screenshot $(cat "$T/shot.size") bytes)" || bad "screenshot while attached"
podman rm -f -t 2 $P-client >/dev/null 2>&1

as key tb 'pkill -x thunderbird || pkill -f /usr/lib/thunderbird/thunderbird' >/dev/null 2>&1
sleep 3
wait_for 30 tb_running && ok "Thunderbird starts again after it is closed" || bad "Thunderbird restart"

fp() { ssh-keyscan -p 12222 -t ed25519 127.0.0.1 2>/dev/null | ssh-keygen -lf - | awk '{print $2}'; }
before=$(fp)
as key tb 'mkdir -p ~/.thunderbird/probe' 2>/dev/null
podman restart -t 5 $P-desktop >/dev/null
wait_for 30 as key tb true
after=$(fp)
[ -n "$before" ] && [ "$before" = "$after" ] && ok "host key kept across a restart" || bad "host key changed ($before / $after)"
as key tb 'test -d ~/.thunderbird/probe' 2>/dev/null && ok "Thunderbird profile kept across a restart" || bad "profile lost"

[ $fail = 0 ] && echo "ALL PASS" || { echo "SOME FAILED"; podman logs $P-desktop 2>&1 | tail -15; }
exit $fail
