#!/bin/bash
# Pull-mode test: one hub keeps a read-only copy of a Dovecot 2.3 server
# (test/nas3sim, system user "kev" = hub user "kc") with direction = "pull".
# The server must never be written to: mail, flags and deletes made there
# arrive on the hub; anything done to kc on the hub is undone at the next
# pull and never reaches the server. KEEP=1 leaves the containers running.
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-pull
P=mhl
KEEP=${KEEP:-0}
fail=0
ok()   { echo "PASS  $*"; }
bad()  { echo "FAIL  $*"; fail=1; }

cleanup() {
  podman rm -f -v -t 1 $P-ps $P-hub $P-nas3 >/dev/null 2>&1
  podman volume rm -f $P-mail >/dev/null 2>&1
  podman secret rm $P-nas3pw >/dev/null 2>&1
  podman network rm -f $NET >/dev/null 2>&1
  [ -n "${T:-}" ] && rm -rf "$T"
}

echo "== build"
podman build -q -t localhost/mailhub-store:dev "$HERE/store" >/dev/null || exit 1
podman build -q -t localhost/mailhub-nas3sim:dev "$HERE/test/nas3sim" >/dev/null || exit 1

cleanup; T=$(mktemp -d); chmod 755 "$T"   # mounted as /etc/mailhub: Dovecot and uid 5000 must read it
[ "$KEEP" = 1 ] || trap cleanup EXIT

rnd() { head -c 18 /dev/urandom | base64 | tr -d '/+='; }
NASPW=$(rnd)
printf '%s' "$NASPW" | podman secret create $P-nas3pw - >/dev/null
printf 'kc:{PLAIN}%s:5000:5000::/srv/mail/kc::\n' "$(rnd)" > "$T/users"
cat > "$T/peers.toml" <<EOF
watch_seconds = 1
interval_seconds = 5
[[peer]]
name = "nas3"
host = "$P-nas3"
direction = "pull"
password_file = "/run/secrets/$P-nas3pw"
users = { kc = "kev" }
EOF

msg() { printf 'From: Outside <a@outside.test>\r\nTo: kc@example.test\r\nSubject: %s\r\nMessage-ID: <%s@outside.test>\r\nDate: %s\r\n\r\nbody of %s\r\n' "$1" "$1" "$(date -R)" "$1"; }
list() { # container user -> "mailbox|subject|seen", sorted
  podman exec "$1" doveadm -f tab fetch -u "$2" 'mailbox hdr.subject flags' all 2>/dev/null | tail -n +2 \
    | awk -F'\t' '{print $1 "|" $2 "|" ($3 ~ /Seen/ ? "seen" : "new")}' | sort
}
hub()  { list $P-hub kc; }
nas()  { list $P-nas3 kev | sed 's/^\./ /'; }
# the server's Maildir as files: name (with flags) and size, to prove nothing on it changed
nas_files() { podman exec $P-nas3 sh -c 'cd /home/kev/Maildir && find . -type f ! -name "dovecot*" | sort | xargs -r ls -l --time-style=+%s | awk "{print \$5, \$6, \$7}"'; }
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
lmtp() { # user subject
  msg "$2" | podman exec -i $P-hub python3 -c \
    "import smtplib,sys; s=smtplib.LMTP('127.0.0.1',24); s.sendmail('a@outside.test',['$1'],sys.stdin.buffer.read()); s.quit()"
}

echo "== start"
podman network create $NET >/dev/null
podman volume create $P-mail >/dev/null
podman run -d --name $P-nas3 --network $NET -e DOVEADM_PW="$NASPW" localhost/mailhub-nas3sim:dev >/dev/null
podman run -d --name $P-hub --network $NET -v "$T:/etc/mailhub:Z" -v $P-mail:/srv/mail localhost/mailhub-store:dev >/dev/null
sleep 3

# the server has mail and a folder; the hub has its own message for kc already
msg n-old | podman exec -i $P-nas3 doveadm save -u kev
podman exec $P-nas3 doveadm mailbox create -u kev Projects
msg n-proj | podman exec -i $P-nas3 doveadm save -u kev -m Projects
podman exec $P-nas3 doveadm flags add -u kev '\Seen' mailbox INBOX header Subject n-old
lmtp kc hub-only-before
before=$(nas_files)

podman run --rm --network $NET --user 5000 -v "$T:/etc/mailhub:ro,Z" --secret $P-nas3pw,uid=5000,mode=0400 \
  localhost/mailhub-store:dev peersync --check | grep -q 'config ok' && ok "peers.toml with direction = pull validates" || bad "config check"
sed 's/"pull"/"push"/' "$T/peers.toml" > "$T/bad.toml"
podman run --rm --network $NET --user 5000 -v "$T:/etc/mailhub:ro,Z" --secret $P-nas3pw,uid=5000,mode=0400 \
  localhost/mailhub-store:dev peersync -c /etc/mailhub/bad.toml --check 2>&1 | grep -q 'direction must be' \
  && ok "an unknown direction is refused" || bad "bad direction accepted"

