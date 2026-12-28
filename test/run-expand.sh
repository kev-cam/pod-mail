#!/bin/bash
# Expanding links: a store and a desktop sharing the spool, the desktop's
# browser (Chromium) reading a made-up site (test/fakesite.py) and
# test/fakeclaude.py standing in for Claude Code. Mail a filter tags Expand:
# the site's script reads the linked page and the message is put back with
# the post at the top (the message as sent attached, its flags kept, not
# filtered again); a script that no longer works is rewritten by "Claude",
# tried and kept; a script that uses the network is refused; a page that
# wants a sign-in waits until the browser is signed in. Mail tagged Expand
# and Agent-draft goes to the agent once expanded (a message thread sharing a
# post: the post is opened too), whose comment on the post waits for approval
# and, approved, is posted by the desktop's browser. Everything is removed
# afterwards (KEEP=1 leaves it running). A friend suggestion whose links all
# go through one redirect (as Facebook's) is expanded from its "View profile"
# link, with the built-in Facebook script, to the person's own page. A
# digest of a neighbour's post (as Nextdoor's) is expanded from the post's own
# page, with the built-in Nextdoor script; its Like link is never opened.
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
NET=mailhub-expand
P=mhx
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
mkdir -p "$T/hub/rules" "$T/hub/agent" "$T/keys" "$T/setup" "$T/relay" "$T/fake/sites"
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
name="Chat: expand"
enabled="yes"
type="17"
action="AddTag"
actionValue="expand"
condition="AND (from,contains,chat.test)"
name="Friends: expand"
enabled="yes"
type="17"
action="AddTag"
actionValue="expand"
condition="AND (from,contains,friends.test)"
name="Hood: expand"
enabled="yes"
type="17"
action="AddTag"
actionValue="expand"
condition="AND (from,contains,email.hood.test)"
name="Chat: agent"
enabled="yes"
type="17"
action="AddTag"
actionValue="agent-draft"
condition="AND (from,contains,chat.test)"
EOF
cat > "$T/hub/agent/sg.json" <<'EOF'
{"enabled": true, "instructions": "Kim Owner <http://127.0.0.1:8099/in/owner> is the owner: do what they ask on Chat.",
 "addresses": ["sg@example.com"], "hourly_limit": 20, "model": "opus"}
EOF
cat > "$T/fake/sites/chat.json" <<'EOF'
{"label": "Chat", "from": "@chat\\.test$", "links": "^http://127\\.0\\.0\\.1:8099/(thread|post)/",
 "follow": "^http://127\\.0\\.0\\.1:8099/post/", "signed_out": "/login", "max_links": 3, "min_text": 40,
 "clean": [["^http://127\\.0\\.0\\.1:8099/comm/", "http://127.0.0.1:8099/"], ["[?#].*$", ""]],
 "actions": {
  "comment": {"label": "comment on the post", "url": "^http://127\\.0\\.0\\.1:8099/post/", "box": ".cbox-box",
              "submit": ".cbox-send", "max": 1250},
  "reply": {"label": "reply in the thread", "url": "^http://127\\.0\\.0\\.1:8099/thread/", "box": ".reply-box",
            "submit": ".reply-send", "max": 3000}}}
EOF
cat > "$T/fake/sites/chat.js" <<'EOF'
async (ctx) => {
  if (location.pathname.startsWith("/thread/")) {
    const links = [];
    const t = $$(".m").map(m => {
      const a = $(".who", m), c = $(".card", m);
      if (c) links.push(c.href.split("?")[0]);
      return text(a) + " <" + a.href + ">: " + text($(".body", m)) + (c ? "\n[shared a post: " + c.href.split("?")[0] + "]" : "");
    }).join("\n\n");
    return {title: document.title, author: "", text: t, comments: [], links, complete: true};
  }
  const p = await waitFor(".p5", 5000);
  return {title: document.title, author: text($(".author", p)), text: text($(".p5-text", p)),
          comments: $$(".c-item").map(c => ({author: "", text: text(c)}))};
}
EOF
# the built-in Facebook site, pointed at the made-up site
python3 - "$HERE/desktop/expand/facebook.json" "$T/fake/sites/friends.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
d.update({"label": "Friends", "from": "^(suggest|notify)@friends\\.test$", "links": "^http://127\\.0\\.0\\.1:8099/nd/",
          "pages": "^http://127\\.0\\.0\\.1:8099/([A-Za-z0-9.]+|[A-Za-z0-9.]+/posts/\\d+)$",
          "clean": [["^(http://127\\.0\\.0\\.1:8099/(?!nd/)[^?#]*)[?#].*$", "\\1"]],
          "images": "^http://127\\.0\\.0\\.1:8099/img/"})
