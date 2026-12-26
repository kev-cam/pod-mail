#!/bin/bash
# Job mail: a store, the desktop (its mailhub-agent with test/fakeclaude.py
# standing in for Claude Code) and the admin service. A filter hands mail sent
# to jobs@ to the agent with both Agent and Agent-sort; one before it moves
# mail older than 90 days that was never read, answered or flagged to Trash.
# With Track job offers, a recruiter's offer with no rate or job id gets a
# reply asking for them (from the address it was sent to), the same job from
# another agency is known as the same job, an offer with them given is left
# for the owner (tagged), a job that needs relocating goes to Trash, and a job
# alert (bulk mail, never answered) is sorted. The admin UI lists the jobs.
# Everything is removed afterwards (KEEP=1 leaves it running).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-jobs
P=mhj
KEEP=${KEEP:-0}
fail=0
ok()  { echo "PASS  $*"; }
bad() { echo "FAIL  $*"; fail=1; }

cleanup() {
  podman rm -f -v -t 2 $P-desktop $P-admin $P-store >/dev/null 2>&1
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
cp "$HERE/test/fakeclaude.py" "$T/fake/claude"; chmod 755 "$T/fake/claude"; touch "$T/fake/signed-in"
export PW=$(head -c 12 /dev/urandom | base64 | tr -d '/+=')
printf 'kc:{PLAIN}%s:5000:5000::/srv/mail/kc::\n' "$PW" > "$T/hub/users"
printf 'admins = ["kc"]\nstore_host = "%s-store"\n' $P > "$T/hub/admin.toml"
cat > "$T/hub/rules/kc.dat" <<'EOF'
version="9"
logging="no"
name="Old, not acted on: Trash"
enabled="yes"
type="17"
action="Move to folder"
actionValue="imap://kc@store/Trash"
condition="AND (age in days,is greater than,90) AND (status,isn't,read) AND (status,isn't,replied) AND (status,isn't,flagged)"
name="Jobs: agent"
enabled="yes"
type="17"
action="AddTag"
actionValue="agent"
action="AddTag"
actionValue="agent-sort"
condition="AND (to or cc,contains,jobs@example.com)"
EOF
cat > "$T/hub/agent/kc.json" <<'EOF'
{"enabled": true, "instructions": "Ask recruiters for the rate, end client and job id. Sign as Kevin.",
 "addresses": ["kc@example.com", "jobs@example.com"], "hourly_limit": 20, "model": "opus", "jobs": true}
EOF
chmod 644 "$T/hub/users" "$T/hub/admin.toml"

echo "== start"
podman network create $NET >/dev/null
podman run -d --name $P-store --network $NET --network-alias store -e MAILHUB_RULES_RERUN=3 -v "$T/hub:/etc/mailhub:z" \
  -v $P-spool:/var/spool/mailhub localhost/mailhub-store:dev >/dev/null
podman run -d --name $P-desktop --network $NET -v "$T/keys:/etc/mailhub-ssh:ro,z" -v "$T/setup:/etc/mailhub-setup:ro,z" \
  -v "$T/relay:/etc/mailhub-relay:ro,z" -v $P-home:/home/tb -v $P-spool:/var/spool/mailhub -v "$T/fake:/fake:z" \
  -e MAILHUB_CLAUDE=/fake/claude -e MAILHUB_AGENT_RETRY=1 localhost/mailhub-desktop:dev >/dev/null
podman run -d --name $P-admin --network $NET -v "$T/hub:/etc/mailhub:z" -v $P-spool:/var/spool/mailhub \
  -p 127.0.0.1:10182:8080 localhost/mailhub-store:dev admin >/dev/null

wait_for() { local end=$(( $(date +%s) + $1 )); shift
  while [ "$(date +%s)" -le $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
sx() { podman exec -i $P-store "$@"; }
n=0
deliver() { # subject from date body [extra header]
  n=$((n + 1))
  sx python3 -c '
import smtplib, sys
s, f, d, b, x, n = sys.argv[1:7]
msg = (f"From: {f}\r\nTo: Kevin <jobs@example.com>\r\nSubject: {s}\r\nMessage-ID: <j{n}@test>\r\nDate: {d}\r\n"
       + (x + "\r\n" if x else "") + f"MIME-Version: 1.0\r\nContent-Type: text/plain\r\n\r\n{b}\r\n")
with smtplib.LMTP("127.0.0.1", 24) as c:
    c.sendmail("a@x.com", ["kc"], msg)' "$1" "$2" "$3" "$4" "${5:-}" $n
}
up() { sx doveadm mailbox status -u kc messages INBOX; }
wait_for 30 up || { bad "store did not start"; podman logs $P-store | tail; exit 1; }
wait_for 30 sx grep -q '"signed_in": true' /var/spool/mailhub/status/agent.json
# mail there before the filters first run counts as done for them: deliver once they run
wait_for 30 sh -c "podman logs $P-store 2>&1 | grep -q 'kc: 2 filters for incoming mail'"
sleep 2
NOW=$(date -R)
logged() { grep -q -- "$1" "$T/hub/rules/kc.log" 2>/dev/null; }
in_box() { # mailbox message-id
  [ -n "$(sx doveadm search -u kc mailbox "$1" header Message-ID "$2")" ]; }
sent() { sx sh -c "cat /var/spool/mailhub/send/*.json /var/spool/mailhub/send/*/*.json 2>/dev/null" | grep -q -- "$1"; }
reg() { python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))))' "$T/hub/agent/kc.jobs.json" 2>/dev/null; }

