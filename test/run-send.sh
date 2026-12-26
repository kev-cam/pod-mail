#!/bin/bash
# Send test: a message put in the hub's send queue (the spool) is sent by
# the desktop's Thunderbird, through the Mail hub sender add-on, from the
# account relayed to the hub user, to a test SMTP server (test/smtpsink.py);
# a copy of each goes in the hub user's Sent folder, once.
# Everything is removed afterwards (KEEP=1 leaves it running).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-send
P=mhs
KEEP=${KEEP:-0}
fail=0
ok()  { echo "PASS  $*"; }
bad() { echo "FAIL  $*"; fail=1; }

cleanup() {
  podman rm -f -v -t 2 $P-desktop $P-sink $P-store >/dev/null 2>&1
  podman volume rm -f $P-home $P-spool >/dev/null 2>&1
  podman network rm -f $NET >/dev/null 2>&1
  [ -n "${T:-}" ] && rm -rf "$T"
}

echo "== build"
podman build -q -t localhost/mailhub-store:dev "$HERE/store" >/dev/null || exit 1
podman build -q -t localhost/mailhub-desktop:dev "$HERE/desktop" >/dev/null || exit 1
cleanup
T=$(mktemp -d); chmod 755 "$T"
[ "$KEEP" = 1 ] || trap cleanup EXIT
mkdir -p "$T/keys" "$T/setup" "$T/relay" "$T/sink" "$T/hub/rules"; chmod 777 "$T/sink"; : > "$T/keys/authorized_keys"
printf 'simguru:{PLAIN}%s:5000:5000::/srv/mail/simguru::\n' "$(head -c 12 /dev/urandom | base64 | tr -d '/+=')" > "$T/hub/users"
chmod 644 "$T/hub/users"

podman network create $NET >/dev/null
podman run -d --name $P-sink --network $NET --network-alias sink -v "$T/sink:/out:z" \
  -v "$HERE/test/smtpsink.py:/sink.py:ro,z" --entrypoint python3 localhost/mailhub-store:dev /sink.py /out 2525 >/dev/null

podman run -d --name $P-store --network $NET --network-alias store -v "$T/hub:/etc/mailhub:z" \
  -v $P-spool:/var/spool/mailhub localhost/mailhub-store:dev >/dev/null
podman run -d --name $P-desktop --network $NET -v "$T/keys:/etc/mailhub-ssh:ro,z" -v "$T/setup:/etc/mailhub-setup:ro,z" \
  -v "$T/relay:/etc/mailhub-relay:ro,z" -v $P-home:/home/tb -v $P-spool:/var/spool/mailhub \
  localhost/mailhub-desktop:dev >/dev/null

