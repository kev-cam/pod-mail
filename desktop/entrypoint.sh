#!/bin/sh
# mailhub desktop: start the Xpra session with Thunderbird as user tb, then
# sshd in the foreground. The session is started again if it ends.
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
(
  while :; do
    rm -f /tmp/.X100-lock /tmp/.X11-unix/X100
    runuser -u tb -- env HOME=/home/tb USER=tb XDG_RUNTIME_DIR=/run/user/1000 BROWSER=firefox-esr \
      xpra start :100 --daemon=no --start-child=mailhub-thunderbird --exit-with-children=no \
        --html=off ${MAILHUB_XPRA_OPTS:-} || true
    echo "mailhub-desktop: xpra session ended; starting it again in 5 s" >&2
    sleep 5
  done
) &
exec /usr/sbin/sshd -D -e
