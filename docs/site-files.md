<!-- man: pod-mail-site 5 a pod-mail hub's site directory and volumes -->
# The site directory and volumes

The site directory (`SITE_DIR`, given to `deploy/install.sh`) holds the
hub's configuration; it is mounted as `/etc/mailhub`. Volumes hold the rest.

## Site directory

- `users`: passwd-file of mail users (see [store.md](store.md)); may start
  empty.
- `admin.toml`: `admins = ["name", ...]`, the mail users who may use the
  admin interface; `default_admin`, `trust_desktop`, `ssh_signin`.
- `fetch.toml`: optional, fetcher settings and hand-written accounts
  (`fetcher/config.example.toml`).
- `accounts.d/`: the outside accounts added in the admin interface, one file
  each.
- `peers.toml`: optional, peers to sync with (`store/peers.example.toml`,
  [peers.md](peers.md)).
- `sieve/`: optional, Sieve scripts.
- `rules/`: the users' Thunderbird filters, their logs and the agent's rules
  ([filters.md](filters.md)).
- `agent/`: the users' mail-agent settings and job registers
  ([agent.md](agent.md)).
- `relay/`: the Thunderbird relay's settings.
- `desktop-keys/`: the ssh keys that may open the Thunderbird desktop:
  managed in the admin interface; each install copies in your own public
  keys (`~/.ssh/*.pub` and the plain lines of `~/.ssh/authorized_keys`),
  except keys removed in the interface.
- `setup/`: the one-time setup key and the ssh sign-in link key.
- `tls/`: the store's certificate, when IMAP over TLS is published.
- `google.toml`: the hub's own Google OAuth client ID.
- `expand-browser`, `cdp/`: link expansion in a browser of yours.
- `backup.toml`: the backup destinations ([backup.md](backup.md)); their
  passwords and keys are in the secrets volume.

Passwords named in `peers.toml` or `fetch.toml` as `/run/secrets/<name>` are
Podman secrets; create them yourself, for example
`printf '%s' 'THE-PASSWORD' | podman secret create <name> -`.
`deploy/install.sh` never reads or prints a secret's value. Passwords
entered in the admin interface go into the secrets volume, never the site
directory.

## Volumes

| Volume | Holds |
|---|---|
| `mailhub-mail` | the users' Maildirs |
| `mailhub-secrets` | the outside accounts' passwords and tokens, the backup passwords |
| `mailhub-fetch-state` | what has been fetched from each account |
| `mailhub-spool` | work passed between the store, the admin service and the desktop |
| `mailhub-desktop-home` | the desktop's Thunderbird and Chromium profiles |
| `mailhub-desktop-hostkeys` | the desktop's ssh host keys |
| `mailhub-vault` | other hubs' backups, and the vault's host key (only with a vault; not in this hub's own backups) |

(With `MAILHUB_NAME`, its value in place of `mailhub`.)
