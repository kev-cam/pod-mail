#!/bin/sh
# mailhub desktop: start the session with Thunderbird as user tb (in our
# TightVNC when the image has it, else Xpra; see below), then sshd in the
# foreground. The session is started again if it ends.
set -eu
mkdir -p /run/sshd /etc/ssh/keys
for t in ed25519 rsa; do   # host keys kept in a volume: clients see the same host
  [ -f /etc/ssh/keys/ssh_host_${t}_key ] || ssh-keygen -q -t $t -N '' -f /etc/ssh/keys/ssh_host_${t}_key
done
if ! grep -q "^[a-z]" /etc/mailhub-ssh/authorized_keys 2>/dev/null; then
  echo "mailhub-desktop: WARNING: no keys at /etc/mailhub-ssh/authorized_keys; nobody can sign in until one is added (admin UI, Desktop keys)" >&2
fi
chown tb:tb /home/tb
install -d -o tb -g tb -m 700 /home/tb/.xpra /run/user/1000
install -d -m 1777 /tmp/.X11-unix     # Xvfb runs as tb and cannot make it
# one session only: sockets left by an earlier run are stale (they would
# make Xpra wait for them to time out)
rm -rf /home/tb/.xpra/* /run/user/1000/xpra
# The admin pages at 127.0.0.1:8080 in the session (Google's sign-in returns
# only to a loopback address).
(
  while :; do
    socat TCP-LISTEN:8080,bind=127.0.0.1,reuseaddr,fork TCP:admin:8080 2>/dev/null || true
    sleep 5
  done
) &
# While no admin can sign in, the admin service keeps a one-time setup key
# (mode 600, so tb cannot read the mount): keep a copy tb can read, for the
# "Mail hub admin" launcher, which opens the setup link in Firefox.
# The same for the key that signs one-time admin sign-in links (the "signin"
# ssh login, mailhub-signin): readable by signin only, gone while the admin
# has those links turned off.
install -d -o signin -g signin -m 700 /run/mailhub-signin
(
  while :; do
    if [ -s /etc/mailhub-setup/ssh-link.key ]; then
      cmp -s /etc/mailhub-setup/ssh-link.key /run/mailhub-signin/key \
        || install -o signin -g signin -m 400 /etc/mailhub-setup/ssh-link.key /run/mailhub-signin/key
    else
      rm -f /run/mailhub-signin/key
    fi
    if [ -s /etc/mailhub-setup/token ]; then
      cmp -s /etc/mailhub-setup/token /run/user/1000/mailhub-setup-token \
        || install -o tb -g tb -m 600 /etc/mailhub-setup/token /run/user/1000/mailhub-setup-token
    else
      rm -f /run/user/1000/mailhub-setup-token
    fi
    sleep 3
  done
) &
# The Thunderbird relay (admin UI, Thunderbird relay): when the admin's
# relay.toml changes (or mailhub-relay-apply does), stop Thunderbird, apply
# it to the profile, and let mailhub-thunderbird start it again. The result
# is left in the home, which the admin service reads, to show on its page.
# The same for the hub users' filters (mailhub-tbfilters): their "Hub
# filters" accounts are added, and a change made on the hub brought in.
(
  RELAY=/etc/mailhub-relay/relay.toml HOLD=/run/user/1000/mailhub-tb-hold ST=/home/tb/.mailhub-relay-status
  version=$(mailhub-relay-apply --version)
  tbf() { runuser -u tb -- env HOME=/home/tb MAILHUB_SPOOL=/var/spool/mailhub mailhub-tbfilters "$@"; }
  while :; do
    want=$(cat $RELAY 2>/dev/null | sha256sum | cut -c1-16)
    have=$(sed -n 's/^applied=//p' $ST 2>/dev/null || true)
    hadv=$(sed -n 's/^version=//p' $ST 2>/dev/null || true)
    relay=
    if { [ "$want" != "$have" ] || { [ -e $RELAY ] && [ "$version" != "$hadv" ]; }; } \
       && { [ -e $RELAY ] || [ -e $ST ]; }; then relay=1; fi
    filters=
    if ls /home/tb/.thunderbird/*/prefs.js >/dev/null 2>&1 && why=$(tbf needed 2>&1); then filters=1; fi
    if [ -n "$relay$filters" ] && ls /home/tb/.thunderbird/*/prefs.js >/dev/null 2>&1; then
      install -o tb -g tb -m 600 /dev/null $HOLD
      tb() { pkill "$@" -u tb -x thunderbird; pkill "$@" -u tb -f '^/usr/lib/thunderbird/thunderbird'; }
      tb -TERM 2>/dev/null || true
      n=0
      while { pgrep -u tb -x thunderbird || pgrep -u tb -f '^/usr/lib/thunderbird/thunderbird'; } >/dev/null \
            && [ $n -lt 30 ]; do sleep 1; n=$((n + 1)); done
      tb -KILL 2>/dev/null || true
      sleep 1
      if [ -n "$relay" ]; then
        if out=$(runuser -u tb -- mailhub-relay-apply $RELAY /home/tb/.thunderbird 2>&1); then
          printf 'applied=%s\nwhen=%s\nok=1\nversion=%s\n%s\n' "$want" "$(date -u +%FT%TZ)" "$version" "$out" > $ST.tmp
        else
          printf 'applied=%s\nwhen=%s\nok=0\nversion=%s\n%s\n' "$want" "$(date -u +%FT%TZ)" "$version" "$out" > $ST.tmp
        fi
        chown tb:tb $ST.tmp; chmod 644 $ST.tmp; mv $ST.tmp $ST
        echo "mailhub-desktop: relay settings applied: $(tr '\n' ' ' < $ST)" >&2
      fi
      # after the relay: a profile it changed is still one the filters go into
      out=$(tbf apply 2>&1) || true
      [ -n "$out" ] && echo "mailhub-desktop: hub filters: $(echo "$out" | tr '\n' ';')" >&2
      rm -f $HOLD
    fi
    sleep 5
  done
) &
# mailhub-tbwatch: deliver the messages Thunderbird keeps for the relayed
# accounts (listed by mailhub-relay-apply in .mailhub-watch.json) to the hub.
(
  while :; do
    runuser -u tb -- env HOME=/home/tb MAILHUB_TBWATCH_LOG=/home/tb/.mailhub-tbwatch.log \
      ${MAILHUB_STORE_HOST:+MAILHUB_STORE_HOST=$MAILHUB_STORE_HOST} mailhub-tbwatch /home/tb/.mailhub-watch.json || true
    echo "mailhub-desktop: mailhub-tbwatch ended; starting it again in 10 s" >&2
    sleep 10
  done
) &
# mailhub-tbsend: the hub's send queue (the spool shared with the store and
# the admin service), handed to the Mail hub sender add-on in Thunderbird.
SPOOL=/var/spool/mailhub
for d in $SPOOL $SPOOL/send $SPOOL/send/active $SPOOL/send/sent $SPOOL/send/failed $SPOOL/status \
         $SPOOL/drafts $SPOOL/agent $SPOOL/agent/queue $SPOOL/agent/result \
         $SPOOL/expand $SPOOL/expand/queue $SPOOL/expand/result $SPOOL/act $SPOOL/act/queue $SPOOL/act/result; do
  install -d -m 777 $d; chmod 777 $d
done
(
  while :; do
    runuser -u tb -- env HOME=/home/tb MAILHUB_SPOOL=$SPOOL \
      ${MAILHUB_STORE_HOST:+MAILHUB_STORE_HOST=$MAILHUB_STORE_HOST} mailhub-tbsend || true
    echo "mailhub-desktop: mailhub-tbsend ended; starting it again in 10 s" >&2
    sleep 10
  done
) &
# mailhub-agent: the agent's questions to Claude (Claude Code, signed in by
# the owner with "Claude sign-in" in the session's menu).
(
  while :; do
    runuser -u tb -- env HOME=/home/tb MAILHUB_SPOOL=$SPOOL ${MAILHUB_CLAUDE:+MAILHUB_CLAUDE=$MAILHUB_CLAUDE} \
      ${MAILHUB_AGENT_RETRY:+MAILHUB_AGENT_RETRY=$MAILHUB_AGENT_RETRY} \
      mailhub-agent || true
    echo "mailhub-desktop: mailhub-agent ended; starting it again in 10 s" >&2
    sleep 10
  done
) &
# mailhub-expand: notification mail expanded from its links, in the
# session's browser (mailhub-browser), with Claude rewriting a site's script
# when it stops working. With /run/mailhub-cdp mounted (install.sh,
# MAILHUB_EXPAND_BROWSER) it is the owner's own browser instead, whose
# DevTools socket is relayed to 127.0.0.1:9231 here.
BROWSER_CHILD=--start-child=mailhub-browser
if [ -d /run/mailhub-cdp ]; then
  BROWSER_CHILD= MAILHUB_BROWSER_PORT=9231
  (
    while :; do
      socat TCP-LISTEN:9231,bind=127.0.0.1,fork,reuseaddr UNIX-CONNECT:/run/mailhub-cdp/browser.sock || true
      sleep 5
    done
  ) &
fi
(
  while :; do
    runuser -u tb -- env HOME=/home/tb MAILHUB_SPOOL=$SPOOL ${MAILHUB_BROWSER_PORT:+MAILHUB_BROWSER_PORT=$MAILHUB_BROWSER_PORT} ${MAILHUB_CLAUDE:+MAILHUB_CLAUDE=$MAILHUB_CLAUDE} \
      ${MAILHUB_EXPAND_SITES:+MAILHUB_EXPAND_SITES=$MAILHUB_EXPAND_SITES} \
      ${MAILHUB_EXPAND_SIGNED_OUT_RETRY:+MAILHUB_EXPAND_SIGNED_OUT_RETRY=$MAILHUB_EXPAND_SIGNED_OUT_RETRY} mailhub-expand || true
    echo "mailhub-desktop: mailhub-expand ended; starting it again in 10 s" >&2
    sleep 10
  done
) &
# The session (:100): in our TightVNC when the image has it (Xtightvnc -xpra:
# Xpra clients attach as before, and a VNC viewer can see the whole desktop
# through an ssh tunnel to 127.0.0.1:5900), else a stock Xpra server.
# MAILHUB_DESKTOP_SERVER: auto (the default), tightvnc or xpra.
SERVER=${MAILHUB_DESKTOP_SERVER:-auto}
case $SERVER in
  auto) if command -v Xtightvnc >/dev/null; then SERVER=tightvnc; else SERVER=xpra; fi ;;
  tightvnc) command -v Xtightvnc >/dev/null \
              || { echo "mailhub-desktop: this image has no TightVNC; the session is Xpra's" >&2; SERVER=xpra; } ;;
  xpra) ;;
  *) echo "mailhub-desktop: MAILHUB_DESKTOP_SERVER=$SERVER is not auto, tightvnc or xpra; the session is Xpra's" >&2
     SERVER=xpra ;;
esac
echo "$SERVER" > /run/mailhub-desktop-server; chmod 644 /run/mailhub-desktop-server
cp /run/mailhub-desktop-server $SPOOL/status/desktop-server 2>/dev/null || true   # for the admin pages
echo "mailhub-desktop: the session is $SERVER's" >&2
(
  while :; do
    rm -f /tmp/.X100-lock /tmp/.X11-unix/X100
    if [ $SERVER = tightvnc ]; then
      runuser -u tb -- env HOME=/home/tb USER=tb XDG_RUNTIME_DIR=/run/user/1000 BROWSER=firefox-esr \
        ${MAILHUB_VNC_GEOMETRY:+MAILHUB_VNC_GEOMETRY=$MAILHUB_VNC_GEOMETRY} ${MAILHUB_VNC_WM:+MAILHUB_VNC_WM=$MAILHUB_VNC_WM} \
        mailhub-vnc-session :100 mailhub-thunderbird ${BROWSER_CHILD:+mailhub-browser} "mailhub-admin-ui --if-setup" || true
    else
      runuser -u tb -- env HOME=/home/tb USER=tb XDG_RUNTIME_DIR=/run/user/1000 BROWSER=firefox-esr \
        xpra start :100 --daemon=no --start-child=mailhub-thunderbird $BROWSER_CHILD --start="mailhub-admin-ui --if-setup" \
          --exit-with-children=no \
          --html=off ${MAILHUB_XPRA_OPTS:-} || true
    fi
    echo "mailhub-desktop: $SERVER session ended; starting it again in 5 s" >&2
    sleep 5
  done
) &
exec /usr/sbin/sshd -D -e
