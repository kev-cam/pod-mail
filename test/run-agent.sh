#!/bin/bash
# Agent test: a store and a desktop sharing the spool, with test/fakeclaude.py
# standing in for Claude Code. Mail a user's filters tag Agent goes to the
# agent: its own rules, the checks for mail never to answer, the question to
# "Claude", and what comes back (a reply for Thunderbird to send, a draft, a
# tag, a new rule). Sending itself is test/run-send.sh. Everything is removed
# afterwards (KEEP=1 leaves it running).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-agent
P=mha
KEEP=${KEEP:-0}
fail=0
ok()  { echo "PASS  $*"; }
bad() { echo "FAIL  $*"; fail=1; }

cleanup() {
  podman rm -f -v -t 2 $P-desktop $P-store >/dev/null 2>&1
  podman volume rm -f $P-spool $P-home >/dev/null 2>&1
  podman network rm -f $NET >/dev/null 2>&1
  [ -n "${T:-}" ] && rm -rf "$T"
}

echo "== build"
podman build -q -t localhost/mailhub-store:dev "$HERE/store" >/dev/null || exit 1
podman build -q -t localhost/mailhub-desktop:dev "$HERE/desktop" >/dev/null || exit 1
cleanup
T=$(mktemp -d); chmod 755 "$T"
[ "$KEEP" = 1 ] || trap cleanup EXIT
mkdir -p "$T/hub/rules" "$T/hub/agent" "$T/keys" "$T/setup" "$T/relay" "$T/fake"
chmod 777 "$T/fake"; : > "$T/keys/authorized_keys"
cp "$HERE/test/fakeclaude.py" "$T/fake/claude"; chmod 755 "$T/fake/claude"
for u in sg other; do
  printf '%s:{PLAIN}%s:5000:5000::/srv/mail/%s::\n' $u "$(head -c 12 /dev/urandom | base64)" $u >> "$T/hub/users"
done
cat > "$T/hub/rules/sg.dat" <<'EOF'
version="9"
logging="no"
name="Questions to check"
enabled="yes"
type="17"
action="AddTag"
actionValue="agent-draft"
condition="AND (subject,contains,Draftme)"
name="Everything else to the agent"
enabled="yes"
type="17"
action="AddTag"
actionValue="agent"
condition="ALL"
EOF
cp "$T/hub/rules/sg.dat" "$T/hub/rules/other.dat"
cat > "$T/hub/agent/sg.json" <<'EOF'
{"enabled": true, "instructions": "You answer for Sim Guru (test). Sign as Sim Guru.",
 "addresses": ["sg@example.com"], "hourly_limit": 20, "model": "opus"}
EOF

echo "== start"
podman network create $NET >/dev/null
podman run -d --name $P-store --network $NET --network-alias store -e MAILHUB_RULES_RERUN=3 -v "$T/hub:/etc/mailhub:z" \
  -v $P-spool:/var/spool/mailhub localhost/mailhub-store:dev >/dev/null
podman run -d --name $P-desktop --network $NET -v "$T/keys:/etc/mailhub-ssh:ro,z" -v "$T/setup:/etc/mailhub-setup:ro,z" \
  -v "$T/relay:/etc/mailhub-relay:ro,z" -v $P-home:/home/tb -v $P-spool:/var/spool/mailhub -v "$T/fake:/fake:z" \
  -e MAILHUB_CLAUDE=/fake/claude -e MAILHUB_AGENT_RETRY=1 localhost/mailhub-desktop:dev >/dev/null

