<!-- man: pod-mail-install 8 install, update and run a pod-mail hub -->
# Installing a hub

    deploy/install.sh SITE_DIR [--start] [--admin NAME]
    deploy/install.sh ~/mailhub-site --start          # first install, and after a git pull

Run it as the ordinary user the hub belongs to, logged in as that user
(ssh, or `machinectl shell NAME@`; `su`/`sudo` give no systemd user session),
never as root. It checks for Podman 4.4+, subordinate uids in /etc/subuid
and a user session, and turns on linger (or says how). On a first install
it prints a one-time link to http://127.0.0.1:10180/setup where the first
admin is set up in the browser. (`--admin NAME` does that on the command
line instead: adds NAME to `admin.toml` and asks for its mail password.)

It builds the images and installs them as rootless Podman Quadlet services of
the current user (`systemctl --user`) on a private network `mailhub`:
`mailhub-store`, `mailhub-fetch`, `mailhub-admin`, plus `mailhub-peersync`
when SITE_DIR has a `peers.toml`. A missing `users` file, `accounts.d/` and
`admin.toml` are created empty. It refuses to install when a secret named in
`peers.toml` or `fetch.toml` is missing or a config does not validate, and it
never reads a secret. IMAP is published on 127.0.0.1:10143
(`MAILHUB_IMAP_PUBLISH`), IMAP over TLS only where `MAILHUB_IMAPS_PUBLISH`
says, the admin interface on 127.0.0.1:10180
(`MAILHUB_ADMIN_PUBLISH`; empty for none), and `mailhub-desktop` on
127.0.0.1:2222 (`MAILHUB_DESKTOP_PUBLISH`; empty for none), with your own
public keys copied into its key list (`MAILHUB_LOCAL_KEYS`). Stop everything with
`systemctl --user stop mailhub-desktop mailhub-admin mailhub-fetch mailhub-peersync mailhub-store`.

## First run

The first page of a new hub asks what it is to be: a new hub, a hub
restored from a backup, or a mirror of another hub
([backup.md](backup.md)). A new hub's first admin is set up in the browser
([admin.md](admin.md)).

## Settings

`deploy/install.sh` reads these from its environment, each run:

- `MAILHUB_IMAP_PUBLISH`: where IMAP is published (default `127.0.0.1:10143`;
  empty: not published).
- `MAILHUB_IMAPS_PUBLISH`: where IMAP over TLS is published for other
  machines, e.g. `192.168.1.20:10993` (default empty: not published). The
  store makes a self-signed certificate for this host's name and that address.
- `MAILHUB_ADMIN_PUBLISH`: where the admin interface is published (default
  `127.0.0.1:10180`; empty: no admin interface).
- `MAILHUB_ADMIN_URL`: the admin interface's address in the agent's requests
  for approval by email, when people reach it another way (a proxy, say) than
  `MAILHUB_ADMIN_PUBLISH`.
- `MAILHUB_DESKTOP_PUBLISH`: where the Thunderbird desktop's ssh is published
  (default `127.0.0.1:2222`; empty: no desktop).
- `MAILHUB_DESKTOP_SERVER`: the desktop's session: `auto` (the default: our
  TightVNC, `Xtightvnc -xpra`, when the image has it, else Xpra), `tightvnc`
  or `xpra`.
- `MAILHUB_VNC_GEOMETRY`: the TightVNC session's screen (default `2560x1440`).
- `MAILHUB_XPRA_HOSTS`: more find-xpra `hosts.d` directories to list the
  desktop in (it always goes in your own). Not needed where net-mgr runs on
  this machine: it tracks the hub's containers (`net-show --containers`),
  and find-xpra lists the desktop from there, on other machines too.
- `MAILHUB_LOCAL_KEYS`: files to copy desktop keys from (default
  `~/.ssh/*.pub ~/.ssh/authorized_keys`; `none`: none).
- `MAILHUB_EXPAND_BROWSER`: the DevTools port of a Chromium of yours, running
  on this machine with `--remote-debugging-port=PORT`, for link expansion to
  use instead of the desktop's own (kept in `SITE/expand-browser`; `none`:
  back to the desktop's). It is reached through a socket in `SITE/cdp`, not a
  network.
- `MAILHUB_NAME`: prefix for units, containers and volumes (default `mailhub`).
- `MAILHUB_IMAGE_TAG`: the tag of the images it builds and runs (default
  `latest`; the tests use their own).
- `MAILHUB_BACKUP_TIME`: when the nightly backup runs (default `03:30`,
  local time).
- `MAILHUB_BACKUP_DIRS`: directories on this machine (a second disk, a
  network share) that backups may be kept in, colon-separated (default
  none); see [backup.md](backup.md).
- `MAILHUB_VAULT_PUBLISH`: where the vault, which keeps other hubs' backups
  and makes this hub a mirror of one, is published for them (default:
  `MAILHUB_IMAPS_PUBLISH`'s address, port 10022; empty: no vault); see
  [backup.md](backup.md).
- `MAILHUB_VAULT_ADDRESS`: the name or address other hubs reach the vault
  at, put in its pairing codes (default: the published address, or this
  host's name when that is `0.0.0.0`).

## Updating

After a `git pull`, run `deploy/install.sh SITE_DIR --start` again: it
rebuilds the images and restarts the services; the site directory and the
volumes are kept.

## Manual pages and help

It installs these documents as manual pages under `~/.local/share/man`
(`man pod-mail`; `man` finds them when `~/.local/bin` is on your `PATH`, or
with `MANPATH=~/.local/share/man:`) and as the admin interface's **Help**.

## Files

The site directory is described in [site-files.md](site-files.md). The
services are Quadlet files in `~/.config/containers/systemd/`, and the
backup timer and the host's request handler (`NAME-backup.timer`,
`NAME-ctl.path`) are in `~/.config/systemd/user/`. The rest of a hub's own
files are in `~/.local/share/pod-mail/NAME/`: the documents as Help,
`hubctl.sh` (the host's side of backups) with its settings, the manifest
of what was installed, and `ctl/` (requests, status, the backup log).
