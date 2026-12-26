#!/bin/bash
# Peer-sync test: two hubs (Dovecot 2.4, virtual users) each with a peersync
# sidecar, plus a stand-in for an existing Dovecot 2.3 server whose system
# user "kev" is the hubs' "kc". Runs on a private Podman network and is
# removed afterwards (KEEP=1 leaves it running). No real accounts are used.
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-peers
P=mhp
KEEP=${KEEP:-0}
fail=0
ok()   { echo "PASS  $*"; }
bad()  { echo "FAIL  $*"; fail=1; }

cleanup() {
  podman rm -f -v -t 1 $P-psA $P-psB $P-hubA $P-hubB $P-nas3 >/dev/null 2>&1
  podman volume rm -f $P-mailA $P-mailB >/dev/null 2>&1
  podman secret rm $P-doveadm $P-nas3pw >/dev/null 2>&1
  podman network rm -f $NET >/dev/null 2>&1
  [ -n "${T:-}" ] && rm -rf "$T"
}

echo "== build"
podman build -q -t localhost/mailhub-store:dev "$HERE/store" >/dev/null || exit 1
podman build -q -t localhost/mailhub-nas3sim:dev "$HERE/test/nas3sim" >/dev/null || exit 1

cleanup; T=$(mktemp -d)
[ "$KEEP" = 1 ] || trap cleanup EXIT

rnd() { head -c 18 /dev/urandom | base64 | tr -d '/+='; }
HUBPW=$(rnd); NASPW=$(rnd)
printf '%s' "$HUBPW" | podman secret create $P-doveadm - >/dev/null
printf '%s' "$NASPW" | podman secret create $P-nas3pw - >/dev/null
for h in A B; do
  mkdir -p "$T/$h"
  printf 'kc:{PLAIN}%s:5000:5000::/srv/mail/kc::\nsim:{PLAIN}%s:5000:5000::/srv/mail/sim::\n' "$(rnd)" "$(rnd)" > "$T/$h/users"
done
cat > "$T/A/peers.toml" <<EOF
watch_seconds = 1
interval_seconds = 5
[[peer]]
name = "hubB"
host = "$P-hubB"
password_file = "/run/secrets/$P-doveadm"
users = "same"
[[peer]]
name = "nas3"
host = "$P-nas3"
password_file = "/run/secrets/$P-nas3pw"
users = { kc = "kev" }
EOF
cat > "$T/B/peers.toml" <<EOF
watch_seconds = 1
interval_seconds = 5
[[peer]]
name = "hubA"
host = "$P-hubA"
password_file = "/run/secrets/$P-doveadm"
users = "same"
EOF

msg() { printf 'From: Outside <a@outside.test>\r\nTo: kc@example.test\r\nSubject: %s\r\nMessage-ID: <%s@outside.test>\r\nDate: %s\r\n\r\nbody of %s\r\n' "$1" "$1" "$(date -R)" "$1"; }
# list "mailbox|subject|seen" for a user, sorted
list() { # container user
  podman exec "$1" doveadm -f tab fetch -u "$2" 'mailbox hdr.subject flags' all 2>/dev/null | tail -n +2 \
    | awk -F'\t' '{print $1 "|" $2 "|" ($3 ~ /Seen/ ? "seen" : "new")}' | sort
}
hub_kc()  { list $P-hub$1 kc; }
nas_kev() { list $P-nas3 kev | sed 's/^\./ /'; }
# wait until a command's output contains a pattern (or, with -n, does not)
wait_for() { # timeout-seconds [-n] pattern cmd...
  local to=$1 neg=0; shift; [ "$1" = -n ] && { neg=1; shift; }; local pat=$1; shift
  local s=$(date +%s.%N) end=$(( $(date +%s) + to )) out
  while [ "$(date +%s)" -le $end ]; do   # by the clock: each check is a podman exec
    out=$("$@")
    if [ $neg = 0 ]; then echo "$out" | grep -q -- "$pat" && { echo "$(date +%s.%N) - $s" | bc; return 0; }
    else echo "$out" | grep -q -- "$pat" || { echo "$(date +%s.%N) - $s" | bc; return 0; }; fi
    sleep 0.2
  done
  return 1
}
lmtp() { # container user subject
  msg "$3" | podman exec -i "$1" python3 -c \
    "import smtplib,sys; s=smtplib.LMTP('127.0.0.1',24); s.sendmail('a@outside.test',['$2'],sys.stdin.buffer.read()); s.quit()"
}

echo "== start"
podman network create $NET >/dev/null
podman volume create $P-mailA >/dev/null; podman volume create $P-mailB >/dev/null
podman run -d --name $P-nas3 --network $NET -e DOVEADM_PW="$NASPW" localhost/mailhub-nas3sim:dev >/dev/null
for h in A B; do
  podman run -d --name $P-hub$h --network $NET -v "$T/$h:/etc/mailhub:Z" -v $P-mail$h:/srv/mail \
    --secret $P-doveadm,target=mailhub-doveadm,mode=0400 localhost/mailhub-store:dev >/dev/null
done
sleep 3

# mail that exists before any sync: hub A and nas3 have different INBOXes,
# nas3 also has a folder; hub B is empty
msg a-old | podman exec -i $P-hubA doveadm save -u kc
msg n-old | podman exec -i $P-nas3 doveadm save -u kev
podman exec $P-nas3 doveadm mailbox create -u kev Projects
msg n-proj | podman exec -i $P-nas3 doveadm save -u kev -m Projects

