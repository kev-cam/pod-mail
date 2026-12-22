#!/bin/sh
# The Xpra session's one application: Thunderbird, started again when it is
# closed or crashes, so attaching always finds it. While the relay settings
# are being applied to its profile (mailhub-desktop), it waits.
# libmailhub-tbwatch tells mailhub-tbwatch about each message it stores.
HOLD=/run/user/1000/mailhub-tb-hold
LIB=/usr/local/lib/mailhub/libmailhub-tbwatch.so
while :; do
  while [ -e $HOLD ]; do sleep 1; done
  if [ -r $LIB ]; then
    LD_PRELOAD=$LIB${LD_PRELOAD:+:$LD_PRELOAD} MAILHUB_TBWATCH_LOG=$HOME/.mailhub-tbwatch.log thunderbird "$@"
  else
    thunderbird "$@"
  fi
  sleep 2
done
