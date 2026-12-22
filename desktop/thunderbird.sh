#!/bin/sh
# The Xpra session's one application: Thunderbird, started again when it is
# closed or crashes, so attaching always finds it. While the relay settings
# are being applied to its profile (mailhub-desktop), it waits.
# libmailhub-tbwatch tells mailhub-tbwatch about each message it stores.
# Before each start the Mail hub sender add-on (which sends the hub's
# replies, see mailhub-tbsend) is put in every profile. It is not signed by
# addons.thunderbird.net, so the profile's user.js lets Thunderbird load
# add-ons that are not signed and that were installed without asking.
# Thunderbird takes in an add-on put there at the next start, but does not
# run it until the start after that, so after a new or changed copy it is
# started, given until it has taken the add-on in (its extensions.json
# changes), and started again.
HOLD=/run/user/1000/mailhub-tb-hold
LIB=/usr/local/lib/mailhub/libmailhub-tbwatch.so
XPI=/usr/local/lib/mailhub/mailhub-send.xpi
ADDON=mailhub-send@pod-mail.xpi
install_addon() {
  NEW=
  [ -r $XPI ] || return 0
  for p in "$HOME"/.thunderbird/*/; do
    [ -f "$p/prefs.js" ] || continue
    mkdir -p "$p/extensions"
    cmp -s $XPI "$p/extensions/$ADDON" || { cp $XPI "$p/extensions/$ADDON"; NEW="$NEW $p"; }
    touch "$p/user.js"
    sed -i '/^\/\/ mailhub-send begin/,/^\/\/ mailhub-send end/d' "$p/user.js"
    cat >> "$p/user.js" <<'EOF'
// mailhub-send begin (written by mailhub-thunderbird: the Mail hub sender add-on)
user_pref("xpinstall.signatures.required", false);
user_pref("extensions.autoDisableScopes", 0);
// mailhub-send end
EOF
  done
}
while :; do
  while [ -e $HOLD ]; do sleep 1; done
  install_addon
  if [ -r $LIB ]; then
    LD_PRELOAD=$LIB${LD_PRELOAD:+:$LD_PRELOAD} MAILHUB_TBWATCH_LOG=$HOME/.mailhub-tbwatch.log thunderbird "$@" &
  else
    thunderbird "$@" &
  fi
  pid=$!
  if [ -n "$NEW" ]; then
    n=0
    for p in $NEW; do
      while ! [ "$p/extensions.json" -nt "$p/extensions/$ADDON" ] && [ $n -lt 90 ] && kill -0 $pid 2>/dev/null; do
        sleep 1; n=$((n + 1))
      done
    done
    sleep 5
    kill -TERM $pid 2>/dev/null
  fi
  wait $pid
  sleep 2
done
