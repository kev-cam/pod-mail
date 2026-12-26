#!/bin/bash
# The Thunderbird filters on the hub (store/mailhub_rules.py). First without
# containers: Thunderbird's file format (quoted values, regular expressions
# with commas and parentheses), its conditions and FiltaQuilla's, and the
# order of actions. Then in a store container: mail delivered over LMTP is
# filtered by the user's SITE/rules/USER.dat at once (moved, copied, flagged,
# marked as junk), the CLI's check and test, and mail that was there before
# the filters is left alone. KEEP=1 leaves the container running.
HERE=$(cd "$(dirname "$0")/.." && pwd)
P=mhr
KEEP=${KEEP:-0}
T=$(mktemp -d); chmod 755 "$T"
cleanup() { podman rm -f -v -t 2 $P-store >/dev/null 2>&1; rm -rf "$T"; }

# rules as Thunderbird writes them (FiltaQuilla's included); made up for the test
cat > "$T/rules.dat" <<'RULES'
version="9"
logging="no"
name="disabled one"
enabled="no"
type="17"
action="Move to folder"
actionValue="imap://kc@mail.example.com/Never"
condition="ALL"
name="Lists"
enabled="yes"
type="17"
action="Move to folder"
actionValue="imap://kc@mail.example.com/Lists/Dev%20Team"
action="Mark read"
condition="OR (to,contains,dev@lists.example.org) OR (subject,contains,[dev])"
name="Junk by regex"
enabled="yes"
type="17"
action="JunkScore"
actionValue="100"
action="Move to folder"
actionValue="imap://kc@mail.example.com/zzz-trash/filtered"
condition="OR (filtaquilla@mesquilla.com#headerRegex,matches,\"sender:/(cheap|free)\s*(pills|watches),?/i\") OR (filtaquilla@mesquilla.com#subjectRegex,matches,/^win\s+big/i)"
name="Boss copy"
enabled="yes"
type="17"
action="Copy to folder"
actionValue="imap://kc@mail.example.com/Boss"
action="Mark flagged"
condition="AND (from,is,boss@example.com) AND (subject,doesn't contain,newsletter)"
name="Stop here"
enabled="yes"
type="17"
action="Stop execution"
condition="AND (\"X-Stop\",contains,yes)"
name="Big"
enabled="yes"
type="17"
action="AddTag"
actionValue="$label1"
condition="AND (size,is greater than,50)"
name="Manual only"
enabled="yes"
type="16"
action="Move to folder"
actionValue="imap://kc@mail.example.com/Manual"
condition="ALL"
name="Address book"
enabled="yes"
type="17"
action="JunkScore"
actionValue="0"
condition="AND (cardbook#searchFrom,is in ab,allAddressBooks)"
name="Run a script"
enabled="yes"
type="17"
action="Custom"
customId="filtaquilla@mesquilla.com#javascriptAction"
actionValue="alert(1)"
condition="AND (subject,is,never sent)"
RULES

python3 - "$HERE/store/mailhub_rules.py" "$T/rules.dat" <<'PY'
import importlib.util, sys
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("r", sys.argv[1]); R = importlib.util.module_from_spec(spec); spec.loader.exec_module(R)
fail = 0
def ok(c, what):
    global fail
    print(("PASS  " if c else "FAIL  ") + what); fail += not c
fs = R.parse_filters(open(sys.argv[2]).read())
by = {f.name: f for f in fs}
ok(len(fs) == 9 and not by["disabled one"].enabled and by["disabled one"].match_all, "nine filters read, enabled flags kept")
j = by["Junk by regex"].terms
ok(j[0].attrib == "filtaquilla@mesquilla.com#headerRegex" and j[0].value == "sender:/(cheap|free)\\s*(pills|watches),?/i"
   and not j[0].is_and and j[1].value == "/^win\\s+big/i", f"a quoted value with a comma and parentheses ({j[0].value!r})")
ok(by["Stop here"].terms[0].attrib == '"X-Stop"', "a custom header condition")
ok(any("never matches" in p for p in by["Address book"].problems)
   and any("does not run here" in p for p in by["Run a script"].problems), "what cannot run here is reported")
def m(hdrs, body="hello\r\n", flags=()):
    return R.Message(("\r\n".join(hdrs) + "\r\n\r\n" + body).encode(), flags)
def plan(*a, **k):
    return R.plan(fs, m(*a, **k))
p = plan(["From: A <a@x.com>", "To: Dev <dev@lists.example.org>", "Subject: hi"])
ok(p.hits == ["Lists"] and p.move == "Lists/Dev Team" and "\\Seen" in p.add,
   f"to contains: moved (folder URI decoded), marked read, filtering ends ({p.hits} {p.describe()})")
p = plan(["From: Cheap Pills <x@spam.example>", "Subject: hi"])
ok(p.hits == ["Junk by regex"] and "$Junk" in p.add and p.move == "zzz-trash/filtered", "FiltaQuilla headerRegex on the sender")
p = plan(["From: a@x.com", "Subject: Re: WIN big now"])
ok(p.hits == ["Junk by regex"], "subjectRegex: case-insensitive by default, Re: taken off")
p = plan(["From: The Boss <BOSS@example.com>", "Subject: plans"])
ok(p.hits == ["Boss copy"] and p.copies == [("Boss", False)] and "\\Flagged" in p.add and p.move is None,
   "from is: address matched without case; copy and flag, the message stays")
