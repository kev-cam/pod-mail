#!/bin/sh
# The desktop's web browser for expanding links (mailhub-expand): Chromium with
# its own profile (/home/tb/.mailhub-browser), started again when it is closed
# or crashes. It is a window of the Xpra session, so the owner signs in to the
# sites (LinkedIn) in it once; mailhub-expand drives it through the DevTools
# port, which listens inside the desktop only (127.0.0.1).
PORT=${MAILHUB_BROWSER_PORT:-9230}
PROFILE=$HOME/.mailhub-browser
mkdir -p "$PROFILE"
# It opens on the hub's admin pages (127.0.0.1:8080 is forwarded to them),
# which are also its home page (a recommended policy, /etc/chromium/policies:
# the owner may change it). With the owner's own browser (install.sh,
# MAILHUB_EXPAND_BROWSER) this one does not run.
[ $# -gt 0 ] || set -- "${MAILHUB_ADMIN_URL:-http://127.0.0.1:8080}/"
# a crash leaves its lock behind, which stops the next start
while :; do
  rm -f "$PROFILE/SingletonLock" "$PROFILE/SingletonSocket" "$PROFILE/SingletonCookie"
  chromium --user-data-dir="$PROFILE" --remote-debugging-address=127.0.0.1 --remote-debugging-port=$PORT \
    --no-first-run --no-default-browser-check --disable-features=Translate --password-store=basic \
    ${MAILHUB_BROWSER_FLAGS:-} "$@"
  sleep 3
done
