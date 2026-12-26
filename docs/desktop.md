<!-- man: pod-mail-desktop 7 the Thunderbird desktop over TightVNC, Xpra and ssh -->
# The Thunderbird desktop

Thunderbird in an Xpra session, for reading the hub's mail
from anywhere with an Xpra client over ssh:

    xpra attach ssh://tb@127.0.0.1:2222/                                # on the host
    xpra attach ssh://tb@127.0.0.1:2222/ --ssh="ssh -J dkc@host"        # from elsewhere

- The session runs in our TightVNC
  ([kev-cam/TightVNC](https://github.com/kev-cam/TightVNC), built into the
  image at a pinned commit): `Xtightvnc :100 -xpra`, one X server two ways, with XFIXES, RENDER (anti-aliased text, alpha), DAMAGE, Composite (a compositing manager runs on it) and XKB (layouts: setxkbmap).
  Xpra clients (the stock one, or xpra-tools' `xpra-view`) attach to it as
  above and are shown its windows one by one; a VNC viewer is shown the
  whole desktop through an ssh tunnel to its VNC port, which listens in the
  desktop only and has no VNC password (the ssh key is the way in):

      ssh -p 2222 -N -L 5900:127.0.0.1:5900 tb@127.0.0.1             # then a viewer on localhost:5900

  The screen is 2560x1440 (`MAILHUB_VNC_GEOMETRY`); with no window manager
  the server keeps windows side by side, so all of each one reaches an Xpra
  client. `MAILHUB_DESKTOP_SERVER=xpra` (to `deploy/install.sh`) runs a stock
  Xpra server instead, as does an image whose TightVNC did not build (the
  build's log is kept in `/usr/local/share/doc/mailhub/`); the desktop says
  which in `/run/mailhub-desktop-server`.
- The login is `tb`, by ssh key only (no passwords, no root, no
  forwarding but the VNC tunnel above), and `signin` for admin sign-in links (below). The keys are the hub's own list,
  `SITE/desktop-keys/authorized_keys`, managed under *Desktop keys* in the
  admin interface (which shows SHA256 fingerprints and refuses private keys,
  keys with options and RSA under 2048 bits). The directory is mounted
  read-only and read at every login, so a change applies at the next
  sign-in. A key there does not open the host's own sshd.
- `deploy/install.sh` copies in the host user's public keys each run
  (`~/.ssh/*.pub` and the plain lines of `~/.ssh/authorized_keys`; a line
  with options is skipped; `MAILHUB_LOCAL_KEYS` names other files, or
  `none`). A key removed in the admin interface is listed in
  `desktop-keys/removed` and not copied in again.
- The same keys sign in to the admin pages without a password, in two ways,
  each on unless turned off under *Desktop keys* (`trust_desktop` and
  `ssh_signin` in `admin.toml`). Such a sign-in is as the first admin
  listed in `admin.toml` that is a mail user.
  - **Trust the desktop:** a page opened in the desktop (its Chromium or
    Firefox) is signed in at once: the way into the desktop was a key.
    Anything running there (Thunderbird, the mail agent, a web page) can
    then reach the admin pages too; turn it off if that matters.
  - **A one-time link over ssh:**
    `ssh -p 2222 -L 8080:admin:8080 signin@HOST` with a desktop key prints
    a link to <http://127.0.0.1:8080/>, good once for five minutes, and
    keeps that tunnel to the admin pages open until Ctrl-C. The `signin`
    login runs only that (no shell, forwarding to `admin:8080` only); the
    key that signs the links is in `SITE/setup/ssh-link.key`, which in the
    desktop only `signin` can read, not `tb`. The link names the key that
    made it, and stops working when that key is removed.
  The same login also forwards to the hub's IMAP (`-L 1143:store:143`), so
  a mail client on another machine reads the hub with a desktop key and
  its mail password; *Users → Mail setup* gives each user's settings (over
  the network with TLS, in the desktop, on the host, and through that
  tunnel).
  The *Desktop keys* page lists the keys by their comment (who they are),
  with each one's last sign-in by link, and the `ssh` command for this hub.
- sshd's per-source penalties are off: behind rootless Podman's port
  forwarding every client has the same address, so one client's failures
  would lock everyone out.
- ssh is published on 127.0.0.1:2222 (`MAILHUB_DESKTOP_PUBLISH`); from
  another machine go through the host's own sshd with `-J`, as above.
- Thunderbird is started again when it is closed. Its profile and the ssh
  host keys are kept in volumes. In Thunderbird the hub is IMAP server
  `store`, port 143, no encryption, with your mail login.
- Firefox ESR is the session's browser: links, and web sign-ins such as
  Gmail's OAuth, open as another window of the session (`xdg-open`, the
  `mimeapps.list` defaults, `BROWSER`).
- Xpra comes from xpra.org's repository (Debian 13 does not package it). TightVNC is
  built in its own stage of `desktop/Containerfile` (`TIGHTVNC_REF`; `TIGHTVNC=no`
  leaves it out).
