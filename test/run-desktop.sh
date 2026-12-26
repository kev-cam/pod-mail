#!/bin/bash
# Desktop test: Thunderbird in the session (our TightVNC's Xtightvnc -xpra, or
# with MAILHUB_TEST_DESKTOP_SERVER=xpra a stock Xpra server), reached over ssh with the keys in a
# mounted desktop-keys directory (filled by deploy/desktop-keys.sh). A store, the desktop, and an Xpra client in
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
  podman rm -f -v -t 2 $P-client $P-desktop $P-store >/dev/null 2>&1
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
for k in key other opt; do ssh-keygen -q -t ed25519 -N '' -C "test-$k" -f "$T/$k"; done
# a host user's own authorized_keys: 0600, a comment, and a key with options
{ echo "# host keys"; printf 'from="10.9.9.9" '; cat "$T/opt.pub"; } > "$T/host_ak"; chmod 600 "$T/host_ak"
KD=$T/keys
sh "$HERE/deploy/desktop-keys.sh" "$KD" "$T/key.pub" "$T/host_ak" "$T/missing.pub" > "$T/dk.out"
sh "$HERE/deploy/desktop-keys.sh" "$KD" "$T/key.pub" "$T/host_ak" > "$T/dk2.out"
[ "$(grep -c '^ssh-' "$KD/authorized_keys")" = 1 ] && grep -q test-key "$KD/authorized_keys" && [ ! -s "$T/dk2.out" ] \
  && ok "desktop-keys.sh copies a local key once, skips a key with options" || bad "desktop-keys.sh: $(cat "$T/dk.out" "$KD/authorized_keys")"
awk '{print $2}' "$T/other.pub" > "$KD/removed"
sh "$HERE/deploy/desktop-keys.sh" "$KD" "$T/other.pub" >/dev/null
grep -q test-other "$KD/authorized_keys" && bad "a removed key was copied in again" || ok "a key removed in the UI is not copied in again"
: > "$KD/removed"

echo "== start"
podman network create $NET >/dev/null
podman run -d --name $P-store --network $NET --network-alias store -v "$T/hub:/etc/mailhub:z" localhost/mailhub-store:dev >/dev/null
mkdir -p -m 700 "$T/setup"; echo testkey123 > "$T/setup/token"; chmod 600 "$T/setup/token"
mkdir -p -m 755 "$T/relay"
podman run -d --name $P-desktop --network $NET -v "$KD:/etc/mailhub-ssh:ro,z" -v "$T/setup:/etc/mailhub-setup:ro,z" \
  -v "$T/relay:/etc/mailhub-relay:ro,z" \
  -v $P-home:/home/tb -v $P-hostkeys:/etc/ssh/keys -p 127.0.0.1:12222:22 \
  ${MAILHUB_TEST_DESKTOP_SERVER:+-e MAILHUB_DESKTOP_SERVER=$MAILHUB_TEST_DESKTOP_SERVER} localhost/mailhub-desktop:dev >/dev/null
WANT=${MAILHUB_TEST_DESKTOP_SERVER:-tightvnc}

