<!-- man: pod-mail-fetch 7 the fetcher: outside IMAP accounts into the hub -->
# Fetching mail from outside accounts

Python 3.14, standard library only. One thread per account and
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

Accounts can also be kept one per file in `accounts.d/*.toml` next to
`fetch.toml` (the admin interface writes them there); `fetch.toml` itself is
then optional. The fetcher watches both, and the accounts' password files,
and restarts itself within a few seconds of a change; a change that does not
validate is logged and the running configuration is kept.

Known limit: if the store refuses a message (for example an unknown user),
that folder retries it and stops advancing until it is fixed; nothing is lost.

Accounts are added in the admin interface ([admin.md](admin.md)), which
also relays accounts from the desktop's Thunderbird without any setup at the
provider.
