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
- **Another hub**: its vault keeps this hub's backups, encrypted with the
  password here, so that hub cannot read them (unless it is a mirror:
  below). On the other hub, **Backup → Make a pairing code**; here,
  **Another hub**, paste the code. See *Other hubs' backups* below.

The page shows each destination's last backup (its size, the files, what
was new), the last check, **Snapshots** (the list), **Check**, **Turn
off** and **Remove** (the backups already made stay where they are). While
a destination fails, or has had no backup for two days, every admin page
says so and the admins are mailed once a day, in their hub INBOX.

## The restore drill

On the first of each month (at the backup time, within two hours), and
whenever **Drill** is pressed, each destination's newest snapshot is
restored into a scratch directory, never into the hub, and checked: the
mail, the site directory and the manifest are in it, and its messages are
counted beside the hub's own. The Backup page shows the last drill; a
failed one is shown on every page and mailed to the admins, as a failed
backup is. The scratch copy is removed afterwards (it needs room for one
copy of the hub, for a while).

## Restoring

A snapshot can be restored in two places:

- **On a running hub:** **Backup** → *Snapshots* → tick *replace this hub
  with it* → **Restore**. Use it to go back to how the hub was.
- **On a new machine** (the old one lost, or moving): install a hub
  (`deploy/install.sh ~/mailhub-site --start`, [install.md](install.md)),
  open the admin pages and sign in as `admin`, password `admin`. The first
  page asks what the hub is to be: under **Restored from a backup**, give the
  destination (the same R2 bucket, directory or hub) and its password, choose
  a snapshot from the list, and **Restore**.

A restore:

1. takes a snapshot of the hub as it is first (if it has any mail), marked
   *before a restore* in the list, so that a restore can itself be undone
   (restore that snapshot). These are kept apart from the daily backups:
   they do not count as a day's backup, so none of those is pruned for
   them;
2. stops the hub's services;
3. puts the snapshot's volumes and site directory in place of the hub's.
   The site directory as it was is kept in
   `~/.local/share/pod-mail/NAME/ctl/before-restore-TIME/`. This machine's
   own desktop keys still open the desktop, and its backup destinations
   that the snapshot does not have are kept;
4. sets aside the work the snapshot had queued for the desktop (replies
   to send, links to expand, actions on sites), in the spool's
   `held/TIME/`: the old hub may have done it since;
5. starts the hub again, **on hold**.

The admin pages are away for a minute or two meanwhile; then sign in as an
admin *of the restored hub* (its mail users and passwords are the old
hub's).

### On hold

While a hub is on hold (the file `SITE/hold`), it fetches nothing from the
outside accounts, peer sync is off, and the desktop is not started (so its
Thunderbird and the agent neither fetch nor send); every admin page says so
and why. Mail already in the hub can be read over IMAP. This is so that
the restored hub does not do what the old one may still be doing: **stop
the old hub before you resume this one.** Then check the hub and press
**Resume**.

The restored hub runs with the settings `deploy/install.sh` was given on
this machine. Those of the old one are in the snapshot's manifest
(`ctl/restored-manifest.json`), to install again with if wanted.

## Other hubs' backups

A hub can keep other hubs' backups in its **vault**: a container of its own
(`NAME-vault`) that takes them over ssh, sftp only, each hub in a directory
of its own that it cannot leave, signed in with a key; no shell and no
forwarding. `deploy/install.sh` installs it when the hub is published for
other machines (`MAILHUB_IMAPS_PUBLISH`'s address, port 10022), or where
`MAILHUB_VAULT_PUBLISH` says; `MAILHUB_VAULT_ADDRESS` is the name the
other hubs reach it by, if not that address ([install.md](install.md)).

To pair two hubs, with nothing to type on either machine:

1. on the hub that keeps the backups, **Backup → Make a pairing code**,
   for a hub that *keeps its backups here* or that *is mirrored here*.
   The code works once, for an hour. It holds the vault's address, its
   host key's fingerprint and a one-time token;
2. on the hub to back up, **Backup → Another hub**: a name, the code, and
   the backup password (or *make one for me*). That hub checks that the
   vault's host key is the one in the code, makes a key of its own, hands
   it over with the token, and backs up.

The vault's hubs are listed on its Backup page: when each last sent a
backup, its snapshots, its size. **A new code for it** lets the same hub
pair again (from a new machine, to restore its backups there: **Another
hub** on its first page, with that code).

## Mirrors

A hub that pairs as a mirror (*is mirrored here*) also hands its backup
password to the vault, so that the vault's hub can restore its backups and
be its **standby**: a copy of it, kept on hold, ready to take over.

- To make a new hub the standby of a running one: on the new hub's first
  page, **A mirror of another hub → Make a pairing code for the other hub**;
  on the running hub, **Backup → Another hub** with that code. The new hub
  restores each of the running hub's backups as they come (it looks every
  15 minutes; **Restore its newest now** on its Backup page does it at
  once). On a hub already in use, **Be its standby** next to the mirrored
  hub does the same, and replaces this hub with that one.
- While a hub is a standby, it is on hold (*On hold*, above), makes no
  backups of its own (its site directory is the other hub's) and says so on
  every page.
- **Promote** makes the standby the hub in use: first **stop the other
  hub**, then tick that it is stopped and press **Promote**. The hold is
  lifted, and the hub fetches, syncs and backs up from then on, to the other
  hub's destinations (which it now has).
