<!-- man: pod-mail-store 7 the hub's mail store: Dovecot, Sieve and the site's user files -->
# The store

Dovecot 2.4 with Pigeonhole Sieve. One Maildir per user at
`/srv/mail/<user>/Maildir`. Listens on 143 (IMAP), 24 (LMTP), 4190
(ManageSieve). Site configuration is mounted at `/etc/mailhub`:

- `users`: passwd-file, one line per user:
  `name:{SHA512-CRYPT}hash:5000:5000::/srv/mail/name::`
  (make a hash with `podman exec <store> doveadm pw -s SHA512-CRYPT`).
- `sieve/before.sieve`: runs first for every user (optional).
- `sieve/users/<user>.sieve`: installed as that user's active script on start.
  Users can also manage their own scripts over ManageSieve.

- `rules/<user>.dat`: the user's Thunderbird message filters
  (`msgFilterRules.dat`, written by the admin UI's **Rules**), run by
  `mailhub-rules` in the store on every new INBOX message, below.

- `agent/<user>.json`: the user's mail-agent settings (admin UI: **Agent**);
  `rules/<user>.agent.json` the rules the agent added.

Plain IMAP (143) stays inside the hub's pod network and on 127.0.0.1. For
other machines, `MAILHUB_IMAPS_PUBLISH` (e.g. `192.168.1.20:10993`) publishes
IMAP over TLS on the host's network address: the store makes a self-signed
certificate for the host's name and that address (`SITE/tls/`, again when
they change), and *Users → Mail setup* gives the server by name and address
with the certificate's fingerprint to check when Thunderbird asks.

## Mail users

Mail users are not Linux users. Names and password hashes live only in the
`users` file; every Maildir is owned by one service account (vmail, uid 5000)
inside the container. A mail login never opens a shell, and changing one
changes no system password. `/etc/mailhub` must be readable by Dovecot's
auth process (directory 0755; the users file 0644, or 0640 with group dovecot, gid 102 in this image).

## Sieve and filters

Sieve scripts (`sieve/`) run as Dovecot delivers. The Thunderbird filters
the hub runs itself are in [filters.md](filters.md); the mail agent in
[agent.md](agent.md).
