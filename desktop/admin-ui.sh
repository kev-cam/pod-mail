#!/bin/sh
# Open the hub's admin pages in Firefox inside the desktop session. While no
# admin can sign in, open the one-time setup link instead (the desktop copies
# the key in when the session starts). With --if-setup, do nothing unless a
# setup link is waiting: the session runs it once at start.
# 127.0.0.1:8080 is forwarded to the admin service (Google sign-in returns
# only to this machine's own address)
url=${MAILHUB_ADMIN_URL:-http://127.0.0.1:8080}
f=${XDG_RUNTIME_DIR:-/run/user/1000}/mailhub-setup-token
# at session start the admin service may still be starting: give it a moment
n=0
while [ "${1:-}" = --if-setup ] && [ ! -s "$f" ] && [ $n -lt 10 ]; do sleep 2; n=$((n+1)); done
tok=$(cat "$f" 2>/dev/null || true)
if [ -n "$tok" ]; then
  exec firefox-esr --new-window "$url/setup?token=$tok"
fi
[ "${1:-}" = --if-setup ] && exit 0
exec firefox-esr --new-window "$url/"