asides() { podman exec $P-hub sh -c 'ls -d /srv/mail/kc/Maildir.before-pull-nas3-* 2>/dev/null' | wc -l; }

# the server is down when the sidecar starts: the first pull fails and is retried
podman stop -t 1 $P-nas3 >/dev/null
podman run -d --name $P-ps --network $NET --user 5000 -v "$T:/etc/mailhub:ro,Z" -v $P-mail:/srv/mail \
  --secret $P-nas3pw,uid=5000,mode=0400 localhost/mailhub-store:dev peersync >/dev/null
sleep 18   # retries at 5 s and 10 s
podman start $P-nas3 >/dev/null
fails=$(podman logs $P-ps 2>&1 | grep -c 'failed rc=')

# 1: first pull makes the hub an exact copy (folder, flags) and drops the hub-only message
if t=$(wait_for 60 'n-proj' hub) && [ "$(hub)" = "$(nas)" ]; then ok "first pull: hub = server, folder and read mark included (${t}s after the server came back)"
else bad "first pull: hub=[$(hub | tr '\n' ' ')] nas3=[$(nas | tr '\n' ' ')]"; fi
nas | grep -q hub-only && bad "hub-only message reached the server" || ok "the hub's own message did not reach the server"
podman exec $P-hub sh -c 'grep -rl "Subject: hub-only-before" /srv/mail/kc/Maildir.before-pull-nas3-*' >/dev/null 2>&1 \
  && ok "the hub's earlier mail was kept aside, not deleted" || bad "hub's earlier mail not kept"
[ "$fails" -ge 2 ] && [ "$(asides)" = 1 ] && ok "$fails failed first pulls while the server was down moved the Maildir aside once" \
  || bad "asides=$(asides) after $fails failed first pulls"

# 2: changes on the server arrive (new mail, read mark, delete)
msg n-new | podman exec -i $P-nas3 doveadm save -u kev
podman exec $P-nas3 doveadm flags add -u kev '\Seen' mailbox Projects header Subject n-proj
podman exec $P-nas3 doveadm expunge -u kev mailbox INBOX header Subject n-old
before=$(nas_files)
if t=$(wait_for 30 -n 'n-old' hub) && wait_for 10 'n-proj|seen' hub >/dev/null && [ "$(hub)" = "$(nas)" ]; then
  ok "new mail, read mark and delete on the server reached the hub (${t}s, timer 5s)"
else bad "server changes: hub=[$(hub | tr '\n' ' ')] nas3=[$(nas | tr '\n' ' ')]"; fi

# 3: changes made on the hub are undone and never reach the server
lmtp kc hub-delivery
podman exec $P-hub doveadm flags add -u kc '\Seen' mailbox INBOX header Subject n-new
podman exec $P-hub doveadm expunge -u kc mailbox Projects all
if t=$(wait_for 30 'n-proj' hub) && wait_for 10 -n 'hub-delivery' hub >/dev/null && wait_for 10 'n-new|new' hub >/dev/null; then
  ok "local delivery, read mark and delete on the hub were undone by the next pull (${t}s)"
else bad "hub changes not undone: hub=[$(hub | tr '\n' ' ')]"; fi
[ "$(hub)" = "$(nas)" ] && ok "hub = server again" || bad "hub differs: hub=[$(hub | tr '\n' ' ')] nas3=[$(nas | tr '\n' ' ')]"
podman exec $P-hub sh -c 'grep -rl "Subject: hub-delivery" /srv/mail/kc/Maildir.before-pull-nas3-*' >/dev/null 2>&1 \
  && ok "the message written on the hub was kept aside by the restart" || bad "hub-delivery not kept aside"
sleep 6   # at least one more timer round
after=$(nas_files)
if [ "$before" = "$after" ]; then ok "the server's Maildir files are untouched (names, flags, sizes, times)"
else bad "server Maildir changed"; diff <(echo "$before") <(echo "$after"); fi

# 4: restart does not repeat the full pull
podman restart -t 2 $P-ps >/dev/null; sleep 8
podman logs --since 9s $P-ps 2>&1 | grep -q '\[full\]' && bad "full pull repeated after restart" || ok "restart does not repeat the full pull"
podman logs $P-ps 2>&1 | grep -q 'synced kc <- nas3:kev' && ok "log shows the one-way arrow" || bad "log line"

echo "== sidecar warnings/errors (expected: server-down failures at the start, one restart after the hub write)"
podman logs $P-ps 2>&1 | grep -E 'WARNING|ERROR' | cut -c1-220 | head -12
[ $fail = 0 ] && echo "ALL PASS" || echo "SOME FAILED"
exit $fail
