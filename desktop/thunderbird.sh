#!/bin/sh
# The Xpra session's one application: Thunderbird, started again when it is
# closed or crashes, so attaching always finds it.
while :; do
  thunderbird "$@"
  sleep 2
done
