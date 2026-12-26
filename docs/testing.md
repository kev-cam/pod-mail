<!-- man: pod-mail-testing 7 pod-mail's tests -->
# Tests

Each test builds the images it needs, runs its containers under names of its
own on a private network, and removes them afterwards (`KEEP=1` leaves them
running). They need rootless Podman, as the hub does.

    bash test/run-step1.sh        # KEEP=1 leaves the test containers running

It builds both images, starts a fake outside IMAP server, a store and the
fetcher on a private Podman network, and checks: first-run import, push
delivery, routing, Sieve filing, duplicate suppression, headers, events,
the outside copy left unread, restart without re-delivery, and IMAP on
127.0.0.1:10143.

    bash test/run-peers.sh        # peer sync

Two hubs, each with a peersync sidecar, and `test/nas3sim` (Dovecot 2.3,
system user `kev` mapped to the hubs' `kc`). Checks: the first sync merges
mailboxes that exist on both sides, delivery and read marks spread to every
peer, changes made on the 2.3 server arrive with the timer, deletes spread,
unmapped users stay off that server, the peer login is no hub user, the hubs
carry on while a peer is down and it catches up afterwards, a restart does
not repeat the full sync, and all three end identical.

    bash test/run-pull.sh         # one-way pull from a server

One hub pulling from `test/nas3sim`. Checks: the first pull makes an exact
copy (folders, flags) even while the server is down at first, the hub's
earlier mail is kept aside, changes on the server arrive, changes on the
hub are undone, and the server's files are never touched.

    bash test/run-admin.sh        # admin web interface

A store, the admin interface and the fetcher sharing one site directory,
and a fake outside server. Checks: sign-in (wrong password, non-admin,
CSRF, cross-site), adding a user and its immediate IMAP login, invalid names
and short passwords refused, password change, *Test and save*, adding an
account and the fetcher picking it up (waiting mail and push), the password
file's mode and owner, switching an account off, the delete guards, deleting
an account and a user, the command-line `passwd`, desktop keys (fingerprints
as ssh-keygen gives them, duplicates, private keys, options, short RSA and
bad data refused, comments escaped, removal remembered), the Rules page, the
Agent page (settings, the desktop's reports, *Sign in Claude*, drafts sent as
edited or discarded, the agent's rules deleted), and no password in any
log or site file.

    bash test/run-setup.sh        # first admin in the browser

Two hubs: one whose `admin.toml` names an admin with no password, one with
none listed. Checks: the one-time key (mode 600, in the log, pointed to by
the sign-in page), the page refused without it, with a wrong one and
cross-site, only a listed name accepted (or, with none listed, a valid name
added to `admin.toml` with the rest of the file kept), short passwords
refused, signed in at once, the mail login working, the key gone and the
link dead after use (a used key cannot reset the password), no password in
the log, and no key made when an admin exists.

    bash test/run-tbfilters.sh    # the filters in the desktop's Thunderbird editor

Without containers: the store's copy for the desktop (folders pointed at
the Hub filters account, the user's mailboxes listed, none made), the
desktop's account (added, folders made, filters put in, nothing done when
unchanged, an edit there left alone, a change on the hub brought in with the
old copy kept, a user gone taken away, the relay's profile editor leaving it
be), and the admin service copying an edit back, once.

    bash test/run-rules.sh        # Thunderbird filters on the hub

First without containers, on made-up filters as Thunderbird writes them:
quoted values with commas and parentheses, FiltaQuilla's header and subject
regular expressions (case-insensitive, `Re:` taken off), address matching
(negative tests hold for every address), size, custom headers, disabled and
manual-only filters, and the order of actions (move last, Stop execution).
Then in a store: delivered mail moved, copied, marked read, as junk and
flagged at once; mail from before the filters left alone; the user's log;
`check`, `test` (nothing changed) and `apply`.

    bash test/run-send.sh         # replies sent by Thunderbird

The desktop with a Thunderbird profile whose account sends through a test
SMTP server (`test/smtpsink.py`). Checks: the add-on loads on the first
start and asks for work, the queue refuses requests without the add-on's
header, a queued message is sent by Thunderbird from the relayed account's
identity (or the identity named by `from`) to the right recipient, a
message for a user with no relayed account fails with the reason, and the
status counts.

    bash test/run-expand.sh       # expanding links

A store and a desktop sharing the spool, the desktop's Chromium reading a
made-up site (`test/fakesite.py`) and `test/fakeclaude.py` in place of
Claude Code. Checks: a message tagged Expand is put back with the post, its
author and its comment at the top, the message as sent attached, its flags
kept, not doubled and not filtered again (two links to one page make one
section); when the page's layout changes, Claude's new script is tried,
kept with why it was written, and the message expanded, Claude having been
shown the failure and the page's outline, with no tools; a script that uses
the network is refused and the message left as it was; a page that wants a
sign-in leaves the message waiting, says so, opens the sign-in page, and
the message is expanded once signed in.

    bash test/run-agent.sh        # the mail agent

A store and a desktop sharing the spool, with `test/fakeclaude.py` in place
of Claude Code. Checks: mail tagged Agent is queued and waits while Claude
Code is not signed in; once signed in, the reply (to the sender, threaded
on the message) goes to the send queue, Claude's tag is set, and the log
says so; Claude Code is run with no tools and the JSON form, the prompt
holding the instructions and the message; lists, old mail, the user's own
address, a sender already answered, no-reply and automatic mail are never
answered; Claude's new rule is added and decides the next such message
without asking Claude; drafts (Claude unsure, or Agent-draft) wait and are
not sent; a rule catching nearly everything is refused; three failures are
logged; a user without agent settings is left alone.

    bash test/run-desktop.sh      # Thunderbird over Xpra/ssh (TightVNC; MAILHUB_TEST_DESKTOP_SERVER=xpra for Xpra's)

A store, the desktop with a mounted desktop-keys directory, and an Xpra
client in a third container. Checks: `deploy/desktop-keys.sh` copying a key
once, skipping keys with options and removed keys; key login and
Thunderbird running in the session; other keys, root and passwords refused;
a key added or removed (file replaced, as the admin UI does) takes effect at
once; forwarding refused; the store reachable; a real
Xpra client attaching over ssh and being shown Thunderbird's window;
Thunderbird restarting after it is closed; host key and profile kept across
a restart.

    bash test/run-backup.sh       # backups, end to end

A hub installed with `deploy/install.sh` beside any other (`MAILHUB_NAME=mhbk`,
ports of its own, images tagged `dev`), and an S3 server (rclone's) whose
certificate is signed by a CA of its own. Through the admin pages: a local
destination and an S3 one, Back up now, Snapshots, Check, Remove. Checks:
the repositories made, the snapshot holding the mail, the site and the
manifest but not the caches or the setup key, the desktop running again
afterwards, bad requests refused, no password in a log, status or site
file, the secrets 0400 and root's, a stale backup mailed to the admins once
a day and shown on every page, the nightly timer set.
`MHBK_DESKTOP=` (empty) leaves the desktop out.

    bash test/run-restore.sh      # restoring, end to end

The same hub, with a local destination: the first page offered, a
restore drill (Drill), two backups with the mail and the desktop changed between them, the first
restored from the Backup page; then the hub removed altogether, installed
again from nothing and restored from the first page (the snapshot taken
before the first restore: the restore undone). Checks: the mail, the
desktop's home and its ssh host key as they were in the snapshot, the mail
users' and admins' passwords the old hub's, Restore refused without the
tick, the hub on hold (no fetching, the desktop off, a job queued for the
desktop set aside) and saying so on every page until Resume, the snapshot
before the restore taken and not pruned with the daily ones, the site
directory as it was kept aside. `KEEP=1` leaves the hub installed.

    bash test/run-vault.sh        # another hub's vault, and mirrors

Two hubs: A, and B with a vault published on this machine's address.
B's pairing code; A pairs with it and backs up there; then B, still new,
makes a mirror code on its first page, A pairs as a mirror, and B becomes
its standby. Checks: a code works once; a code whose host key is not the
vault's is refused; B cannot read a hub's backups that is not a mirror;
the vault's user gets sftp in its own directory only, no command and no
forwarding; the pairing user needs a good code; the standby restores A's
backup and its newer one, on hold, with A's mail and users, makes no
backups and shows no backup warnings, says so on every page with Promote;
Promote refused without the tick, then the hold lifted.

    bash test/run-docs.sh         # the documents

The documents converted in the store image as `deploy/install.sh` does it.
Checks: a manual page and a Help page for every document, the manual pages
formatted without warnings, every link between documents leading to one,
the admin service serving the Help index and pages without a sign-in and
refusing names it does not have, and no script in the pages.
