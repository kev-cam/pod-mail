#!/bin/bash
# Step-1 test: an "upstream" IMAP server (outside mailbox) -> fetcher (IDLE)
# -> store (LMTP + Sieve). Everything runs on a private Podman network and is
# removed afterwards (KEEP=1 leaves it running). No real accounts are used.
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-test
P=mht
KEEP=${KEEP:-0}
fail=0
ok()   { echo "PASS  $*"; }
bad()  { echo "FAIL  $*"; fail=1; }

cleanup() {
  podman rm -f -v -t 2 $P-fetch $P-store $P-upstream >/dev/null 2>&1
  podman volume rm -f $P-mail $P-state >/dev/null 2>&1
  podman secret rm $P-alice >/dev/null 2>&1
  podman network rm -f $NET >/dev/null 2>&1
  rm -rf "$T"
}

echo "== build"
podman build -q -t localhost/mailhub-store:dev "$HERE/store" >/dev/null || exit 1
podman build -q -t localhost/mailhub-fetch:dev "$HERE/fetcher" >/dev/null || exit 1

T=$(mktemp -d)
cleanup 2>/dev/null; T=$(mktemp -d)
[ "$KEEP" = 1 ] || trap cleanup EXIT

# --- test-only passwords, random each run
PW=$(head -c 18 /dev/urandom | base64 | tr -d '/+=')
mkdir -p "$T/up/sieve" "$T/hub/sieve/users" "$T/fetch"
echo "alice:{PLAIN}$PW:5000:5000::/srv/mail/alice::" > "$T/up/users"
printf 'kc:{PLAIN}%s:5000:5000::/srv/mail/kc::\nsim:{PLAIN}%s:5000:5000::/srv/mail/sim::\n' \
  "$(head -c 12 /dev/urandom | base64)" "$(head -c 12 /dev/urandom | base64)" > "$T/hub/users"
printf '%s' "$PW" | podman secret create $P-alice - >/dev/null

# kc files mail sent to any sales@ alias into a Sales folder.
cat > "$T/hub/sieve/users/kc.sieve" <<'EOF'
require ["fileinto", "mailbox"];
if header :matches "X-Mailhub-Recipient" "sales@*" {
  fileinto :create "Sales";
  stop;
}
EOF

cat > "$T/fetch/fetch.toml" <<'EOF'
dedupe = true
[store]
lmtp_host = "mht-store"
[state]
path = "/state/fetch.sqlite"
[events]
log = "/state/events.jsonl"
[routes]
default = "kc"
[[routes.rule]]
match = "*@sim.test"
user = "sim"
[[routes.rule]]
match = "*@example.test"
user = "kc"
[[account]]
name = "upstream-alice"
host = "mht-upstream"
tls = "none"
username = "alice"
password_file = "/run/secrets/mht-alice"
folders = ["INBOX"]
deliver = "route"
after = "keep"
initial = "all"
idle = true
EOF

msg() { # id to subject
  printf 'Return-Path: <sender@outside.test>\r\nFrom: Outside <sender@outside.test>\r\nTo: %s\r\nSubject: %s\r\nMessage-ID: <%s@outside.test>\r\nDate: %s\r\n\r\nbody of %s\r\n' \
    "$2" "$3" "$1" "$(date -R)" "$1"
}
save_up() { msg "$@" | podman exec -i $P-upstream doveadm save -u alice; }
count() { # user mailbox
  podman exec $P-store doveadm -f flow mailbox status -u "$1" messages "$2" 2>/dev/null | sed -n 's/.*messages=\([0-9]*\).*/\1/p'
}
wait_count() { # user mailbox want timeout -> prints seconds
  local s=$(date +%s.%N) i
  for i in $(seq 1 $(( $4 * 10 ))); do
    [ "$(count "$1" "$2")" = "$3" ] && { echo "$(echo "$(date +%s.%N) - $s" | bc)"; return 0; }
    sleep 0.1
  done
  return 1
}

echo "== start"
podman network create $NET >/dev/null
podman volume create $P-mail >/dev/null; podman volume create $P-state >/dev/null
podman run -d --name $P-upstream --network $NET -v "$T/up:/etc/mailhub:Z" localhost/mailhub-store:dev >/dev/null
podman run -d --name $P-store --network $NET -v "$T/hub:/etc/mailhub:Z" -v $P-mail:/srv/mail \
  -p 127.0.0.1:10143:143 localhost/mailhub-store:dev >/dev/null
sleep 2

# 1: present before the fetcher starts (initial = "all" must import it)
save_up m1 "Kevin <kc@example.test>" "first, before fetcher"
podman run -d --name $P-fetch --network $NET -v "$T/fetch/fetch.toml:/etc/mailhub/fetch.toml:ro,Z" \
  -v $P-state:/state:U --secret $P-alice,uid=5001,mode=0400 localhost/mailhub-fetch:dev >/dev/null
if t=$(wait_count kc INBOX 1 20); then ok "existing mail imported on first run (${t}s)"; else bad "initial import"; fi

# 2: alias funnel + Sieve; measures push latency
sleep 1
save_up m2 "Sales Desk <sales@example.test>" "to the sales alias"
if t=$(wait_count kc Sales 1 20); then ok "pushed + routed to kc, Sieve filed into Sales (${t}s after arrival)"; else bad "push/route/sieve"; fi

# 3: a different domain routes to another user
save_up m3 "hello@sim.test" "for sim"
if t=$(wait_count sim INBOX 1 20); then ok "route *@sim.test -> sim (${t}s)"; else bad "route to sim"; fi

# 4: same Message-ID again (alias funnel duplicate) is delivered once
save_up m2 "Other Alias <info@example.test>" "duplicate of m2"
sleep 3
[ "$(count kc INBOX)" = 1 ] && [ "$(count kc Sales)" = 1 ] && ok "duplicate Message-ID suppressed" || bad "dedupe (INBOX=$(count kc INBOX) Sales=$(count kc Sales))"

# headers added for Sieve
h=$(podman exec $P-store doveadm fetch -u kc 'hdr.x-mailhub-recipient hdr.x-mailhub-account' mailbox Sales all 2>&1 | tr -s ' \n' ' ')
echo "$h" | grep -q 'sales@example.test' && echo "$h" | grep -q 'upstream-alice' && ok "X-Mailhub headers present" || bad "headers: $h"

# events
n=$(podman exec $P-fetch sh -c 'wc -l < /state/events.jsonl')
[ "$n" = 3 ] && ok "3 delivery events logged" || bad "events=$n"

# upstream copy kept (after = keep) and still unread
up=$(podman exec $P-upstream doveadm -f flow mailbox status -u alice 'messages unseen' INBOX)
echo "$up" | grep -q 'messages=4 unseen=4' && ok "upstream mail kept and left unread" || bad "upstream: $up"

# restart: nothing re-delivered
podman restart -t 2 $P-fetch >/dev/null; sleep 4
[ "$(podman exec $P-fetch sh -c 'wc -l < /state/events.jsonl')" = 3 ] && ok "restart re-delivers nothing" || bad "restart redelivered"

# store answers IMAP on the published port
if python3 - <<'EOF'
import imaplib; m = imaplib.IMAP4("127.0.0.1", 10143, timeout=5); print(m.welcome.decode()); m.logout()
EOF
then ok "store IMAP reachable on 127.0.0.1:10143"; else bad "IMAP port"; fi

echo "== fetcher log (tail)"
podman logs $P-fetch 2>&1 | tail -8
[ $fail = 0 ] && echo "ALL PASS" || echo "SOME FAILED"
exit $fail