SSHO=(-p 12222 -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=10)
as() { local key=$1 user=$2; shift 2; ssh -i "$T/$key" -o IdentitiesOnly=yes "${SSHO[@]}" "$user@127.0.0.1" "$@"; }
wait_for() { # timeout cmd...
  local end=$(( $(date +%s) + $1 )); shift
  while [ "$(date +%s)" -le $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 1; done; return 1
}
tb_running() { as key tb 'pgrep -x thunderbird || pgrep -f /usr/lib/thunderbird/thunderbird'; }

wait_for 40 tb_running && ok "ssh with the mounted key; Thunderbird running in the session" || bad "key login / Thunderbird"
wait_for 30 as key tb 'pgrep -f "setup[?]token=testkey123"' \
  && ok "a waiting setup link opens in Firefox in the session" || bad "setup link not opened: $(as key tb 'ls -l /run/user/1000; pgrep -af firefox')"
[ "$(as key tb 'cat /run/user/1000/mailhub-setup-token')" = testkey123 ] && ok "the setup key is copied where tb can read it" || bad "setup key copy"
as key tb 'grep -q "^Exec=mailhub-admin-ui" /usr/share/applications/mailhub-admin.desktop && command -v mailhub-admin-ui' >/dev/null \
  && ok "the Mail hub admin launcher is in the menu" || bad "launcher missing"
as key tb 'pkill -f firefox-esr' || true
rm -f "$T/setup/token"
wait_for 10 as key tb '! test -e /run/user/1000/mailhub-setup-token' && ok "a used setup key is dropped from the session" || bad "stale setup key kept"
[ "$(as key tb cat /run/mailhub-desktop-server 2>/dev/null)" = "$WANT" ] && ok "the session is $WANT's" \
  || bad "session server: $(as key tb cat /run/mailhub-desktop-server 2>&1) (wanted $WANT)"
as key tb 'xpra list' 2>/dev/null | grep -q 'LIVE session at :100' && ok "Xpra session :100 is live" || bad "xpra list: $(as key tb 'xpra list' 2>&1 | tail -3)"
as key tb 'xdg-mime query default x-scheme-handler/https' 2>/dev/null | grep -q '^firefox-esr.desktop$' \
  && ok "web links go to Firefox ESR" || bad "default browser: $(as key tb 'xdg-mime query default x-scheme-handler/https' 2>&1)"
as key tb 'DISPLAY=:100 xdg-open https://accounts.google.com/ >/dev/null 2>&1 &' 2>/dev/null
ff_running() { as key tb 'pgrep -f firefox-esr' >/dev/null 2>&1; }
wait_for 30 ff_running && ok "a link opens Firefox in the session" || bad "xdg-open did not start Firefox"
as key tb 'pkill -f firefox-esr' >/dev/null 2>&1

as other tb true 2>/dev/null && bad "a key not in authorized_keys got in" || ok "a key not in authorized_keys is refused"
as key root true 2>/dev/null && bad "root login" || ok "root cannot sign in, even with the key"
ssh "${SSHO[@]}" -o PubkeyAuthentication=no -o PreferredAuthentications=password,keyboard-interactive \
  tb@127.0.0.1 true 2>/dev/null && bad "password login" || ok "no password or keyboard-interactive login"

{ cat "$KD/authorized_keys" "$T/other.pub"; } > "$KD/ak.new"; mv "$KD/ak.new" "$KD/authorized_keys"   # as the admin UI does: rename
as other tb true 2>/dev/null && ok "a key added (file replaced) works at once" || bad "added key"
grep -v test-other "$KD/authorized_keys" > "$KD/ak.new"; mv "$KD/ak.new" "$KD/authorized_keys"
as other tb true 2>/dev/null && bad "removed key still works" || ok "a key removed is refused at once"
as opt tb true 2>/dev/null && bad "the key with options got in" || ok "a host key with options was not carried over"

as key tb -W $P-store:143 </dev/null 2>/dev/null | head -c 4 | grep -q . && bad "port forwarding allowed" \
  || ok "ssh forwarding is refused"
if [ "$WANT" = tightvnc ]; then
  # a VNC viewer's way in: a tunnel to the session's VNC port, the one place tb may forward to
  rfb=$( (sleep 3) | as key tb -W 127.0.0.1:5900 2>/dev/null | head -c 12)
  case "$rfb" in RFB\ 003.*) ok "a VNC viewer reaches the desktop through ssh ($rfb)";;
                 *) bad "VNC through ssh: '$rfb'";; esac
fi
as key tb "timeout 3 bash -c 'echo > /dev/tcp/$P-store/143'" 2>"$T/imap.err" && ok "the store's IMAP is reachable from the desktop" \
  || bad "store IMAP from the desktop: $(cat "$T/imap.err")"

# A real client: Xpra attaches over ssh (as a user's client would), from another container
podman run -d --name $P-client --network $NET -v "$T/key:/k:ro" localhost/mailhub-xpraclient:dev sh -c \
  "xvfb-run -n 99 -s '-screen 0 1920x1200x24' xpra attach ssh://tb@$P-desktop:22/ --ssh='ssh -i /k -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null' \
     --speaker=off --microphone=off --webcam=no --notifications=no --tray=no" >/dev/null
attached() { podman logs $P-client 2>&1 | grep -qi 'attached to'; }
if wait_for 60 attached; then ok "Xpra client attached over ssh"; else bad "xpra attach: $(podman logs $P-client 2>&1 | tail -5)"; fi
# with a client attached, Thunderbird's window is one of the client's own windows
# (xvfb-run gives its display a cookie, in its own temporary directory)
cwins() { podman exec $P-client sh -c 'DISPLAY=:99 XAUTHORITY=$(ls /tmp/xvfb-run.*/Xauthority | head -1) xwininfo -root -tree'; }
shown() { cwins 2>/dev/null | grep -i -q 'thunderbird'; }
wait_for 60 shown && ok "the client is shown Thunderbird's window" \
  || bad "no Thunderbird window at the client: $(cwins 2>&1 | grep '"' | head -8)"
