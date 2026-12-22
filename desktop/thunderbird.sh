#!/bin/sh
# The Xpra session's one application: Thunderbird, started again when it is
# closed or crashes, so attaching always finds it. While the relay settings
# are being applied to its profile (mailhub-desktop), it waits.
HOLD=/run/user/1000/mailhub-tb-hold
while :; do
  while [ -e $HOLD ]; do sleep 1; done
  thunderbird "$@"
  sleep 2
done
