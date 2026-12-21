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
(
  while :; do
    if [ -s /etc/mailhub-setup/token ]; then
      cmp -s /etc/mailhub-setup/token /run/user/1000/mailhub-setup-token \
        || install -o tb -g tb -m 600 /etc/mailhub-setup/token /run/user/1000/mailhub-setup-token
    else
      rm -f /run/user/1000/mailhub-setup-token
    fi
    sleep 3
  done
) &
(
  while :; do
    rm -f /tmp/.X100-lock /tmp/.X11-unix/X100
    runuser -u tb -- env HOME=/home/tb USER=tb XDG_RUNTIME_DIR=/run/user/1000 BROWSER=firefox-esr \
      xpra start :100 --daemon=no --start-child=mailhub-thunderbird --start="mailhub-admin-ui --if-setup" \
        --exit-with-children=no \
        --html=off ${MAILHUB_XPRA_OPTS:-} || true
    echo "mailhub-desktop: xpra session ended; starting it again in 5 s" >&2
    sleep 5
  done
) &
exec /usr/sbin/sshd -D -e