podman rm -f -v -t 2 $P-client >/dev/null 2>&1

as key tb 'pkill -x thunderbird || pkill -f /usr/lib/thunderbird/thunderbird' >/dev/null 2>&1
sleep 3
wait_for 30 tb_running && ok "Thunderbird starts again after it is closed" || bad "Thunderbird restart"

# The Thunderbird relay: relay.toml (from the admin UI) is applied to the profile, Thunderbird restarted,
# and the messages Thunderbird stores for the account are delivered to the store
as key tb 'mkdir -p ~/.thunderbird/relaytest.default/ImapMail/imap.gmail.com && cat > ~/.thunderbird/relaytest.default/prefs.js' <<'PREFS' 2>/dev/null
user_pref("mail.accountmanager.accounts", "account1");
user_pref("mail.account.account1.server", "server1");
user_pref("mail.server.server1.type", "imap");
user_pref("mail.server.server1.hostname", "imap.gmail.com");
user_pref("mail.server.server1.userName", "me@gmail.com");
user_pref("mail.server.server1.directory-rel", "[ProfD]ImapMail/imap.gmail.com");
PREFS
printf '[[relay]]\nprofile = "relaytest.default"\nserver = "server1"\nlabel = "me"\ndeliver = "simguru"\n' > "$T/relay/relay.toml"
want=$(sha256sum < "$T/relay/relay.toml" | cut -c1-16)
applied() { as key tb "grep -qx 'applied=$want' ~/.mailhub-relay-status"; }
wait_for 60 applied && ok "relay.toml is applied in the desktop" || bad "relay not applied: $(as key tb 'cat ~/.mailhub-relay-status' 2>&1)"
as key tb 'grep -qx ok=1 ~/.mailhub-relay-status && grep -q "maildirstore" ~/.thunderbird/relaytest.default/prefs.js && grep -q relaytest.default/ImapMail/imap.gmail.com ~/.mailhub-watch.json' 2>/dev/null \
  && ok "the account keeps one file per message and is watched" || bad "relay result: $(as key tb 'cat ~/.mailhub-relay-status ~/.mailhub-watch.json' 2>&1)"
# store messages as Thunderbird does (tmp/, then renamed into cur/), with the preload library
as key tb 'LD_PRELOAD=/usr/local/lib/mailhub/libmailhub-tbwatch.so MAILHUB_TBWATCH_LOG=$HOME/.mailhub-tbwatch.log python3 -' <<'PY' 2>/dev/null
import os
d = os.path.expanduser("~/.thunderbird/relaytest.default/ImapMail/imap.gmail.com")
for i, folder in enumerate(("INBOX", "My Label", "Work.sbd/Projects", "[Gmail].sbd/All Mail")):
    for s in ("tmp", "cur"):
        os.makedirs(os.path.join(d, folder, s), exist_ok=True)
    t = os.path.join(d, folder, "tmp", str(i))
    open(t, "w").write(f"Message-ID: <tbw{i}@test>\nFrom: a@example.com\nSubject: tbwatch {i}\n\nhello\n")
    os.rename(t, os.path.join(d, folder, "cur", str(i)))
PY
found() { [ "$(podman exec $P-store doveadm search -u simguru mailbox "$1" header Subject "$2" 2>/dev/null | wc -l)" = 1 ]; }
delivered() { found INBOX "tbwatch 0" && found "My Label" "tbwatch 1" && found Work/Projects "tbwatch 2"; }
wait_for 30 delivered && ok "stored messages are delivered, into INBOX and the labels' folders" \
  || bad "tbwatch delivery: $(podman exec $P-store doveadm mailbox list -u simguru 2>&1 | tr '\n' ' ') $(podman logs $P-desktop 2>&1 | grep tbwatch | tail -5)"
[ "$(podman exec $P-store doveadm search -u simguru all header Subject "tbwatch 3" 2>/dev/null | wc -l)" = 0 ] \
  && as key tb 'grep -qx delivered=3 ~/.mailhub-tbwatch-status' 2>/dev/null \
  && ok "All Mail is left out; the status counts 3" || bad "status: $(as key tb 'cat ~/.mailhub-tbwatch-status' 2>&1)"
wait_for 40 tb_running && as key tb '! test -e /run/user/1000/mailhub-tb-hold' 2>/dev/null \
  && ok "Thunderbird runs again afterwards" || bad "Thunderbird not back after the relay was applied"
as key tb 'rm -rf ~/.thunderbird/relaytest.default' 2>/dev/null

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