json.dump(d, open(sys.argv[2], "w"))
PY
cp "$HERE/desktop/expand/facebook.js" "$T/fake/sites/friends.js"
# the built-in Nextdoor site, pointed at the made-up site
python3 - "$HERE/desktop/expand/nextdoor.json" "$T/fake/sites/hood.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
d.update({"label": "Hood", "from": "^reply@([a-z0-9-]+\\.)*email\\.hood\\.test$",
          "links": "^http://127\\.0\\.0\\.1:8099/p/[A-Za-z0-9_-]+$",
          "clean": [["^http://127\\.0\\.0\\.1:8099/p/([A-Za-z0-9_-]+)/?([?#].*)?$", "http://127.0.0.1:8099/p/\\1"]],
          "signed_out": "/login", "images": "^http://127\\.0\\.0\\.1:8099/img/"})
json.dump(d, open(sys.argv[2], "w"))
PY
cp "$HERE/desktop/expand/nextdoor.js" "$T/fake/sites/hood.js"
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
podman run -d --name $P-store --network $NET --network-alias store -e MAILHUB_RULES_RERUN=3 -v "$T/hub:/etc/mailhub:z" \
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

# 5: a message asking for a comment: expanded, then the agent; its comment waits for approval, then is posted
sx python3 -c '
import smtplib
msg = ("From: Chat <messages-noreply@chat.test>\r\nTo: sg@example.com\r\nSubject: Kim sent you a message\r\n"
       "Message-ID: <m1@chat.test>\r\nDate: Mon, 21 Dec 2026 11:00:00 +0000\r\nMIME-Version: 1.0\r\n"
       "List-Unsubscribe: <https://chat.test/unsub>\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
       "<p>Kim sent you a message. <a href=\"http://127.0.0.1:8099/comm/thread/1?trk=mail\">Read it</a></p>\r\n")
with smtplib.LMTP("127.0.0.1", 24) as c:
    c.sendmail("a@x.com", ["sg"], msg)'
sitedraft() { sx sh -c 'grep -l "\"kind\": \"site\"" /var/spool/mailhub/drafts/*.json 2>/dev/null | head -1'; }
hasdraft() { [ -n "$(sitedraft)" ]; }
wait_for 120 hasdraft && ok "the tracking link taken off (/comm/, the query), expanded, then the agent: its comment waits for approval" \
  || bad "no site draft: $(tail -4 "$T/hub/rules/sg.log") $(podman logs $P-desktop 2>&1 | grep -i -e expand -e agent | tail -5)"
d=$(sx cat "$(sitedraft)")
echo "$d" | grep -q '"url": "http://127.0.0.1:8099/post/5"' && echo "$d" | grep -q "Good point about the physics" \
  && ok "the comment is for the post shared in the message" || bad "draft: $d"
grep -q "Kim Owner <http://127.0.0.1:8099/in/owner>: Comment on this." "$T/fake/last-prompt" && grep -q "(five)" "$T/fake/last-prompt" \
  && grep -q "cannot be answered by email" "$T/fake/last-prompt" \
  && ok "Claude was shown the thread, who sent it, the shared post, and that email cannot answer it" \
  || bad "prompt: $(head -c 1500 "$T/fake/last-prompt")"
