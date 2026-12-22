#!/bin/bash
# Expanding links: a store and a desktop sharing the spool, the desktop's
# browser (Chromium) reading a made-up site (test/fakesite.py) and
# test/fakeclaude.py standing in for Claude Code. Mail a filter tags Expand:
# the site's script reads the linked page and the message is put back with
# the post at the top (the message as sent attached, its flags kept, not
# filtered again); a script that no longer works is rewritten by "Claude",
# tried and kept; a script that uses the network is refused; a page that
# wants a sign-in waits until the browser is signed in. Everything is
# removed afterwards (KEEP=1 leaves it running).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-expand
P=mhx
KEEP=${KEEP:-0}
fail=0
ok()  { echo "PASS  $*"; }
bad() { echo "FAIL  $*"; fail=1; }

cleanup() {
  podman rm -f -t 2 $P-desktop $P-store >/dev/null 2>&1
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
mkdir -p "$T/hub/rules" "$T/keys" "$T/setup" "$T/relay" "$T/fake/sites"
chmod 777 "$T/fake"; : > "$T/keys/authorized_keys"
cp "$HERE/test/fakeclaude.py" "$T/fake/claude"; cp "$HERE/test/fakesite.py" "$T/fake/site.py"
chmod 755 "$T/fake/claude" "$T/fake/site.py"
touch "$T/fake/signed-in"
printf 'sg:{PLAIN}%s:5000:5000::/srv/mail/sg::\n' "$(head -c 12 /dev/urandom | base64)" > "$T/hub/users"
cat > "$T/hub/rules/sg.dat" <<'EOF'
version="9"
logging="no"
name="Social: expand"
enabled="yes"
type="17"
action="AddTag"
actionValue="expand"
condition="AND (from,contains,social.test)"
EOF
cat > "$T/fake/sites/test.json" <<'EOF'
{"label": "Social", "from": "@social\\.test$", "links": "^http://127\\.0\\.0\\.1:8099/post/",
 "signed_out": "/login", "sign_in": "http://127.0.0.1:8099/login", "max_links": 3, "min_text": 40}
EOF
cat > "$T/fake/sites/test.js" <<'EOF'
// the made-up site's first layout
async (ctx) => {
  const post = await waitFor(".v2-post", 5000);
  if (!post) return {title: document.title, author: "", text: "", comments: []};
  return {title: document.title, author: text($(".who", post)), text: text($(".v2-text", post)),
          comments: $$(".cmt", post).map(c => ({author: text($("b", c)), text: text($("p", c))}))};
}
EOF
# what "Claude" answers, in turn: a script for the new layout; then, twice, one that uses the network
python3 - "$T/fake/scripts.jsonl" <<'PY'
import json, sys
good = ('async (ctx) => { const c = await waitFor(".nx-card", 5000);'
        ' return {title: document.title, author: text($(".nx-actor", c)), text: text($(".nx-body", c)), comments: []}; }')
evil = 'async (ctx) => { const r = await fetch("/api/post"); return {text: await r.text()}; }'
with open(sys.argv[1], "w") as f:
    for s, n in ((good, "the post moved to .nx-card"), (evil, "read it from the API"), (evil, "again")):
        f.write(json.dumps({"script": s, "notes": n}) + "\n")
PY
chmod 666 "$T/fake/scripts.jsonl"

echo "== start"
podman network create $NET >/dev/null
podman run -d --name $P-store --network $NET --network-alias store -v "$T/hub:/etc/mailhub:z" \
  -v $P-spool:/var/spool/mailhub localhost/mailhub-store:dev >/dev/null
podman run -d --name $P-desktop --network $NET -v "$T/keys:/etc/mailhub-ssh:ro,z" -v "$T/setup:/etc/mailhub-setup:ro,z" \
  -v "$T/relay:/etc/mailhub-relay:ro,z" -v $P-home:/home/tb -v $P-spool:/var/spool/mailhub -v "$T/fake:/fake:z" \
  -e MAILHUB_CLAUDE=/fake/claude -e MAILHUB_EXPAND_SITES=/fake/sites -e MAILHUB_EXPAND_SIGNED_OUT_RETRY=5 ${MAILHUB_TEST_BROWSER_FLAGS:+-e MAILHUB_BROWSER_FLAGS=$MAILHUB_TEST_BROWSER_FLAGS} \
  localhost/mailhub-desktop:dev >/dev/null
podman exec -d -u tb $P-desktop env FAKE=/fake python3 /fake/site.py

wait_for() { local end=$(( $(date +%s) + $1 )); shift
  while [ "$(date +%s)" -le $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
sx() { podman exec -i $P-store "$@"; }
dx() { podman exec -i $P-desktop "$@"; }
n=0
deliver() { # subject post-number
  n=$((n + 1))
  sx python3 -c '
import smtplib, sys
s, post, n = sys.argv[1:4]
link = f"http://127.0.0.1:8099/post/{post}?trk=mail&n={n}"
msg = (f"From: Social <notifications@social.test>\r\nTo: sg@example.com\r\nSubject: {s}\r\n"
       f"Message-ID: <x{n}@social.test>\r\nDate: Mon, 21 Dec 2026 10:00:00 +0000\r\nMIME-Version: 1.0\r\n"
       f"Content-Type: text/html; charset=utf-8\r\n\r\n"
       f"<p>Someone commented on your post. <a href=\"{link}\">See the post</a> or "
       f"<a href=\"{link}&again=1\">reply</a>. <a href=\"https://example.com/unsubscribe\">Unsubscribe</a></p>\r\n")
with smtplib.LMTP("127.0.0.1", 24) as c:
    c.sendmail("a@x.com", ["sg"], msg)' "$1" "$2" $n
}
up() { sx doveadm mailbox status -u sg messages INBOX; }
wait_for 30 up || { bad "store did not start"; podman logs $P-store | tail; exit 1; }
get() { dx python3 -c 'import sys,urllib.request;print(urllib.request.urlopen(sys.argv[1],timeout=5).read().decode())' "$1"; }
browser() { get http://127.0.0.1:9230/json/version; }
wait_for 60 browser && ok "the desktop's browser is up, its DevTools port inside the desktop" \
  || { bad "browser: $(podman logs $P-desktop 2>&1 | tail -5)"; }
# mailhub-agent reports Claude signed in (the fake), which the expander goes by
wait_for 30 sx grep -q '"signed_in": true' /var/spool/mailhub/status/agent.json
sleep 3
logged() { grep -q -- "$1" "$T/hub/rules/sg.log" 2>/dev/null; }
body_of() { # Message-ID: the expanded copy, its parts decoded
  sx sh -c "doveadm fetch -u sg text mailbox INBOX header X-Mailhub-Expanded '' header Message-ID '$1'" | python3 -c '
import email, email.policy, sys
raw = sys.stdin.buffer.read()
raw = raw[len(b"text:\n"):] if raw.startswith(b"text:\n") else raw
if not raw.strip():
    sys.exit(0)
m = email.message_from_bytes(raw, policy=email.policy.default)
for part in m.walk():
    print("[" + part.get_content_type() + "] " + (part.get_filename() or ""))
    if part.get_content_maintype() == "text":
        print(part.get_content())'; }

# 1: the script works
deliver "Pat commented" 1
has() { body_of "<x$1@social.test>" | grep -q -- "$2"; }
wait_for 60 has 1 "long enough to count" && logged "expand: sg-.*: expanded in INBOX" && ok "the message is expanded" \
  || bad "not expanded: $(cat "$T/hub/rules/sg.log" 2>&1) $(dx cat /var/spool/mailhub/status/expand.json)"
b=$(body_of '<x1@social.test>')
echo "$b" | grep -q "long enough to count" && echo "$b" | grep -q "Nice one, Pat." && echo "$b" | grep -q "Pat Poster" \
  && ok "the post, its author and its comment are at the top" || bad "body: $b"
echo "$b" | grep -q '\[message/rfc822\] original.eml' && echo "$b" | grep -q "Someone commented on your post" \
  && ok "the message as sent is attached" || bad "no original: $b"
[ "$(sx doveadm search -u sg mailbox INBOX header Message-ID '<x1@social.test>' | wc -l)" = 1 ] \
  && ok "the message is replaced, not doubled" || bad "copies: $(sx doveadm search -u sg mailbox INBOX header Message-ID '<x1@social.test>')"
sx doveadm fetch -u sg flags mailbox INBOX header Message-ID '<x1@social.test>' | grep -q expand \
  && ok "its flags (the Expand tag) are kept" || bad "flags: $(sx doveadm fetch -u sg flags mailbox INBOX all)"
[ "$(grep -c "'Pat commented'" "$T/hub/rules/sg.log")" = 1 ] && ok "the filters do not run on the expanded copy" \
  || bad "filtered again: $(cat "$T/hub/rules/sg.log")"
[ "$(echo "$b" | grep -c 'Nice one, Pat.')" -ge 1 ] && ! echo "$b" | grep -q "== .*== " && ok "(one section: the two links are the same page)" || true

# 2: the page changed: Claude's new script is tried and kept
deliver "Quinn posted" 2
wait_for 90 has 2 "(two)" \
  && ok "a script that stopped working is rewritten by Claude, and the message expanded" \
  || bad "rewrite: $(tail -3 "$T/hub/rules/sg.log") $(podman logs $P-desktop 2>&1 | grep expand | tail -5)"
dx grep -q nx-card /home/tb/.mailhub-expand/scripts/test.js && dx grep -q "moved to .nx-card" /home/tb/.mailhub-expand/history.jsonl \
  && ok "the new script is kept, with why it was written" || bad "kept: $(dx ls -R /home/tb/.mailhub-expand)"
cp "$T/fake/last-prompt" "$T/prompt2"; cp "$T/fake/last-args" "$T/args2"
grep -q "nx-body" "$T/prompt2" && grep -q "found too little text" "$T/prompt2" \
  && ok "Claude was shown what went wrong and the page's outline" || bad "prompt: $(head -c 600 "$T/prompt2")"
python3 -c 'import json,sys; a=json.load(open(sys.argv[1])); assert a[a.index("--tools")+1]=="" and "--json-schema" in a' \
  "$T/args2" && ok "Claude Code gets no tools, only the JSON form" || bad "args: $(cat "$T/args2")"

# 3: a script that uses the network is refused
deliver "Zed posted" 3
wait_for 90 logged "not expanded" && [ "$(sx doveadm search -u sg mailbox INBOX header X-Mailhub-Expanded '' header Message-ID '<x3@social.test>' | wc -l)" = 0 ] \
  && ok "a script that uses the network is refused, and the message left as it was" \
  || bad "refused: $(tail -3 "$T/hub/rules/sg.log") $(podman logs $P-desktop 2>&1 | grep expand | tail -5)"
podman logs $P-desktop 2>&1 | grep -q "new script refused: it uses 'fetch(" && ok "(the log says why)" || bad "no refusal logged"
dx grep -q nx-card /home/tb/.mailhub-expand/scripts/test.js && ok "the working script is kept in use" || bad "script replaced"

# 4: the site wants a sign-in: the message waits
deliver "Sam posted" 4
so() { dx grep -q '"test"' /var/spool/mailhub/status/expand.json; }
wait_for 60 so && ok "a page that wants a sign-in: the status says the browser is not signed in" \
  || bad "status: $(dx cat /var/spool/mailhub/status/expand.json)"
get http://127.0.0.1:9230/json/list | grep -q '8099/login' && ok "the sign-in page is opened in the browser" \
  || bad "no sign-in tab"
touch "$T/fake/site-signed-in"
wait_for 90 has 4 "(four)" && ok "once signed in, it is expanded" \
  || bad "signed in: $(tail -3 "$T/hub/rules/sg.log")"
dx grep -q '"signed_out": {}' /var/spool/mailhub/status/expand.json && ok "(and the status is clear)" \
  || bad "status: $(dx cat /var/spool/mailhub/status/expand.json)"

[ $fail = 0 ] && echo "ALL PASS" || { echo "SOME FAILED"; podman logs $P-store 2>&1 | grep -i expand | tail -10; podman logs $P-desktop 2>&1 | grep -i -e expand -e chrom | tail -15; }
exit $fail
