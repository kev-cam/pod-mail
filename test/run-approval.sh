#!/bin/bash
# Approval by email: a store and a desktop sharing the spool, test/fakeclaude.py
# standing in for Claude Code, and the test standing in for Thunderbird's
# sending (it moves the hub's messages to send/sent/ with a Message-ID). What
# the agent leaves for approval is mailed to the approvers; their answer, in
# their own words, goes to the agent, not the filters, and is carried out:
# done now, discarded, the text changed, or held until midnight (their time
# zone) and done then; the approver is told what was done. Only an approver's
# answer counts, automatic answers are left alone, a request with no answer is
# sent again (a day later: the test makes one a day old), and a request settled on the Agent page is
# settled. Everything is removed afterwards (KEEP=1 leaves it running).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-approval
P=mhp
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
touch "$T/fake/signed-in"
printf 'sg:{PLAIN}%s:5000:5000::/srv/mail/sg::\n' "$(head -c 12 /dev/urandom | base64)" > "$T/hub/users"
cat > "$T/hub/rules/sg.dat" <<'EOF'
version="9"
logging="no"
name="Everything to the agent"
enabled="yes"
type="17"
action="AddTag"
actionValue="agent-draft"
condition="ALL"
EOF
cat > "$T/hub/agent/sg.json" <<'EOF'
{"enabled": true, "instructions": "You answer for Sim Guru (test).", "addresses": ["sg@example.com"],
 "hourly_limit": 50, "model": "opus", "approvers": ["boss@example.com"],
 "alerts": ["boss@example.com"], "alerts_skip": ["Kevin Boss"], "timezone": "America/Los_Angeles"}
EOF

echo "== start"
podman network create $NET >/dev/null
podman run -d --name $P-store --network $NET \
  -e MAILHUB_ADMIN_URL=http://127.0.0.1:19180 -e MAILHUB_HOST=testhost -v "$T/hub:/etc/mailhub:z" \
  -v $P-spool:/var/spool/mailhub localhost/mailhub-store:dev >/dev/null
# the desktop's sender on another port: the add-on never takes the jobs, the test does
podman run -d --name $P-desktop --network $NET -v "$T/keys:/etc/mailhub-ssh:ro,z" -v "$T/setup:/etc/mailhub-setup:ro,z" \
  -v "$T/relay:/etc/mailhub-relay:ro,z" -v $P-home:/home/tb -v $P-spool:/var/spool/mailhub -v "$T/fake:/fake:z" \
  -e MAILHUB_CLAUDE=/fake/claude -e MAILHUB_AGENT_RETRY=1 -e MAILHUB_TBSEND_PORT=18095 localhost/mailhub-desktop:dev >/dev/null