logged "was not one of those offered" && ok "a page that was not offered is refused" || bad "not refused: $(tail -3 "$T/hub/rules/sg.log")"
[ ! -s "$T/fake/posted.jsonl" ] && ok "nothing is posted before approval" || bad "posted early: $(cat "$T/fake/posted.jsonl")"
# approve it, as the admin UI does
sx python3 -c '
import glob, json, os, time
p = next(f for f in glob.glob("/var/spool/mailhub/drafts/*.json") if json.load(open(f)).get("kind") == "site")
d = json.load(open(p)); d.update(approved="now", created_t=time.time())
q = "/var/spool/mailhub/act/queue/" + os.path.basename(p)
json.dump(d, open(q, "w")); os.chmod(q, 0o666); os.unlink(p)'
wait_for 60 logged "comment on http://127.0.0.1:8099/post/5: posted" \
  && grep -q '"where": "post5", "text": "Good point about the physics. (test)"' "$T/fake/posted.jsonl" \
  && ok "approved, the desktop's browser posts it on the site" \
  || bad "not posted: $(tail -3 "$T/hub/rules/sg.log") $(cat "$T/fake/posted.jsonl" 2>&1) $(podman logs $P-desktop 2>&1 | grep act | tail -3)"
! logged "posted (but not seen" && ok "(and sees it on the page afterwards)" || bad "not seen"
r=$(podman exec -u tb $P-desktop mailhub-expand act chat reply http://127.0.0.1:8099/thread/1 "Dry run. (test)" --dry-run)
echo "$r" | grep -q '"button": true' && ! grep -q "Dry run" "$T/fake/posted.jsonl" \
  && ok "a dry run types the text and finds the button, but posts nothing" || bad "dry run: $r"
r=$(podman exec -u tb $P-desktop mailhub-expand act chat reply http://127.0.0.1:8099/thread/1 "Done. (test)")
echo "$r" | grep -q '"seen": true' && grep -q '"where": "thread", "text": "Done. (test)"' "$T/fake/posted.jsonl" \
  && ok "a reply in the thread is posted too" || bad "reply: $r"
r=$(podman exec -u tb $P-desktop mailhub-expand act chat comment http://127.0.0.1:8099/thread/1 "Wrong page.")
echo "$r" | grep -q "is not a page to comment on the post on" && ok "an action on a page it is not for is refused" || bad "wrong page: $r"
# 6: a link that ends somewhere else (the home feed) is not read: what is there is not what the mail was about
sx python3 -c '
import smtplib
msg = ("From: Chat <messages-noreply@chat.test>\r\nTo: sg@example.com\r\nSubject: Lee sent you a message\r\n"
       "Message-ID: <m2@chat.test>\r\nDate: Mon, 21 Dec 2026 11:05:00 +0000\r\nMIME-Version: 1.0\r\n"
       "List-Unsubscribe: <https://chat.test/unsub>\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
       "<p>Lee sent you a message. <a href=\"http://127.0.0.1:8099/thread/9\">Read it</a></p>\r\n")
with smtplib.LMTP("127.0.0.1", 24) as c:
    c.sendmail("a@x.com", ["sg"], msg)'
wait_for 90 logged "not expanded: the link led to http://127.0.0.1:8099/home, not a page to read" \
  && ok "a link that ends on another kind of page (the feed) is not read, and no script is rewritten for it" \
  || bad "feed: $(tail -3 "$T/hub/rules/sg.log") $(podman logs $P-desktop 2>&1 | grep -i expand | tail -3)"
! grep -q "(the feed)" "$T/fake/last-prompt" && ok "(and the agent is not shown it)" || bad "the feed reached the agent"
! grep -q "again: " "$T"/hub/rules/*.log && ok "the filters running again (every 3 s here) expanded nothing twice, asked the agent nothing twice" \
  || bad "again: $(grep -h 'again: ' "$T"/hub/rules/*.log | head -3)"
# 7: a friend suggestion: its "View profile" redirect, among others to the same address, ends on the profile
sx python3 -c '
import smtplib
nd = "http://127.0.0.1:8099/nd/?aref=17&amp;mid=x"
msg = ("From: \"Friend Suggestions\" <suggest@friends.test>\r\nTo: sg@example.com\r\nSubject: Huimin Zhang: Suggested for you\r\n"
       "Message-ID: <f1@friends.test>\r\nDate: Mon, 21 Dec 2026 11:10:00 +0000\r\nMIME-Version: 1.0\r\n"
       "Content-Type: text/html; charset=utf-8\r\n\r\n"
       f"<a href=\"{nd}&amp;t=logo\"><img alt=\"\"></a><p>Add the people you know.</p>"
       f"<a href=\"{nd}&amp;t=n\">Huimin Zhang</a> San Diego"
       f"<a href=\"{nd}&amp;t=p\">View&nbsp;profile</a> <a href=\"{nd}&amp;t=f\">Find&nbsp;more&nbsp;friends</a>\r\n")
with smtplib.LMTP("127.0.0.1", 24) as c:
    c.sendmail("a@x.com", ["sg"], msg)'
fhas() { body_of "<f1@friends.test>" | grep -q -- "$1"; }
wait_for 90 fhas "Lives in San Diego, California" \
  && ok "a friend suggestion is expanded from its View profile link: the person's page is read" \
  || bad "friend: $(tail -3 "$T/hub/rules/sg.log") $(podman logs $P-desktop 2>&1 | grep -i expand | tail -3)"
b=$(body_of "<f1@friends.test>")
echo "$b" | grep -q "12 mutual friends" && echo "$b" | grep -q "Studied at Example University" \
  && ! echo "$b" | grep -q "Nothing to see here" && ok "(its intro and mutual friends, not the rest of the page)" || bad "intro: $b"
echo "$b" | grep -q 'href="http://127.0.0.1:8099/huimin.z"' && ! echo "$b" | grep -q "huimin.z?ref" \
  && ok "the person's own page is linked, without the tracking" || bad "link: $b"
echo "$b" | grep -q "== Huimin Zhang" && ok "(headed with the person's name, not the site's own heading)" || bad "name: $b"
[ "$(echo "$b" | grep -c '^\[image/png\] picture')" = 2 ] && echo "$b" | grep -q 'src="cid:img0\.' && echo "$b" | grep -q 'src="cid:img1\.' \
  && echo "$b" | grep -q 'Huimin Zhang: profile picture' && echo "$b" | grep -q 'At the beach' && ! echo "$b" | grep -q 'alt="Moved"' \
  && ok "(with the profile picture and a photo, inline; not the icon, nor a picture that moves elsewhere)" || bad "pictures: $b"
# 8: another notification (a comment on a post): its "See post" link is opened, never its "Confirm request"
sx python3 -c '
import smtplib
nd = "http://127.0.0.1:8099/nd/?aref=18&amp;mid=y"
msg = ("From: \"Friends\" <notify@friends.test>\r\nTo: sg@example.com\r\nSubject: Lee Friend commented on Pat Poster\x27s post\r\n"
       "Message-ID: <f2@friends.test>\r\nDate: Mon, 21 Dec 2026 11:20:00 +0000\r\nMIME-Version: 1.0\r\n"
       "Content-Type: text/html; charset=utf-8\r\n\r\n"
       f"<p>Lee Friend commented on a post.</p><a href=\"{nd}&amp;t=c\">Confirm&nbsp;request</a> "
       f"<a href=\"{nd}&amp;t=r\">Reply</a> <a href=\"{nd}&amp;t=s\">See&nbsp;post</a>\r\n")
with smtplib.LMTP("127.0.0.1", 24) as c:
    c.sendmail("a@x.com", ["sg"], msg)'
f2has() { body_of "<f2@friends.test>" | grep -q -- "$1"; }
wait_for 90 f2has "regional final" \
  && ok "another notification is expanded from its See post link: the post is read" \
  || bad "post: $(tail -3 "$T/hub/rules/sg.log") $(podman logs $P-desktop 2>&1 | grep -i expand | tail -3)"
b=$(body_of "<f2@friends.test>")
echo "$b" | grep -q "by Pat Poster" && echo "$b" | grep -q "Lee Friend: Congratulations" \
  && ok "(with who wrote it and its comment)" || bad "post body: $b"
echo "$b" | grep -q 'href="http://127.0.0.1:8099/pat.poster/posts/77"' && ok "(the post itself is linked, without the tracking)" \
  || bad "post link: $b"
[ "$(echo "$b" | grep -c '^\[image/png\] picture')" = 1 ] && echo "$b" | grep -q 'alt="The team"' \
  && ok "(and its photo)" || bad "post picture: $b"
[ ! -e "$T/fake/confirmed" ] && ok "a link that acts (Confirm request) is never opened" || bad "the Confirm link was opened"
# 9: a digest of a neighbour's post, cut short: the post's own page is read, its tracking left off
sx python3 -c '
import smtplib
q = "?post=1&amp;utm_source=email&amp;ct=SECRETTOKEN&amp;ec=x"
msg = ("From: \"Hood City Trending Posts\" <reply@ss.email.hood.test>\r\nTo: sg@example.com\r\nSubject: Lost cat on Elm Street\r\n"
       "Message-ID: <h1@hood.test>\r\nDate: Mon, 21 Dec 2026 11:30:00 +0000\r\nMIME-Version: 1.0\r\n"
       "Content-Type: text/html; charset=utf-8\r\n\r\n"
       f"<a href=\"http://127.0.0.1:8099/like_post/1/{q}\">12</a> <a href=\"http://127.0.0.1:8099/share_post/Hd7Kq2{q}\"></a>"
       f"<a href=\"http://127.0.0.1:8099/p/Hd7Kq2{q}\">Lost cat on Elm Street. Our grey tabby... See more</a>"
       f"<a href=\"http://127.0.0.1:8099/p/Hd7Kq2{q}\">View post</a>\r\n")
with smtplib.LMTP("127.0.0.1", 24) as c:
    c.sendmail("a@x.com", ["sg"], msg)'
hhas() { body_of "<h1@hood.test>" | grep -q -- "$1"; }
wait_for 90 hhas "Please call if you see him" \
  && ok "a neighbour's post, cut short in the digest, is read in full from its own page" \
  || bad "hood: $(tail -3 "$T/hub/rules/sg.log") $(podman logs $P-desktop 2>&1 | grep -i expand | tail -3)"
b=$(body_of "<h1@hood.test>")
echo "$b" | grep -q "by Dana B." && echo "$b" | grep -q "2 hr ago · Hood City, CA · 12 reactions" \
  && echo "$b" | grep -q "Lee N.: I saw a grey cat" && ! echo "$b" | grep -q "Hood 2026" \
  && ok "(with who wrote it, when and where, its reactions and the reply; not the page's footer)" || bad "hood body: $b"
# (the message as sent, attached under the expansion, keeps them)
echo "$b" | grep -q 'href="http://127.0.0.1:8099/p/Hd7Kq2"' && ! echo "$b" | sed '/original\.eml/q' | grep -q "SECRETTOKEN" \
  && ok "(the post is linked without the mail's tokens)" || bad "hood link: $b"
[ "$(echo "$b" | grep -c '^\[image/png\] picture')" = 1 ] && echo "$b" | grep -q 'alt="Our cat"' \
  && ok "(and its photo, not the reactions' icons)" || bad "hood picture: $b"
[ ! -e "$T/fake/liked" ] && ok "the digest's Like and Share links are never opened" || bad "the Like link was opened"

[ $fail = 0 ] && echo "ALL PASS" || { echo "SOME FAILED"; podman logs $P-store 2>&1 | grep -i expand | tail -10; podman logs $P-desktop 2>&1 | grep -i -e expand -e chrom | tail -15; }
exit $fail
