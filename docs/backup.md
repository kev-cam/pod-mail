<!-- man: pod-mail-backup 7 backups, restoring and mirrors of a pod-mail hub -->
# Backups, restoring and mirrors

A hub keeps everything worth keeping in its volumes and its site directory
([site-files.md](site-files.md)). The containers and images are not backed
up: they are built again from this repository, at the commit the backup
names.

## What is backed up

- the mail (`mailhub-mail`);
- the outside accounts' passwords and tokens, and the backups' own
  passwords (`mailhub-secrets`);
- what has been fetched from each account (`mailhub-fetch-state`), so that
  a restored hub does not fetch it all again;
- the work in progress between the store, the admin service and the
  desktop (`mailhub-spool`);
- the desktop's home (`mailhub-desktop-home`): Thunderbird's and Chromium's
  profiles, without their caches;
- the desktop's ssh host keys (`mailhub-desktop-hostkeys`), so that ssh
  clients see the same machine after a restore;
- the site directory, without the one-time setup key;
- a manifest: the pod-mail commit, the TightVNC commit, the hub's name, its
  host and the settings `deploy/install.sh` was given.

## How

Backups are [restic](https://restic.net/) repositories: encrypted with a
password of the destination's own, deduplicated (Maildir keeps a message a
file, so a night's backup is about the size of the night's mail), and kept
as snapshots: the last 7 days, 4 weeks and 12 months. A part of each
repository's data (5%) is read back and checked every week.

They run every night (`MAILHUB_BACKUP_TIME`, default 03:30, plus up to 15
minutes) from a systemd user timer, `mailhub-backup.timer`, and whenever
**Back up now** is pressed on the admin interface's **Backup** page. The
desktop is paused for the few seconds its home is read, so that the
profiles' databases are copied between writes.

The admin service runs in a container and can only ask: it writes a
request into `~/.local/share/pod-mail/NAME/ctl/requests/`, which a systemd
path unit (`mailhub-ctl.path`) hands to `hubctl.sh` on the host. Each
request is checked (an action it knows, a destination there is, a snapshot
id) before anything is done. The work is done in the `mailhub-backup`
image, with the volumes mounted read-only; the destinations' passwords and
keys are read from the secrets volume there and given to restic in its
environment, never on a command line, in a log or on a page. The store,
which reads outside mail, cannot write requests.

## Destinations

Each destination is added on the **Backup** page with its own password
(at least 12 characters; or *make one for me*, shown once). **Keep the
password somewhere outside the hub**, in a password manager or on paper:
the copy in the hub is lost with the hub, and without it the backups cannot
be read.

- **Cloudflare R2, or another S3 service.** In Cloudflare's dashboard:
  R2 → *Create bucket*; then *Manage API tokens* → *Create API token*,
  with *Object Read & Write* on that bucket. It shows the access key ID, the
  secret access key and the endpoint
  (`https://ACCOUNT-ID.r2.cloudflarestorage.com`), which go into the form.
  A private S3 server (MinIO, Garage, rclone) whose certificate is signed by
  a CA of its own is given that CA's certificate.
- **A directory on the hub's machine**: a second disk, or a network share.
  Only the directories `deploy/install.sh` was given in
  `MAILHUB_BACKUP_DIRS` (colon-separated) can be chosen.
- **Another hub** (its vault: see Mirrors below).

The page shows each destination's last backup (its size, the files, what
was new), the last check, **Snapshots** (the list), **Check**, **Turn
off** and **Remove** (the backups already made stay where they are). While
a destination fails, or has had no backup for two days, every admin page
says so and the admins are mailed once a day, in their hub INBOX.

## Restoring

(To come.)

## Mirrors

(To come.)