wait_for() { local end=$(( $(date +%s) + $1 )); shift
  while [ "$(date +%s)" -le $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
sx() { podman exec -i $P-store "$@"; }
n=0
deliver() { # subject from body [extra headers]
  n=$((n + 1))
  sx python3 -c '
import smtplib, sys
s, f, b, x, n = sys.argv[1:6]
msg = (f"From: {f}\r\nTo: sg@example.com\r\nSubject: {s}\r\nMessage-ID: <m{n}@test>\r\n"
       f"Date: Wed, 23 Dec 2026 10:00:00 +0000\r\n" + (x.replace("|", "\r\n") + "\r\n" if x else "") + f"\r\n{b}\r\n")
with smtplib.LMTP("127.0.0.1", 24) as c:
    c.sendmail("a@x.com", ["sg"], msg)' "$1" "$2" "$3" "${4:-}" $n
}
up() { sx doveadm mailbox status -u sg messages INBOX; }
wait_for 90 up || { bad "store did not start"; podman logs $P-store | tail; exit 1; }
sleep 4
logged() { grep -q -- "$1" "$T/hub/rules/sg.log" 2>/dev/null; }
# the hub's message about a request (by subject text), as the store sees it
outgoing() { sx sh -c "grep -l -- '$1' /var/spool/mailhub/send/*.json 2>/dev/null | head -1"; }
token_of() { sx cat "$1" | python3 -c 'import json,re,sys; print(re.search(r"#([0-9a-f]{10})", json.load(sys.stdin)["subject"]).group(1))'; }
# Thunderbird "sends" it: send/sent/ID.json with the Message-ID it got
tb_sent() { # file message-id
  sx python3 -c '
import json, os, sys
p, mid = sys.argv[1:3]
d = json.load(open(p)); d["sent"] = {"headerMessageId": mid}
q = os.path.join(os.path.dirname(p), "sent", os.path.basename(p))
os.makedirs(os.path.dirname(q), exist_ok=True); json.dump(d, open(q, "w")); os.unlink(p)' "$1" "$2"
  sleep 4                               # the hub learns the Message-ID
}
draft_for() { sx sh -c "grep -l -- '$1' /var/spool/mailhub/drafts/*.json 2>/dev/null | head -1"; }
request_for() { # subject of the mail the draft answers: its request in the send queue
  outgoing "Approval needed: email reply to $1"; }
has_request() { [ -n "$(request_for "$1")" ]; }

# 1: a draft: the request goes to the approver, with the text and how to answer
deliver "Unsure about A" "Frank <frank@example.com>" "Hello, a question."
wait_for 150 has_request frank@example.com && ok "a draft waits for approval: the request is mailed to the approver" \
  || bad "no request: $(tail -4 "$T/hub/rules/sg.log") $(sx ls /var/spool/mailhub/send /var/spool/mailhub/drafts)"
r1=$(request_for frank@example.com)
j=$(sx cat "$r1")
printf '%s' "$j" | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert d["to"] == ["boss@example.com"] and d["user"] == "sg" and d["kind"] == "approval", d
assert "Let me check and come back to you." in d["body"] and "Reply to this message to answer" in d["body"], d["body"]
assert "===== TEXT =====\nLet me check" in d["body"] and "http://127.0.0.1:19180/agent?draft=sg-" in d["body"] and "on testhost" in d["body"], d["body"]
assert "Unsure about A" in d["body"] and "America/Los_Angeles" in d["body"], d["body"]' \
  && ok "(to the approver, with the draft's text, the message it answers, how to answer, the time zone and the hub's address)" || bad "request: $j"
t1=$(token_of "$r1")
logged "approval request #$t1 for email reply to frank@example.com sent to boss@example.com" && ok "(logged)" || bad "log: $(tail -3 "$T/hub/rules/sg.log")"
tb_sent "$r1" "<r1@tb.test>"

# 2: the same subject from someone else is not an answer
deliver "Re: Approval needed [mailhub #$t1]" "Mallory <mallory@example.com>" "yes"
sleep 8
[ -n "$(draft_for 'Re: Unsure about A')" ] && ! logged "answer from mallory" \
  && ok "someone who is not an approver cannot approve, even with the token" || bad "mallory: $(tail -3 "$T/hub/rules/sg.log")"

# 3: the approver answers (a reply to the request, the token gone from the subject): yes
deliver "Re: Approval needed" "Boss <boss@example.com>" "yes please" "In-Reply-To: <r1@tb.test>|References: <r1@tb.test>"
sent_a() { [ -n "$(outgoing 'Re: Unsure about A')" ]; }
wait_for 150 sent_a && logged "approved by email from boss@example.com and sent to Thunderbird" \
  && ok "the approver's 'yes', read by the agent: the reply goes to Thunderbird" \
  || bad "yes: $(tail -4 "$T/hub/rules/sg.log")"
[ -z "$(draft_for 'Re: Unsure about A')" ] && ok "(and the draft is gone)" || bad "draft left"
ans=$(sx sh -c "grep -l 'What the hub did' /var/spool/mailhub/send/*.json | head -1")
a=$(sx cat "$ans" 2>/dev/null)
printf '%s' "$a" | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert d["to"] == ["boss@example.com"] and d["reply_to"] == "<m3@test>", d
assert "#'$t1'" in d["subject"] and "Doing it now." in d["body"] and "- email reply to frank@example.com: done now; what goes out:\n\nLet me check" in d["body"], d' \
  && ok "the approver is told what was done, in a reply carrying the token" || bad "answer: $a"
grep -q "Item 1: email reply to frank@example.com" "$T/fake/last-prompt" && grep -q "The current time: .* (time zone America/Los_Angeles)" "$T/fake/last-prompt" \
  && ok "Claude was shown the items, the time and the time zone" || bad "prompt: $(head -c 800 "$T/fake/last-prompt")"
[ "$(sx doveadm search -u sg mailbox INBOX header Message-ID '<m3@test>' SEEN | wc -l)" = 1 ] \
  && ! logged "uid [0-9]* 'Re: Approval needed': Everything" && ok "the answer is marked read and not filtered" \
  || bad "answer filtered: $(grep "Re: Approval needed'" "$T/hub/rules/sg.log")"
sx rm -f "$ans"

# 4: held until midnight, then done
deliver "Unsure about B" "Gina <gina@example.com>" "Hello again."
wait_for 150 has_request gina@example.com || bad "no request for B"
r2=$(request_for gina@example.com); t2=$(token_of "$r2"); tb_sent "$r2" "<r2@tb.test>"
deliver "Re: Approval needed [mailhub #$t2]" "Boss <boss@example.com>" "post it at midnight"
held() { sx sh -c "grep -l '\"post_at_local\": \"[A-Z][a-z][a-z] [0-9-]* 00:00 P[SD]T\"' /var/spool/mailhub/drafts/*.json"; }
wait_for 150 held && logged "held until .* 00:00 P[SD]T by email from boss@example.com" \
  && ok "'post it at midnight': held until midnight in the approver's time zone" || bad "held: $(tail -3 "$T/hub/rules/sg.log")"
[ -z "$(outgoing 'Re: Unsure about B')" ] && ok "(and not sent yet)" || bad "sent early"
f=$(held | head -1)
sx python3 -c 'import json,sys,time; p=sys.argv[1]; d=json.load(open(p)); d["post_at"]=time.time()-1; json.dump(d,open(p,"w"))' "$f"
sent_b() { [ -n "$(outgoing 'Re: Unsure about B')" ]; }
wait_for 90 sent_b && logged "approved for .* by boss@example.com and sent to Thunderbird" \
  && ok "when the time comes, it is sent" || bad "not sent at the time: $(tail -3 "$T/hub/rules/sg.log")"

# 5: the text changed as asked; 6: no
deliver "Unsure about C" "Hank <hank@example.com>" "Third."
wait_for 150 has_request hank@example.com || bad "no request for C"
r3=$(request_for hank@example.com); t3=$(token_of "$r3"); tb_sent "$r3" "<r3@tb.test>"
deliver "Re: Approval needed [mailhub #$t3]" "Boss <boss@example.com>" "change it to say something else"
changed() { sx sh -c "grep -l 'Changed as asked. (test)' /var/spool/mailhub/send/*.json"; }
wait_for 150 changed && logged "(with the text changed)" && ok "the text is changed as the approver asked, then sent" \
  || bad "change: $(tail -3 "$T/hub/rules/sg.log")"
# the text changed between the marks of the quoted request (wrapped by the mail program), with no other words
deliver "Unsure about C2" "Hal <hal@example.com>" "Third, again."
wait_for 150 has_request hal@example.com || bad "no request for C2"
rq=$(request_for hal@example.com); tq=$(token_of "$rq"); tb_sent "$rq" "<rq@tb.test>"
deliver "Re: Approval needed [mailhub #$tq]" "Boss <boss@example.com>" $'On Wednesday, SG wrote:\n> This is what goes out:\n>\n> ===== TEXT =====\n> My own words, which go out just as they are, and are long enough to be \n> wrapped <here> by the mail program.\n>\n> Boss\n> ===== END OF TEXT =====\n> - no: it is dropped'
own() { sx sh -c "grep -lF '\"body\": \"My own words, which go out just as they are, and are long enough to be wrapped <here> by the mail program.\\n\\nBoss\"' /var/spool/mailhub/send/*.json"; }
wait_for 150 own && ok "a text edited in the quoted request is what goes out, to the letter" \
  || bad "edited: $(tail -3 "$T/hub/rules/sg.log") $(sx sh -c 'cat /var/spool/mailhub/send/*.json' | grep -F 'My own')"
# quoted back as it was, with a "yes": not a change
deliver "Unsure about C3" "Hugo <hugo@example.com>" "Third, once more."
wait_for 150 has_request hugo@example.com || bad "no request for C3"
rq=$(request_for hugo@example.com); tq=$(token_of "$rq"); tb_sent "$rq" "<rq2@tb.test>"
q=$(sx python3 -c 'import json,sys; print("".join("> "+l+"\n" for l in json.load(open(sys.argv[1]))["body"].split("\n")))' "${rq%/*}/sent/${rq##*/}")
deliver "Re: Approval needed [mailhub #$tq]" "Boss <boss@example.com>" "yes

$q"
sent_c3() { [ -n "$(outgoing 'Re: Unsure about C3')" ]; }
wait_for 150 sent_c3 && ! grep "#$tq.*answered" "$T/hub/rules/sg.log" | grep -q "text changed" \
  && ok "(and quoted back as it was, it is not a change)" || bad "quoted: $(tail -3 "$T/hub/rules/sg.log")"

deliver "Unsure about D" "Ivan <ivan@example.com>" "Fourth."
wait_for 150 has_request ivan@example.com || bad "no request for D"
r4=$(request_for ivan@example.com); t4=$(token_of "$r4"); tb_sent "$r4" "<r4@tb.test>"
deliver "Re: Approval needed [mailhub #$t4]" "Boss <boss@example.com>" "no thanks"
wait_for 150 logged "email reply to ivan@example.com: discarded by email from boss@example.com" \
  && [ -z "$(draft_for 'Re: Unsure about D')" ] && [ -z "$(outgoing 'Re: Unsure about D')" ] \
  && ok "'no': discarded" || bad "no: $(tail -3 "$T/hub/rules/sg.log")"

# 7: an automatic answer is left alone; 8: no answer: sent again; settled on the Agent page: settled
deliver "Unsure about E" "Jo <jo@example.com>" "Fifth."
wait_for 150 has_request jo@example.com || bad "no request for E"
r5=$(request_for jo@example.com); t5=$(token_of "$r5"); tb_sent "$r5" "<r5@tb.test>"
deliver "Out of office [mailhub #$t5]" "Boss <boss@example.com>" "yes, I am away" "Auto-Submitted: auto-replied"
wait_for 90 logged "an automatic answer to approval request #$t5; left alone" && [ -n "$(draft_for 'Re: Unsure about E')" ] \
  && ok "an automatic answer (out of office) is left alone" || bad "auto: $(tail -3 "$T/hub/rules/sg.log")"
sx python3 -c 'import json,sys; p=sys.argv[1]; d=json.load(open(p)); d["last"]-=86401; json.dump(d,open(p,"w"))' /var/spool/mailhub/approvals/$t5.json
again() { [ -n "$(outgoing "Reminder: Approval needed: email reply to jo@example.com \[mailhub #$t5\]")" ]; }
wait_for 150 again && logged "approval request #$t5: no answer; sent again to boss@example.com (1 of 3)" \
  && ok "with no answer, the request is sent again" || bad "reminder: $(tail -3 "$T/hub/rules/sg.log")"
sx sh -c "rm -f \$(grep -l 'Re: Unsure about E' /var/spool/mailhub/drafts/*.json)"     # as Discard on the Agent page
closed() { sx grep -q '"closed"' /var/spool/mailhub/approvals/$t5.json; }
wait_for 60 closed && ok "a draft settled on the Agent page settles its request (no more reminders)" || bad "not closed"
deliver "Re: Reminder [mailhub #$t5]" "Boss <boss@example.com>" "yes"
wait_for 90 logged "approval request #$t5: nothing waits any more; told them" \
  && [ -n "$(sx sh -c "grep -l 'Nothing from this request is waiting any more' /var/spool/mailhub/send/*.json")" ] \
  && ok "an answer to a settled request: the approver is told nothing waits" || bad "late answer: $(tail -3 "$T/hub/rules/sg.log")"

# 8b: several things from one message: a request each; one sent for all of them (as before) is split
sx python3 -c '
import json, time
S = "/var/spool/mailhub/"
for i in (1, 2, 3):
    json.dump({"id": f"sg-many-a{i}", "job": "sg-many", "kind": "site", "user": "sg", "site": "linkedin", "action": "comment",
               "label": "comment on the post", "url": f"https://www.linkedin.com/post/{i}", "text": f"Comment number {i}.",
               "original": {"from": "X", "subject": "Many", "date": "today"}}, open(S + f"drafts/sg-many-a{i}.json", "w"))
t = time.time()
json.dump({"token": "00000000aa", "user": "sg", "to": ["boss@example.com"], "drafts": ["sg-many-a1", "sg-many-a2"],
           "created": "x", "created_t": t, "last": t, "reminders": 0, "sends": [], "checked": [], "message_ids": [],
           "replies": 0, "done": []}, open(S + "approvals/00000000aa.json", "w"))'
each() { for i in 1 2 3; do [ -n "$(outgoing "Approval needed: linkedin: comment on the post: Comment number $i. ")" ] || return 1; done; }
wait_for 90 each && [ "$(sx sh -c "grep -l 'Comment number' /var/spool/mailhub/send/*.json | wc -l")" = 3 ] \
  && logged "approval request #00000000aa: asked again, one message for each thing" \
  && ok "three comments: three requests, one each (and an old request for several is split)" || bad "many: $(tail -5 "$T/hub/rules/sg.log")"
deliver "Re: Approval needed [mailhub #00000000aa]" "Boss <boss@example.com>" "no"
wait_for 150 logged "#00000000aa: boss@example.com answered: 1, linkedin: comment on the post: discarded; 2," \
  && ok "(an answer to the old request still counts)" || bad "old: $(tail -3 "$T/hub/rules/sg.log")"
sx sh -c "rm -f /var/spool/mailhub/drafts/sg-many-*"

# 9: LinkedIn's mail about people is told to the alert addresses
alert() { sx sh -c "grep -l -- '\"subject\": \"LinkedIn $1' /var/spool/mailhub/send/*.json 2>/dev/null | head -1"; }
has_alert() { [ -n "$(alert "$1")" ]; }
L="List-Unsubscribe: <https://www.linkedin.com/u>"
deliver "I want to connect" "Jean Test <invitations@linkedin.com>" "Hi Sim, join my network https://www.linkedin.com/comm/secret-login" "$L"
deliver "Ed accepted your invitation, explore their network" "Ed Test via LinkedIn <invitations@linkedin.com>" "Hello" "$L"
deliver "Ann just messaged you" "Ann Test via LinkedIn <messaging-digest-noreply@linkedin.com>" "Ann wrote" "$L"
deliver "Kevin just messaged you" "Kevin Boss via LinkedIn <messaging-digest-noreply@linkedin.com>" "Kevin wrote" "$L"
deliver "Vic invited you to follow them" "LinkedIn <invitations@linkedin.com>" "Vic" "$L"
deliver "Zed wants to connect" "Zed <invitations@linkedin.com.evil.example>" "Zed" "$L"
deliver "You have 2 new invitations" "LinkedIn <notifications-noreply@linkedin.com>" "View" "$L"
wait_for 90 has_alert "connection request: You have 2 new invitations"
has_alert "connection request: Jean Test: I want to connect" && has_alert "invitation accepted: Ed Test: " \
  && has_alert "message: Ann Test: " && has_alert "connection request: You have 2 new" \
  && ok "LinkedIn: a request, an accepted invitation, a message and new invitations are told" \
  || bad "alerts: $(sx ls /var/spool/mailhub/send) $(tail -5 "$T/hub/rules/sg.log")"
[ "$(sx sh -c "grep -l '\"kind\": \"alert\"' /var/spool/mailhub/send/*.json | wc -l")" = 4 ] \
  && ok "(not the owner's message, an invitation to follow, or a look-alike domain)" || bad "wrong alerts: $(sx sh -c 'grep -h subject /var/spool/mailhub/send/*alert*')"
a=$(sx cat "$(alert 'connection request: Jean')")
printf '%s' "$a" | grep -q 'join my network' && ! printf '%s' "$a" | grep -q secret-login \
  && ok "(with LinkedIn's words, without its sign-in links)" || bad "alert body: $a"
logged "'I want to connect': Everything to the agent" && ok "(and the filters still take the message)" || bad "not filtered"

[ $fail = 0 ] && echo "ALL PASS" || { echo "SOME FAILED"; podman logs $P-store 2>&1 | grep -i -e approv -e rules | tail -10; podman logs $P-desktop 2>&1 | grep agent | tail -10; }
exit $fail