podman run --rm --network $NET --user 5000 -v "$T/A:/etc/mailhub:ro,Z" \
  --secret $P-doveadm,uid=5000,mode=0400 --secret $P-nas3pw,uid=5000,mode=0400 \
  localhost/mailhub-store:dev peersync --check | grep -q 'config ok' && ok "peers.toml validates" || bad "config check"

for h in A B; do
  podman run -d --name $P-ps$h --network $NET --user 5000 -v "$T/$h:/etc/mailhub:ro,Z" -v $P-mail$h:/srv/mail \
    --secret $P-doveadm,uid=5000,mode=0400 --secret $P-nas3pw,uid=5000,mode=0400 \
    localhost/mailhub-store:dev peersync >/dev/null
done

# 1: first (full) sync merges what already existed on each side
if t=$(wait_for 30 'n-proj' hub_kc B) && wait_for 10 'a-old' nas_kev >/dev/null \
   && [ "$(hub_kc A | wc -l)" = 3 ] && [ "$(hub_kc B | wc -l)" = 3 ] && [ "$(nas_kev | wc -l)" = 3 ]; then
  ok "first sync merged hub A + nas3 and filled hub B (${t}s)"
else bad "initial merge: A=[$(hub_kc A | tr '\n' ' ')] B=[$(hub_kc B | tr '\n' ' ')] nas3=[$(nas_kev | tr '\n' ' ')]"; fi

# 2: delivery on hub A spreads to hub B and nas3 (local change trigger)
lmtp $P-hubA kc new-on-A
if tb=$(wait_for 15 'new-on-A' hub_kc B) && tn=$(wait_for 15 'new-on-A' nas_kev); then
  ok "delivery on A reached B in ${tb}s and nas3 in ${tn}s"
else bad "delivery on A did not spread"; fi

# 3: read mark set on hub B reaches A and nas3
podman exec $P-hubB doveadm flags add -u kc '\Seen' mailbox INBOX header Subject new-on-A
if t=$(wait_for 15 'new-on-A|seen' hub_kc A) && wait_for 15 'new-on-A|seen' nas_kev >/dev/null; then
  ok "read mark on B reached A and nas3 (${t}s to A)"
else bad "flag propagation: A=[$(hub_kc A | tr '\n' ' ')] nas3=[$(nas_kev | tr '\n' ' ')]"; fi

# 4: change made on nas3 (no trigger there) arrives with the timer
msg new-on-nas3 | podman exec -i $P-nas3 doveadm save -u kev
if tb=$(wait_for 30 'new-on-nas3' hub_kc B); then ok "mail added on nas3 reached B via A (${tb}s, timer 5s)"
else bad "nas3 change did not arrive"; fi

# 5: delete on nas3 removes it everywhere
podman exec $P-nas3 doveadm expunge -u kev mailbox INBOX header Subject a-old
if t=$(wait_for 30 -n 'a-old' hub_kc B) && ! hub_kc A | grep -q a-old; then ok "delete on nas3 removed it on A and B (${t}s)"
else bad "expunge: A=[$(hub_kc A | tr '\n' ' ')] B=[$(hub_kc B | tr '\n' ' ')]"; fi

# 6: a user not mapped to nas3 syncs hub to hub only
lmtp $P-hubB sim for-sim
if t=$(wait_for 15 'for-sim' list $P-hubA sim); then ok "user sim synced B -> A (${t}s)"; else bad "sim not synced"; fi
nas_kev | grep -q for-sim && bad "sim's mail leaked to nas3" || ok "sim's mail not sent to nas3"

# 7: the peer login creates no hub user
podman exec $P-hubA doveadm user kev >/dev/null 2>&1 && bad "kev exists on hub" || ok "peer login kev is not a hub user"

# 8: peer down, then back
podman stop -t 1 $P-nas3 >/dev/null
lmtp $P-hubA kc while-nas3-down
if wait_for 15 'while-nas3-down' hub_kc B >/dev/null; then ok "hub to hub sync carries on while nas3 is down"; else bad "B blocked by nas3 outage"; fi
sleep 3
podman start $P-nas3 >/dev/null
if t=$(wait_for 60 'while-nas3-down' nas_kev); then ok "nas3 caught up after coming back (${t}s, includes retry backoff)"
else bad "nas3 did not catch up"; fi

# 9: restarting a sidecar does not repeat the full sync
podman restart -t 2 $P-psA >/dev/null; sleep 8
podman logs --since 9s $P-psA 2>&1 | grep -q '\[full\]' && bad "full sync repeated after restart" || ok "restart does not repeat the full sync"

# 10: final state identical on A and B, and nas3 matches kc
if [ "$(hub_kc A)" = "$(hub_kc B)" ] && [ "$(hub_kc A)" = "$(nas_kev)" ]; then ok "A, B and nas3 hold the same mail and flags ($(hub_kc A | wc -l) messages)"
else bad "final state differs"; echo "A:"; hub_kc A; echo "B:"; hub_kc B; echo "nas3:"; nas_kev; fi

echo "== sidecar warnings/errors (expected: nas3 failures during the outage)"
for h in A B; do podman logs $P-ps$h 2>&1 | grep -E 'WARNING|ERROR' | sed "s/^/ps$h: /" | cut -c1-220 | head -12; done
echo "== sync counts"; for h in A B; do echo "ps$h: $(podman logs $P-ps$h 2>&1 | grep -c ' synced ') syncs"; done
[ $fail = 0 ] && echo "ALL PASS" || echo "SOME FAILED"
exit $fail
