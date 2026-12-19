# pod-mail

A containerized mail hub: collect mail from many outside accounts into local
Maildir users, filter it with Sieve, and serve it back out over IMAP (and, in
later steps, webmail and a remote Thunderbird). It is the base for the
SimGuru email agent and for other mail-driven tools.

## Status

| Step | What | State |
|---|---|---|
| 1 | Store (Dovecot 2.4 + Sieve), push fetcher, test harness | **done** |
| 2 | Outgoing through the Comcast relay with DKIM; optional SMTP/SMTPS intake; DNS tools | next |
| 3 | Webmail (Roundcube), Thunderbird over Xpra, HTTPS front door | |
| 4 | Attachments split out, served over HTTPS by message id | |
| 5 | Thunderbird/FiltaQuilla filter rules converted to Sieve | |
| 6 | Catch-all for the HE alias domains, migration off HE | |
| 7 | SimGuru email agent (drafts replies, never sends) | |

## Parts

**store/**: Dovecot 2.4 with Pigeonhole Sieve. One Maildir per user at
`/srv/mail/<user>/Maildir`. Listens on 143 (IMAP), 24 (LMTP), 4190
(ManageSieve). Site configuration is mounted at `/etc/mailhub`:

- `users`: passwd-file, one line per user:
  `name:{SHA512-CRYPT}hash:5000:5000::/srv/mail/name::`
  (make a hash with `podman exec <store> doveadm pw -s SHA512-CRYPT`).
- `sieve/before.sieve`: runs first for every user (optional).
- `sieve/users/<user>.sieve`: installed as that user's active script on start.
  Users can also manage their own scripts over ManageSieve.

IMAP is plain text for now and must stay on the private network; TLS comes
with the front door in step 3.

**fetcher/**: Python 3.14, standard library only. One thread per account and
folder: import what is new, then wait with IMAP IDLE (push) or poll. Each
message goes over LMTP to a store user chosen by the account (`deliver =
"<user>"`) or by the address it was sent to (`deliver = "route"`, the
catch-all/alias funnel in `[routes]`). It prepends `X-Mailhub-Account`,
`X-Mailhub-Recipient` and `X-Mailhub-Source` so Sieve can file by them.
Progress is kept per folder by UIDVALIDITY/UID in `/state/fetch.sqlite`; the
same Message-ID is delivered to a user only once (aliases funnelling one
message twice). Every delivery appends a JSON event to `/state/events.jsonl`,
and can POST it to webhooks or feed it to a command. Passwords are read from
files (`password_file`, normally Podman secrets) and never logged. See
`fetcher/config.example.toml`.

Options per account: `tls` (ssl/starttls/none), `folders`, `after`
(keep: leave mail on the outside server, unread; delete: remove once
delivered), `initial` (new: only mail arriving from now; all: import the
existing mail too), `idle`, `poll_seconds`.

Known limit: if the store refuses a message (for example an unknown user),
that folder retries it and stops advancing until it is fixed; nothing is lost.

## Test

    bash test/run-step1.sh        # KEEP=1 leaves the test containers running

It builds both images, starts a fake outside IMAP server, a store and the
fetcher on a private Podman network, and checks: first-run import, push
delivery, routing, Sieve filing, duplicate suppression, headers, events,
the outside copy left unread, restart without re-delivery, and IMAP on
127.0.0.1:10143.

## Licence

GNU General Public License v3; see LICENSE.
