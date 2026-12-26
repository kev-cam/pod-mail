<!-- man: pod-mail 7 a containerized mail hub -->
# pod-mail

A containerized mail hub: collect mail from many outside accounts into local
Maildir users, filter it with Sieve, and serve it back out over IMAP (and, in
later steps, webmail and a remote Thunderbird). It is the base for the
SimGuru email agent and for other mail-driven tools.

## Status

| Step | What | State |
|---|---|---|
| 1 | Store (Dovecot 2.4 + Sieve), push fetcher, test harness | **done** |
| 1b | Peer sync: several hubs, and an existing Dovecot server, kept identical (two-way or pull) | **done** |
| 1c | Admin web interface: mail users and outside accounts | **done** |
| 2 | Outgoing through the Comcast relay with DKIM; optional SMTP/SMTPS intake; DNS tools | next |
| 3 | Thunderbird over Xpra (**done**); webmail (Roundcube), HTTPS front door | part |
| 4 | Attachments split out, served over HTTPS by message id | |
| 5 | Thunderbird/FiltaQuilla filters run on the hub (**done**); replies sent through Thunderbird (**done**) | **done** |
| 6 | Catch-all for the HE alias domains, migration off HE | |
| 7 | Mail agent: Claude answers mail a filter tags Agent, adds its own rules (Claude Code with the owner's subscription) | **done** |

## Getting started

    git clone https://github.com/kev-cam/pod-mail && cd pod-mail
    deploy/install.sh ~/mailhub-site --start

Run it as the ordinary user the hub belongs to. It prints the address of
the admin pages, whose first page asks whether this is a new hub, a hub
restored from a backup, or a mirror of another hub. Details:
[docs/install.md](docs/install.md).

## Documents

The same documents are installed as manual pages (`man pod-mail`) and are
the admin pages' **Help**.

| Document | Manual page | About |
|---|---|---|
| [docs/install.md](docs/install.md) | pod-mail-install(8) | installing, updating, settings |
| [docs/site-files.md](docs/site-files.md) | pod-mail-site(5) | the site directory and the volumes |
| [docs/admin.md](docs/admin.md) | pod-mail-admin(7) | the admin web interface |
| [docs/backup.md](docs/backup.md) | pod-mail-backup(7) | backups, restoring, mirrors |
| [docs/store.md](docs/store.md) | pod-mail-store(7) | the store: Dovecot, users, Sieve |
| [docs/fetching.md](docs/fetching.md) | pod-mail-fetch(7) | fetching from outside accounts |
| [docs/filters.md](docs/filters.md) | pod-mail-filters(7) | Thunderbird filters run on the hub |
| [docs/agent.md](docs/agent.md) | pod-mail-agent(7) | the mail agent, approval, link expansion |
| [docs/desktop.md](docs/desktop.md) | pod-mail-desktop(7) | the Thunderbird desktop |
| [docs/peers.md](docs/peers.md) | pod-mail-peers(7) | peer sync |
| [docs/testing.md](docs/testing.md) | pod-mail-testing(7) | the tests |

## Parts

- `store/`: Dovecot 2.4 and Sieve; the same image runs the admin
  interface, the filters and the agent's store side, and peer sync.
- `fetcher/`: outside IMAP accounts into the store.
- `desktop/`: Thunderbird, Chromium and the agent's desktop side, in our
  TightVNC (or Xpra), over ssh.
- `backup/`: backups and restores (restic), run by `deploy/hubctl.sh`.
- `deploy/`: `install.sh`; `hubctl.sh`, the host's side of backups; and
  `mdlite.py`, which makes the manual pages and the Help pages from these
  documents.
- `docs/`: these documents; `test/`: the tests.

## Licence

GNU General Public License v3; see LICENSE.