wait_for() { local end=$(( $(date +%s) + $1 )); shift
  while [ "$(date +%s)" -le $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
sx() { podman exec -i $P-store "$@"; }
n=0
deliver() { # user subject from [extra header]
  n=$((n + 1))
  sx python3 -c '
import smtplib, sys
u, s, f, x, n = sys.argv[1:6]
msg = (f"From: {f}\r\nTo: {u}@example.com\r\nSubject: {s}\r\nMessage-ID: <m{n}@test>\r\n"
       f"Date: Mon, 21 Dec 2026 10:00:00 +0000\r\n" + (x + "\r\n" if x else "") + "\r\nHello, do you do this?\r\n")
with smtplib.LMTP("127.0.0.1", 24) as c:
    c.sendmail("a@x.com", [u], msg)' "$1" "$2" "$3" "${4:-}" $n
}
up() { sx doveadm mailbox status -u sg messages INBOX && sx doveadm mailbox status -u other messages INBOX; }
wait_for 30 up || { bad "store did not start"; podman logs $P-store | tail; exit 1; }
sleep 4                                 # the engine has seen both INBOXes: what comes now is new mail
logged() { grep -q -- "$1" "$T/hub/rules/${2:-sg}.log" 2>/dev/null; }
spooled() { sx sh -c "grep -l -- '$2' /var/spool/mailhub/$1/*.json /var/spool/mailhub/$1/*/*.json 2>/dev/null | head -1"; }
st() { sx cat /var/spool/mailhub/status/agent.json; }

# not signed in: the question waits
deliver sg "Question about pricing" "Alice <alice@example.com>"
wait_for 20 sx sh -c 'ls /var/spool/mailhub/agent/queue/*.json' && ok "tagged Agent: queued for the desktop" \
  || bad "not queued: $(cat "$T/hub/rules/sg.log" 2>&1)"
wait_for 30 sh -c "podman exec $P-store cat /var/spool/mailhub/status/agent.json | grep -q '\"signed_in\": false'" \
  && sleep 5 && sx sh -c 'ls /var/spool/mailhub/agent/queue/*.json' >/dev/null 2>&1 \
  && ok "while Claude Code is not signed in, it waits (and the status says so)" || bad "status: $(st 2>&1)"

touch "$T/fake/signed-in"
replied() { [ -n "$(spooled send 'Re: Question about pricing')" ]; }
wait_for 60 replied && ok "once signed in, Claude is asked and the reply goes to Thunderbird's queue" \
  || bad "no reply queued: $(st) $(cat "$T/hub/rules/sg.log")"
# the desktop's sender may take the job on (send/active, sent, failed) while it is read
job=$(sx sh -c "for i in 1 2 3 4 5; do f=\$(grep -l -- 'Re: Question about pricing' /var/spool/mailhub/send/*.json \
  /var/spool/mailhub/send/*/*.json 2>/dev/null | head -1); [ -n \"\$f\" ] && cat \"\$f\" 2>/dev/null && exit 0; sleep 1; done")
printf '%s' "$job" | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert d["to"] == ["alice@example.com"], d
assert d["reply_to"] == "<m1@test>", d
assert d["body"].startswith("Thanks for asking"), d
assert d["user"] == "sg"' && ok "the reply: to the sender, threaded on the message, Claude's text, in Thunderbird's send queue (Thunderbird sending it is test/run-send.sh)" \
  || bad "reply: $job"
python3 - "$T/fake/last-args" "$T/fake/last-prompt" <<'PY' && ok "Claude Code gets no tools, the JSON form, the model; the prompt has the instructions and the message" || bad "args/prompt: $(cat "$T/fake/last-args")"
import json, sys
a = json.load(open(sys.argv[1])); p = open(sys.argv[2]).read()
assert a[a.index("--tools") + 1] == "", a
assert "--json-schema" in a and a[a.index("--model") + 1] == "opus" and "--strict-mcp-config" in a, a
assert "Sign as Sim Guru" in p and "<message>" in p and "Hello, do you do this?" in p and "Subject: Question about pricing" in p, p
PY
[ "$(sx doveadm search -u sg mailbox INBOX KEYWORD answered 2>/dev/null | wc -l)" = 1 ] && ok "Claude's tag is set on the message" || bad "tag"
logged "reply to alice@example.com sent to Thunderbird" && ok "the user's log says what the agent did" || bad "log: $(cat "$T/hub/rules/sg.log")"

# never answered
deliver sg "Weekly news" "News <news@example.com>" "List-Id: <news.example.com>"
deliver sg "Old one" "Carol <carol@example.com>" "X-Mailhub-Backfill: yes"
deliver sg "Note to self" "Me <sg@example.com>"
deliver sg "Another question" "Alice <alice@example.com>"
deliver sg "Your order" "Shop <no-reply@shop.example>"
deliver sg "Out of office" "Bot <bot@example.com>" "Auto-Submitted: auto-replied"
allnot() { logged "not answered (mailing-list" && logged "not answered (old mail" && logged "not answered (the user's own address" \
           && logged "alice@example.com was answered in the last day" && logged "not answered (a no-reply address" \
           && logged "not answered (automatic mail"; }
wait_for 20 allnot && ok "never answered: lists, old mail, own address, a sender answered today, no-reply, automatic mail" \
  || bad "checks: $(cat "$T/hub/rules/sg.log")"

# Claude adds a rule; the next such message is decided by the rule
deliver sg "Invoice 123" "Dave <dave@example.com>"
rule() { grep -q '"name": "Invoices"' "$T/hub/rules/sg.agent.json" 2>/dev/null; }
wait_for 60 rule && logged "new rule 'Invoices'" && ok "Claude's new rule is added (and logged)" || bad "rule: $(cat "$T/hub/rules/sg.agent.json" "$T/hub/rules/sg.log" 2>&1)"
cp "$T/fake/last-prompt" "$T/prompt.before"
deliver sg "Invoice 456" "Erin <erin@example.com>"
wait_for 20 logged "agent rule 'Invoices': left for the user" && cmp -s "$T/prompt.before" "$T/fake/last-prompt" \
  && ok "the rule decides the next invoice; Claude is not asked" || bad "rule use: $(tail -3 "$T/hub/rules/sg.log")"
grep -q '"hits": 1' "$T/hub/rules/sg.agent.json" && ok "the rule counts its use" || bad "hits"

# drafts
deliver sg "Unsure about this" "Frank <frank@example.com>"
deliver sg "Draftme please" "Gina <gina@example.com>"
drafts() { [ -n "$(spooled drafts 'Re: Unsure about this')" ] && [ -n "$(spooled drafts 'Re: Draftme please')" ]; }
wait_for 60 drafts && ok "a reply Claude is unsure of, and any reply to mail tagged Agent-draft, waits for approval" \
  || bad "drafts: $(sx ls /var/spool/mailhub/drafts) $(tail -4 "$T/hub/rules/sg.log")"
[ -z "$(spooled send 'Re: Draftme please')" ] && ok "(and is not sent)" || bad "a draft was sent"

# a bad rule is refused, the reply still goes
deliver sg "Bad rule here" "Hank <hank@example.com>"
wait_for 60 logged "rule not added" && [ -n "$(spooled send 'Re: Bad rule here')" ] && ! grep -q Everything "$T/hub/rules/sg.agent.json" \
  && ok "a rule that would catch nearly everything is refused" || bad "bad rule: $(tail -3 "$T/hub/rules/sg.log")"

# Claude fails: tried 3 times, then logged
deliver sg "Fail now" "Ivan <ivan@example.com>"
wait_for 60 logged "did not answer: Claude Code: Rate limited" && ok "when Claude fails three times, the log says so" \
  || bad "failure: $(st) $(tail -3 "$T/hub/rules/sg.log")"

# a user whose agent is not set up
deliver other "Hello other" "Jo <jo@example.com>"
wait_for 20 logged "agent: not set up for this user" other && ok "a user without agent settings: the log says so, nothing asked" \
  || bad "other: $(cat "$T/hub/rules/other.log" 2>&1)"
st | grep -q '"signed_in": true' && st | grep -q '"email": "owner@example.com"' && ok "the status shows the sign-in" || bad "status: $(st)"
sverr=$(podman logs $P-store 2>&1 | grep -i 'sieve' | grep -i error | head -2)
! grep -q "again: " "$T/hub/rules/sg.log" && ok "the filters running again (every 3 s here) asked the agent nothing twice" \
  || bad "again: $(grep 'again: ' "$T/hub/rules/sg.log" | head -3)"
[ -z "$sverr" ] && ok "deliveries run the global Sieve script without errors (it is compiled at start)" || bad "sieve: $sverr"

[ $fail = 0 ] && echo "ALL PASS" || { echo "SOME FAILED"; podman logs $P-store 2>&1 | grep -i -e rules -e agent | tail -10; podman logs $P-desktop 2>&1 | grep agent | tail -10; }
exit $fail