wait_for() { # timeout cmd...
  local end=$(( $(date +%s) + $1 )); shift
  while [ "$(date +%s)" -le $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 1; done; return 1
}
dx() { podman exec -i $P-desktop "$@"; }

# Thunderbird makes its profile at the first start, and the desktop gives it
# the store's users' "Hub filters" accounts; then (held, as the relay does it)
# it is given one account more, whose mail goes out through the sink. Its
# numbers are its own (account9, server9, id8, id9, smtp9), and it is added
# to the accounts there, so the desktop's own are left alone.
profile() { dx sh -c 'ls -d /home/tb/.thunderbird/*.default-default | head -1'; }
wait_for 60 dx sh -c 'ls /home/tb/.thunderbird/*.default-default/prefs.js' || bad "Thunderbird made no profile"
PROF=$(profile)
wait_for 90 dx grep -q mailhub_filters $PROF/prefs.js || bad "the Hub filters account was not added"
wait_for 30 dx sh -c '! test -e /run/user/1000/mailhub-tb-hold'
# held, Thunderbird is stopped until it has stayed stopped a while (one starting as the hold was
# made would otherwise run on, with the profile as it was)
dx sh -c 'install -o tb -m 600 /dev/null /run/user/1000/mailhub-tb-hold; quiet=0; n=0
  while [ $quiet -lt 4 ] && [ $n -lt 60 ]; do
    if pgrep -u tb -f "^/usr/lib/thunderbird/thunderbird" >/dev/null; then
      quiet=0; pkill -u tb -f "^/usr/lib/thunderbird/thunderbird"; [ $n -gt 5 ] && pkill -9 -u tb -f "^/usr/lib/thunderbird/thunderbird"
    else quiet=$((quiet + 1)); fi
    sleep 1; n=$((n + 1))
  done; true'
ACCTS=$(dx sed -n 's/^user_pref("mail.accountmanager.accounts", "\(.*\)");$/\1/p' $PROF/prefs.js | tail -1)
dx sh -c "cat >> $PROF/prefs.js" <<PREFS
user_pref("mail.accountmanager.accounts", "account9${ACCTS:+,$ACCTS}");
user_pref("mail.accountmanager.defaultaccount", "account9");
user_pref("mail.account.account9.server", "server9");
user_pref("mail.server.server9.type", "pop3");
user_pref("mail.server.server9.hostname", "sink");
user_pref("mail.server.server9.port", 1110);
user_pref("mail.server.server9.userName", "me");
user_pref("mail.server.server9.name", "me@example.org");
user_pref("mail.server.server9.login_at_startup", false);
user_pref("mail.server.server9.check_new_mail", false);
user_pref("mail.server.server9.directory-rel", "[ProfD]Mail/sink");
user_pref("mail.identity.id9.useremail", "me@example.org");
user_pref("mail.identity.id9.fullName", "Test Me");
user_pref("mail.identity.id9.smtpServer", "smtp9");
user_pref("mail.identity.id9.valid", true);
user_pref("mail.identity.id8.useremail", "other@example.org");
user_pref("mail.identity.id8.smtpServer", "smtp9");
user_pref("mail.identity.id8.valid", true);
user_pref("mail.account.account9.identities", "id9,id8");
user_pref("mail.smtpservers", "smtp9");
user_pref("mail.smtp.defaultserver", "smtp9");
user_pref("mail.smtpserver.smtp9.hostname", "sink");
user_pref("mail.smtpserver.smtp9.port", 2525);
user_pref("mail.smtpserver.smtp9.authMethod", 1);
user_pref("mail.smtpserver.smtp9.try_ssl", 0);
user_pref("mail.smtpserver.smtp9.type", "smtp");
user_pref("mail.smtpserver.smtp9.username", "");
user_pref("mail.shell.checkDefaultClient", false);
user_pref("mail.provider.enabled", false);
user_pref("mailnews.start_page.enabled", false);
user_pref("mail.rights.version", 1);
PREFS
printf '{"watch":[{"profile":"%s","server":"server9","label":"me","dir":"%s/Mail/sink","deliver":"simguru"}]}\n' \
  "$(basename "$PROF")" "$PROF" | dx sh -c 'cat > /home/tb/.mailhub-watch.json; chown tb /home/tb/.mailhub-watch.json'
dx rm -f /run/user/1000/mailhub-tb-hold
polled() { dx python3 -c 'import json,sys; sys.exit(0 if json.load(open("/var/spool/mailhub/status/tbsend.json")).get("addon_polled") else 1)'; }
wait_for 90 polled && ok "the Mail hub sender add-on is loaded and asks for work" \
  || bad "add-on not polling: $(dx cat /var/spool/mailhub/status/tbsend.json 2>&1) $(dx ls /home/tb/.thunderbird/sendtest.default/extensions 2>&1) $(podman logs $P-desktop 2>&1 | tail -5)"
dx grep -q 'user_pref("xpinstall.signatures.required", false)' $PROF/user.js && ok "the profile's user.js allows the add-on" || bad "user.js"

code=$(dx python3 -c 'import urllib.request
try: print(urllib.request.urlopen("http://127.0.0.1:8095/next").status)
except Exception as e: print(getattr(e,"code",e))')
[ "$code" = 403 ] && ok "the queue refuses requests that do not come from the add-on" || bad "queue without the header: $code"

job() { # name json
  dx sh -c "cat > /var/spool/mailhub/send/$1.tmp && mv /var/spool/mailhub/send/$1.tmp /var/spool/mailhub/send/$1.json"
}
echo '{"id":"t1","user":"simguru","to":["friend@example.com"],"subject":"Hello from the hub","body":"Line one\nLine two\n"}' | job t1
sent() { dx test -f /var/spool/mailhub/send/sent/$1.json; }
wait_for 60 sent t1 && ok "a queued message is reported sent" \
  || bad "not sent: $(dx sh -c 'ls -R /var/spool/mailhub/send; cat /var/spool/mailhub/send/failed/*.json' 2>&1)"
m=$T/sink/1.eml
if [ -f "$m" ] && grep -qi '^To: friend@example.com' "$m" && grep -q '^Subject: Hello from the hub' "$m" \
   && grep -q '^From: Test Me <me@example.org>' "$m" && grep -q 'Line two' "$m"; then
  ok "Thunderbird sent it, from the relayed account's identity"
else
  bad "message at the sink: $(cat "$m" 2>&1 | head -20)"
fi
grep -qx 'friend@example.com\|<friend@example.com>' <(sed -n 2p "$T/sink/1.env") && ok "to the right recipient" || bad "envelope: $(cat "$T/sink/1.env" 2>&1)"

sx() { podman exec -i $P-store "$@"; }
sentbox() { sx doveadm fetch -u simguru "hdr" mailbox Sent 2>/dev/null; }
copy_there() { sentbox | grep -q '^Subject: Hello from the hub'; }
wait_for 30 copy_there && ok "a copy is in the hub user's Sent folder" || bad "Sent: $(sentbox | head -20) $(dx cat /var/spool/mailhub/send/sent/t1.json 2>&1)"
h=$(sentbox)
mid=$(grep -i '^Message-ID:' "$m" | head -1 | tr -d '\r' | cut -d' ' -f2)
echo "$h" | grep -q '^From: Test Me <me@example.org>' && echo "$h" | grep -q '^To: friend@example.com' \
  && [ -n "$mid" ] && echo "$h" | grep -qF "Message-ID: $mid" \
  && ok "(from the identity it went out from, with the Message-ID it went out with)" || bad "copy: $h / sent $mid"
[ "$(sx doveadm search -u simguru mailbox INBOX ALL | wc -l)" = 0 ] && ok "(and nothing in the INBOX, where the filters would see it)" \
  || bad "INBOX: $(sx doveadm search -u simguru mailbox INBOX ALL)"
# the relay has delivered Thunderbird's own copy of a message already: no second one
dx runuser -u tb -- python3 -c '
import importlib.machinery, sqlite3, sys
db = sqlite3.connect("/home/tb/.mailhub-tbwatch.db")
db.execute("CREATE TABLE IF NOT EXISTS done (user TEXT, folder TEXT, key TEXT, PRIMARY KEY (user, folder, key))")
db.execute("INSERT OR IGNORE INTO done VALUES (?,?,?)", ("simguru", "Sent", "id:<relayed@example.org>"))
db.commit()
t = importlib.machinery.SourceFileLoader("tbsend", "/usr/local/bin/mailhub-tbsend").load_module()
job = {"id": "r1", "user": "simguru", "to": ["x@example.com"], "subject": "Relayed already", "body": "b"}
print(t.file_in_sent(job, {"headerMessageId": "relayed@example.org"}))' > "$T/r1.out" 2>&1
grep -qx None "$T/r1.out" && ! sentbox | grep -q 'Relayed already' && ok "a message the relay brought to Sent already is not put there twice" \
  || bad "relayed: $(cat "$T/r1.out") $(sentbox | grep Subject)"

echo '{"id":"t2","user":"simguru","from":"other@example.org","to":["x@example.com"],"subject":"Second","body":"b"}' | job t2
wait_for 60 sent t2 && grep -q '^From: other@example.org' "$T/sink/2.eml" 2>/dev/null \
  && ok "\"from\" picks the account's identity with that address" || bad "from identity: $(cat "$T/sink/2.eml" 2>&1 | head -5)"
wait_for 30 sh -c "podman exec $P-store doveadm fetch -u simguru hdr mailbox Sent | grep -q '^Subject: Second'" \
  && [ "$(sx doveadm search -u simguru mailbox Sent ALL | wc -l)" = 2 ] && sentbox | grep -q '^From: other@example.org' \
  && ok "(its copy in Sent too, from that address: two there now)" || bad "Sent: $(sentbox | grep -e Subject -e From)"

echo '{"id":"t3","user":"nobody","to":["x@example.com"],"subject":"Nope","body":"b"}' | job t3
failed() { dx test -f /var/spool/mailhub/send/failed/$1.json; }
wait_for 30 failed t3 && dx grep -q 'no Thunderbird account is relayed' /var/spool/mailhub/send/failed/t3.json \
  && ok "a message for a user with no relayed account fails, with the reason" || bad "t3: $(dx ls -R /var/spool/mailhub/send 2>&1)"
[ ! -f "$T/sink/3.eml" ] && ok "and nothing more was sent" || bad "an extra message was sent"
dx python3 -c 'import json,sys; s=json.load(open("/var/spool/mailhub/status/tbsend.json")); sys.exit(0 if s["sent"]==2 and s["failed"]==1 else 1)' \
  && ok "the status counts 2 sent, 1 failed" || bad "status: $(dx cat /var/spool/mailhub/status/tbsend.json)"

[ $fail = 0 ] && echo "ALL PASS" || { echo "SOME FAILED"; podman logs $P-desktop 2>&1 | tail -15; }
exit $fail