# 1: old and never read: Trash, and the agent is not asked
deliver "Job: Verification Lead at Somewhere" "Old Agency <old@agency-old.test>" "Mon, 05 Jan 2026 10:00:00 +0000" "Old offer."
wait_for 90 in_box Trash "<j1@test>" && ok "mail older than 90 days, not read, answered or flagged, goes to Trash" \
  || bad "old: $(cat "$T/hub/rules/kc.log" 2>&1 | tail -3)"
! logged "Somewhere.*agent" && ok "(the agent is not asked about it)" || bad "the agent was asked about old mail"

# 2: an offer with no rate or job id: a reply asking for them, from jobs@
deliver "Job: Senior DV Engineer at Santa Clara" "Ann Recruit <ann@agency-a.test>" "$NOW" "Great role, call me."
wait_for 60 sent "end client" && ok "a recruiter's offer without rate or job id gets a reply asking for them" \
  || bad "reply: $(tail -3 "$T/hub/rules/kc.log")"
sent '"from": "jobs@example.com"' && ok "(sent from the address the recruiter wrote to)" \
  || bad "from: $(sx sh -c 'cat /var/spool/mailhub/send/*.json /var/spool/mailhub/send/*/*.json 2>/dev/null')"
wait_for 20 logged "job J1: new; missing: rate, job id, end client" && ok "the job is recorded as J1, with what is missing" \
  || bad "register: $(tail -3 "$T/hub/rules/kc.log") $(reg)"

# 3: the same job from another agency
deliver "Job: Senior DV Engineer at Santa Clara" "Bob Hunter <bob@agency-b.test>" "$NOW" "Urgent!!"
wait_for 60 logged "job J1 again (2 offers of it)" && ok "the same job from another agency is known as J1" \
  || bad "same: $(tail -3 "$T/hub/rules/kc.log") $(reg)"
grep -q '"id": "J1"' "$T/fake/last-prompt" && ok "(Claude was shown the register)" || bad "no register in the prompt"
sent "Another agency sent this job already" && ok "(and its reply says so)" || bad "second reply"

# 4: rate, job id and client given: no reply, tagged for the owner
deliver "Job: Analog Verification at Santa Clara" "Cy Direct <cy@agency-c.test>" "$NOW" $'Rate: $120/h C2C\nJob ID: EXC-4471\nClient: Example Chips'
wait_for 60 logged "job J2: new; rate, job id and end client given" && ok "a full offer is recorded with nothing missing" \
  || bad "full: $(tail -3 "$T/hub/rules/kc.log")"
sx doveadm fetch -u kc flags mailbox INBOX header Message-ID "<j4@test>" | grep -q job-serious \
  && ok "(not answered, tagged job-serious for the owner)" || bad "tag: $(sx doveadm fetch -u kc flags mailbox INBOX all)"
! sent "EXC-4471\|Analog Verification" && ok "(no reply to it)" || bad "a full offer was answered"

# 5: relocation: Trash
deliver "Relocate: Staff Engineer in Austin" "Di Move <di@agency-d.test>" "$NOW" "Onsite in Austin, relocation package."
wait_for 60 in_box Trash "<j5@test>" && ok "a job that needs relocating goes to Trash" || bad "relocate: $(tail -3 "$T/hub/rules/kc.log")"

# 6: a job alert (bulk): never answered, but sorted
deliver "12 new jobs for DV Engineer" "Jobs Site <alerts@jobsite.test>" "$NOW" "Many jobs." "List-Unsubscribe: <https://jobsite.test/u>"
wait_for 60 in_box "Jobs/Alerts" "<j6@test>" && ok "a job alert (bulk mail, never answered) is sorted by Claude" \
  || bad "alert: $(tail -3 "$T/hub/rules/kc.log")"
logged "12 new jobs.*asked Claude to sort it (no reply)" && ! sent "12 new jobs" && ok "(as sorting only, no reply)" \
  || bad "alert reply: $(grep '12 new jobs' "$T/hub/rules/kc.log")"

# 7: the admin UI lists the jobs
python3 - <<'PY' && ok "Agent shows Track job offers; Jobs lists J1 with its two agencies and J2 complete" || bad "admin pages"
import http.client, os, re, sys, urllib.parse, time
for _ in range(20):
    try:
        c = http.client.HTTPConnection("127.0.0.1", 10182, timeout=10)
        c.request("POST", "/login", urllib.parse.urlencode({"user": "kc", "password": os.environ["PW"]}),
                  {"Content-Type": "application/x-www-form-urlencoded", "Origin": "http://127.0.0.1:10182"})
        r = c.getresponse(); r.read(); break
    except OSError:
        time.sleep(1)
ck = r.getheader("Set-Cookie").split(";")[0]
def get(p):
    c = http.client.HTTPConnection("127.0.0.1", 10182, timeout=10); c.request("GET", p, headers={"Cookie": ck})
    return c.getresponse().read().decode()
a, j = get("/agent"), get("/agent/jobs?user=kc")
ok = ("name=jobs value=yes checked" in a and 'href="/agent/jobs?user=kc"' in a
      and "Senior DV Engineer" in j and "agency-a.test" in j and "agency-b.test" in j
      and re.search(r"J1</td>.*?<td>2<details>", j, re.S) and "EXC-4471" in j and "rate, id and client given" in j)
if not ok:
    print(a[-1500:], j[-2500:])
sys.exit(0 if ok else 1)
PY

[ $fail = 0 ] && echo "ALL PASS" || { echo "SOME FAILED"; podman logs $P-store 2>&1 | grep -i -e rules -e agent | tail -10; podman logs $P-desktop 2>&1 | grep agent | tail -10; }
exit $fail
