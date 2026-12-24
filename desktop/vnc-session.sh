#!/bin/sh
# mailhub desktop: the session in our TightVNC (kev-cam/TightVNC), run as tb
# by mailhub-desktop in place of `xpra start` when the image has Xtightvnc.
#   mailhub-vnc-session :N [PROGRAM...]
#
# Xtightvnc :N -xpra is one X server two ways: Xpra clients attach to it over
# ssh as to any Xpra server (its socket is ~/.xpra/HOST-N, where `xpra
# attach ssh://tb@host:port/` and xpra-view look) and are shown its windows
# one by one; and a VNC viewer is shown the whole desktop, on 127.0.0.1:5900
# in here only (no VNC password: the way in is the ssh key, through a tunnel
# that sshd allows to that port alone). The X server is given a cookie
# (~/.Xauthority), so only tb's programs can use the display.
#
# The session's programs (Thunderbird, the browser, the setup link) are
# started once the display is up; when the X server ends they are stopped,
# and mailhub-desktop starts the lot again.
# MAILHUB_VNC_GEOMETRY (default 2560x1440): the screen. With no window
# manager, Xtightvnc keeps windows side by side, so all of each one can be
# sent to an Xpra client: the screen has to hold them. MAILHUB_VNC_WM: a
# window manager to run too (for VNC viewers; none by default).
set -u
D=${1:?usage: mailhub-vnc-session :N [PROGRAM...]}
shift
N=${D#:}
GEOMETRY=${MAILHUB_VNC_GEOMETRY:-2560x1440}
PORT=${MAILHUB_VNC_PORT:-5900}
export DISPLAY=$D XAUTHORITY=$HOME/.Xauthority
umask 077
rm -f "$XAUTHORITY"
: > "$XAUTHORITY"
COOKIE=$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')
xauth -q -f "$XAUTHORITY" add "$(uname -n)/unix$D" MIT-MAGIC-COOKIE-1 "$COOKIE"
xauth -q -f "$XAUTHORITY" add "$D" MIT-MAGIC-COOKIE-1 "$COOKIE"
unset COOKIE
Xtightvnc "$D" -geometry "$GEOMETRY" -depth 24 -desktop "Mail hub" -localhost -rfbport "$PORT" \
  -auth "$XAUTHORITY" -xpra -nolisten tcp ${MAILHUB_VNC_OPTS:-} &
X=$!
n=0
until xdpyinfo >/dev/null 2>&1; do
  if ! kill -0 $X 2>/dev/null || [ $n -ge 60 ]; then
    echo "mailhub-vnc-session: Xtightvnc $D did not start" >&2
    kill $X 2>/dev/null; wait $X 2>/dev/null; exit 1
  fi
  sleep 0.5; n=$((n + 1))
done
echo "mailhub-vnc-session: $(Xtightvnc -version 2>&1 | head -1) on $D: Xpra at ~/.xpra/$(uname -n)-$N, VNC at 127.0.0.1:$PORT" >&2
PIDS=
if [ -n "${MAILHUB_VNC_WM:-}" ]; then
  $MAILHUB_VNC_WM & PIDS="$PIDS $!"
fi
for p in "$@"; do
  sh -c "$p" & PIDS="$PIDS $!"
done
stop() { kill $PIDS $X 2>/dev/null; }
trap 'stop; exit 0' TERM INT
wait $X
echo "mailhub-vnc-session: Xtightvnc $D ended" >&2
# the session's programs go with it (Thunderbird and the browser restart themselves otherwise)
for p in $PIDS; do pkill -TERM -P $p 2>/dev/null; done
kill $PIDS 2>/dev/null
exit 0