ok(plan(["From: boss@example.com", "Subject: the newsletter"]).hits == [], "AND with doesn't contain")
p = plan(["From: boss@example.com", "Subject: plans", "X-Stop: yes"], body="x" * 60000)
ok(p.hits == ["Boss copy", "Stop here"] and "$label1" not in p.add, "Stop execution ends the filtering")
p = plan(["From: a@x.com", "Subject: big"], body="x" * 60000)
ok(p.hits == ["Big"] and "$label1" in p.add, "size in KB")
ok(plan(["From: a@x.com", "Subject: anything"]).hits == [], "manual-only and disabled filters do not run on new mail")
msg = m(["From: boss@example.com", "Subject: plans", "X-Stop: yes"], body="x" * 60000)
p = R.plan(fs, msg, done={by["Boss copy"].key})
ok(p.hits == ["Stop here"] and p.passed == ["Boss copy"] and not p.copies and "\\Flagged" not in p.add,
   "a filter that acted before is passed by when the filters run again")
p = R.plan(fs, m(["From: Cheap Pills <x@spam.example>", "Subject: big"], body="x" * 60000), done={by["Junk by regex"].key})
ok(p.hits == [] and p.passed == ["Junk by regex"], "(and still ends the filtering where it moved the message)")
import copy
f2 = copy.deepcopy(by["Boss copy"]); f2.actions[0][1] = "imap://kc@mail.example.com/Elsewhere"
ok(f2.key != by["Boss copy"].key and R.Filter("Boss copy").key != by["Boss copy"].key, "a filter given other actions counts as new")
ok(R.address_op("doesn't contain", [("A", "a@x.com"), ("B", "b@y.com")], "y.com") is False
   and R.address_op("doesn't contain", [("A", "a@x.com")], "y.com") is True, "a negative address test holds only for all")
print("ALL PASS" if not fail else "SOME FAILED")
sys.exit(fail)
PY
fail=$?

