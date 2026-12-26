#!/bin/bash
# The documents: docs/*.md and README.md made into manual pages and the admin
# interface's Help (deploy/mdlite.py, in the store image as deploy/install.sh
# runs it). Checks: every document converts both ways, the manual pages
# format without warnings (when man is here), every link between documents
# leads to one, the admin service serves the index and each page to anyone
# who can reach it, and refuses names it does not have. Everything is
# removed afterwards (KEEP=1 leaves it running).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
P=mhdoc
KEEP=${KEEP:-0}
fail=0
ok()  { echo "PASS  $*"; }
bad() { echo "FAIL  $*"; fail=1; }

cleanup() {
  podman rm -f -v -t 2 $P-admin >/dev/null 2>&1
  [ -n "${T:-}" ] && rm -rf "$T"
}

echo "== build"
podman build -q -t localhost/mailhub-store:dev "$HERE/store" >/dev/null || exit 1
cleanup
T=$(mktemp -d); chmod 755 "$T"
[ "$KEEP" = 1 ] || trap cleanup EXIT
mkdir -p "$T/out" "$T/site"
podman run --rm --entrypoint sh -v "$HERE:/src:ro,z" -v "$T/out:/out:z" localhost/mailhub-store:dev -c \
  'python3 /src/deploy/mdlite.py html /out/help /src/README.md /src/docs/*.md &&
   python3 /src/deploy/mdlite.py man /out/man /src/README.md /src/docs/*.md' \
  && ok "the documents convert in the store image" || bad "the documents do not convert"

n=$(ls "$HERE"/docs/*.md | wc -l); n=$((n + 1))
[ "$(ls "$T"/out/help/*.html | wc -l)" = $n ] && [ "$(ls "$T"/out/man/man*/* | wc -l)" = $n ] \
  && ok "a manual page and a Help page for each of the $n documents" || bad "pages: $(ls -R "$T/out")"

if command -v man >/dev/null; then
  w=
  for f in "$T"/out/man/man*/*; do
    m=$(LC_ALL=C.UTF-8 MANWIDTH=80 man --warnings=w -l "$f" 2>&1 >/dev/null | grep -v 'cannot adjust line' | head -2)
    [ -n "$m" ] && w="$w ${f##*/}: $m"
  done
  [ -z "$w" ] && ok "the manual pages format without warnings" || bad "man warnings:$w"
  MANWIDTH=80 man -l "$T/out/man/man7/pod-mail.7" 2>/dev/null | grep -q 'pod-mail-install(8)' \
    && ok "pod-mail(7) refers to the others by their manual page" || bad "pod-mail(7) has no references"
else
  echo "SKIP  man is not installed here"
fi

# links between documents: in the Markdown, a .md that exists; in the HTML, a page that exists
missing=
for f in "$HERE/README.md" "$HERE"/docs/*.md; do
  for l in $(grep -o '\]([^)#]*\.md' "$f" | sed 's/^](//'); do
    d=$(dirname "$f"); [ -f "$d/$l" ] || missing="$missing ${f##*/}->$l"
  done
done
for l in $(grep -ho 'href="/help/[a-z0-9-]*"' "$T"/out/help/*.html | sort -u | sed 's/.*help\///; s/"//'); do
  [ -f "$T/out/help/$l.html" ] || missing="$missing html:$l"
done
[ -z "$missing" ] && ok "every link between documents leads to one" || bad "broken links:$missing"

: > "$T/site/users"; chmod 644 "$T/site/users"
printf 'admins = []\ndefault_admin = false\n' > "$T/site/admin.toml"; chmod 644 "$T/site/admin.toml"
podman run -d --name $P-admin -v "$T/site:/etc/mailhub:z" -v "$T/out/help:/usr/share/doc/pod-mail/help:ro,z" \
  -p 127.0.0.1:10189:8080 localhost/mailhub-store:dev admin >/dev/null
sleep 3
get() { curl -s -o "$T/body" -w '%{http_code}' "http://127.0.0.1:10189$1"; }
[ "$(get /help)" = 200 ] && grep -q 'href="/help/pod-mail-install"' "$T/body" && grep -q 'pod-mail-site(5)' "$T/body" \
  && ok "/help lists the documents, without signing in" || bad "/help: $(head -c 300 "$T/body")"
[ "$(get /help/pod-mail-backup)" = 200 ] && grep -q '<h1' "$T/body" \
  && ok "a document is served" || bad "/help/pod-mail-backup: $(head -c 300 "$T/body")"
[ "$(get /help/pod-mail-site)" = 200 ] && grep -q '<table>' "$T/body" && grep -q '<code>mailhub-mail</code>' "$T/body" \
  && ok "tables and code come through" || bad "pod-mail-site page"
[ "$(get /help/no-such)" = 404 ] && [ "$(get /help/..%2Fadmin.toml)" = 404 ] && [ "$(get '/help/pod-mail-site.html')" = 404 ] \
  && ok "names it does not have are refused" || bad "unknown names not refused"
[ "$(get /login)" = 200 ] && grep -q 'href="/help"' "$T/body" && ok "the sign-in page links Help" || bad "no Help link on /login"
# the HTML holds no script or markup but what the converter writes
grep -lE '<script|on[a-z]+=' "$T"/out/help/*.html >/dev/null && bad "script in the Help pages" || ok "no script in the Help pages"

[ $fail = 0 ] && echo "ALL PASS" || echo "SOME FAILED"
exit $fail