ok()  { echo "PASS  $*"; }
bad() { echo "FAIL  $*"; fail=1; }
echo "== store"
podman build -q -t localhost/mailhub-store:dev "$HERE/store" >/dev/null || exit 1
podman rm -f -v -t 2 $P-store >/dev/null 2>&1
[ "$KEEP" = 1 ] || trap cleanup EXIT
mkdir -p "$T/hub/rules"
printf 'kc:{PLAIN}%s:5000:5000::/srv/mail/kc::\n' "$(head -c 12 /dev/urandom | base64)" > "$T/hub/users"
printf 'other:{PLAIN}%s:5000:5000::/srv/mail/other::\n' "$(head -c 12 /dev/urandom | base64)" >> "$T/hub/users"
podman run -d --name $P-store -e MAILHUB_RULES_RERUN=3 -v "$T/hub:/etc/mailhub:z" localhost/mailhub-store:dev >/dev/null
deliver() { # subject from [extra header]
  podman exec -i $P-store python3 -c '
import smtplib, sys
s, f, x = sys.argv[1], sys.argv[2], sys.argv[3]
msg = f"From: {f}\r\nTo: kc@example.com\r\nSubject: {s}\r\nMessage-ID: <{abs(hash(s))}@t>\r\n" + (x + "\r\n" if x else "") + "\r\nbody\r\n"
with smtplib.LMTP("127.0.0.1", 24) as c:
    c.sendmail("a@x.com", ["kc"], msg)' "$1" "$2" "${3:-}"
}
wait_for() { local end=$(( $(date +%s) + $1 )); shift
  while [ "$(date +%s)" -le $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
up() { podman exec $P-store doveadm mailbox status -u kc messages INBOX; }
wait_for 30 up || { bad "store did not start"; podman logs $P-store | tail; exit 1; }
deliver "before the filters" "Cheap Pills <x@spam.example>"
sleep 4
# the filters arrive (as the admin UI writes them)
python3 - "$T/hub/rules/kc.dat" <<'PY'
import sys
open(sys.argv[1], "w").write('''version="9"
logging="no"
name="Lists"
enabled="yes"
type="17"
action="Move to folder"
actionValue="imap://kc@mail.example.com/Lists/Dev%20Team"
action="Mark read"
condition="OR (to,contains,dev@lists.example.org) OR (subject,contains,[dev])"
name="Junk by regex"
enabled="yes"
type="17"
action="JunkScore"
actionValue="100"
action="Move to folder"
actionValue="imap://kc@mail.example.com/zzz-trash/filtered"
condition="OR (filtaquilla@mesquilla.com#headerRegex,matches,\\"sender:/(cheap|free)\\s*(pills|watches),?/i\\")"
name="Boss copy"
enabled="yes"
type="17"
action="Copy to folder"
actionValue="imap://kc@mail.example.com/Boss"
action="Mark flagged"
condition="AND (from,is,boss@example.com)"
''')
PY
sleep 3
deliver "[dev] build broke" "a@x.com"
deliver "buy now" "Cheap Pills <x@spam.example>"
deliver "plans" "The Boss <boss@example.com>"
deliver "nothing special" "a@x.com"
n() { podman exec $P-store doveadm search -u kc mailbox "$1" "${@:2}" 2>/dev/null | wc -l; }
done_() { [ "$(n 'Lists/Dev Team' all)" = 1 ] && [ "$(n zzz-trash/filtered all)" = 1 ] && [ "$(n Boss all)" = 1 ]; }
wait_for 20 done_ && ok "new mail is filtered at once: moved, copied" \
  || bad "filtering: $(podman exec $P-store doveadm mailbox list -u kc | tr '\n' ' ') $(podman logs $P-store 2>&1 | grep rules | tail -5)"
[ "$(n 'Lists/Dev Team' SEEN)" = 1 ] && [ "$(n zzz-trash/filtered KEYWORD '$Junk')" = 1 ] \
  && [ "$(n INBOX FLAGGED subject plans)" = 1 ] && ok "marked read, as junk, flagged" || bad "flags"
[ "$(n INBOX all)" = 3 ] && [ "$(n INBOX subject 'before the filters')" = 1 ] \
  && ok "INBOX keeps the boss's message, the unfiltered one and the mail from before the filters" \
  || bad "INBOX: $(podman exec $P-store doveadm fetch -u kc 'uid hdr.subject' mailbox INBOX all | tr '\n' ' ')"
grep -q "Junk by regex -> flags" "$T/hub/rules/kc.log" 2>/dev/null && ok "the user's rules log says what was done" \
  || bad "log: $(cat "$T/hub/rules/kc.log" 2>&1)"
out=$(podman exec $P-store mailhub-rules test kc INBOX)
echo "$out" | grep -q "before the filters.*Junk by regex -> flags" && echo "$out" | grep -q "3 messages" \
  && [ "$(n INBOX all)" = 3 ] && ok "mailhub-rules test: what the filters would do, nothing changed" || bad "test: $out"
out=$(podman exec $P-store mailhub-rules check /etc/mailhub/rules/kc.dat)
echo "$out" | grep -q "3 filters, 3 enabled" && ok "mailhub-rules check" || bad "check: $out"
podman exec $P-store mailhub-rules apply kc INBOX >/dev/null
[ "$(n INBOX all)" = 2 ] && [ "$(n zzz-trash/filtered all)" = 2 ] && ok "mailhub-rules apply files the mail that was there" || bad "apply"
podman exec $P-store test ! -e /srv/mail/other && ok "a user without filters is not touched (no mailbox made)" \
  || bad "the engine touched a user without filters"

# the filters run again (every 3 s here) on unread and To Do mail in the INBOX
sleep 7
[ "$(n Boss all)" = 2 ] && [ "$(n INBOX all)" = 2 ] && ok "running again, a filter does not act twice on a message (no second copy)" \
  || bad "again: Boss $(n Boss all), INBOX $(n INBOX all); $(tail -3 "$T/hub/rules/kc.log")"
podman exec $P-store doveadm flags add -u kc '\Seen' mailbox INBOX subject plans
cat >> "$T/hub/rules/kc.dat" <<'RULES'
name="Later"
enabled="yes"
type="17"
action="Move to folder"
actionValue="imap://kc@mail.example.com/Later"
condition="AND (subject,contains,special)"
name="Boss again"
enabled="yes"
type="17"
action="Move to folder"
actionValue="imap://kc@mail.example.com/Boss2"
condition="AND (from,is,boss@example.com)"
RULES
wait_for 15 sh -c "[ \"\$(podman exec $P-store doveadm search -u kc mailbox Later all 2>/dev/null | wc -l)\" = 1 ]" \
  && ok "a filter added later acts on unread mail in the INBOX" || bad "later: $(tail -3 "$T/hub/rules/kc.log")"
sleep 4
[ "$(n INBOX subject plans)" = 1 ] && ok "(but not on mail that was read)" || bad "read mail was filtered again"
podman exec $P-store doveadm flags add -u kc '$label4' mailbox INBOX subject plans
wait_for 15 sh -c "[ \"\$(podman exec $P-store doveadm search -u kc mailbox Boss2 all 2>/dev/null | wc -l)\" = 1 ]" \
  && [ "$(n Boss all)" = 2 ] && ok "or once it is tagged To Do (and the filter that acted on it before does not act again)" \
  || bad "to do: Boss2 $(n Boss2 all), Boss $(n Boss all); $(tail -3 "$T/hub/rules/kc.log")"
grep -q "again: uid .*'plans': Boss again -> move to Boss2" "$T/hub/rules/kc.log" && ok "the log says the filters ran again" \
  || bad "log: $(tail -3 "$T/hub/rules/kc.log")"
[ $fail = 0 ] && echo "ALL PASS" || { echo "SOME FAILED"; podman logs $P-store 2>&1 | grep -i rules | tail -10; }
exit $fail
