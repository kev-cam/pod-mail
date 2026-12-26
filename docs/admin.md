<!-- man: pod-mail-admin 7 the admin web interface -->
# The admin web interface

(`store/mailhub_admin.py`, the `admin` mode of the store image): a
web interface to add and delete mail users, set their passwords, add,
edit, test, switch off and delete outside IMAP accounts, and manage the ssh
keys that may open the Thunderbird desktop. It needs the site
directory read-write and a secrets volume that the fetcher mounts read-only.

- Users go into the `users` file with a SHA512-CRYPT hash; a new user can
  sign in at once. Deleting a user keeps its mail, and is refused while an
  account still delivers to it.
- Accounts go into `accounts.d/<name>.toml`; the password into
  `/var/lib/mailhub/secrets/<name>` (0400, owned by the fetcher), never into
  the site directory, a page or a log. *Test and save* logs in to the outside
  server, lists its folders and saves the account only if that works (a
  failed test saves nothing; *Save* saves without testing). With OAuth2,
  *Test sign-in* tests without saving. Accounts written in
  `fetch.toml` are shown but not edited.
- Sign-in is with a mail user's own password, checked by an IMAP login to
  the store; only the users in `admin.toml` (`admins = ["kc"]`) get in. Ten
  failures from one address within ten minutes lock that address out for
  up to ten minutes.
  Forms carry a CSRF token and cross-site posts are refused.
- A fresh hub has the admin `admin`, password `admin` (a mail user, added
  to `admin.toml`). Signed in with that password, every page warns; once any
  mail account fetches, every page sends you to **Password** until it is
  changed, and fetching cannot be turned on before then. `default_admin =
  false` in `admin.toml` turns this off, for the setup link below.
- **Accounts → Import from Thunderbird** lists the mail accounts in the
  desktop's Thunderbird profiles (its home is mounted read-only into the
  admin service), or in an uploaded `prefs.js` from any Thunderbird. Only
  settings are read (server, security, login), never Thunderbird's saved
  passwords; **Add…** fills in the new-account form, and the password is
  entered there. POP3 accounts are listed but not imported (the fetcher
  speaks IMAP); OAuth accounts (Gmail) come in with OAuth2.
- **Accounts → Thunderbird relay** gets mail in without any setup at the
  provider: the desktop's Thunderbird, already signed in to its accounts
  (Gmail's OAuth2 included, with Mozilla's own client), keeps each relayed
  account's mail one file per message, and every message it stores is
  delivered to the hub user chosen for the account, into the folder of the
  same name. The admin UI writes `SITE/relay/relay.toml`; the desktop
  (mounted read-only at `/etc/mailhub-relay`) sees it change, stops
  Thunderbird, and `mailhub-relay-apply` switches the account to the
  Maildir message store with offline copies of the last 90 days of every
  folder (the mbox copies it kept before are removed and downloaded again;
  message filters are kept), lists its folder directory in
  `~tb/.mailhub-watch.json`, and Thunderbird starts again; the result
  (`~tb/.mailhub-relay-status`) shows on the page. Thunderbird runs with
  `libmailhub-tbwatch.so` preloaded (`desktop/tbwatch.c`): it defines
  `rename()`/`renameat()`, so it also covers the libraries Thunderbird
  loads later, and notes each message renamed from a folder's `tmp/` into
  `cur/` in `~tb/.mailhub-tbwatch.log`. `mailhub-tbwatch` reads that log
  (and scans the folders at start and every 5 minutes) and delivers each
  message once per folder by Message-ID, over LMTP to `user+Folder`
  (Dovecot's `lmtp_save_to_detail_mailbox`, folders made as needed):
  Gmail's INBOX to INBOX, Sent Mail to Sent, labels to folders of the same
  name; All Mail, Important, Starred, Spam, Trash and Drafts are left out.
  Messages dated more than a day before delivery (the history) carry
  `X-Mailhub-Backfill: yes`, for an auto-responder to skip. Settings only:
  Thunderbird's saved passwords are never touched. POP3 accounts are not
  relayed.
- Authentication is as in Thunderbird: **Normal password** or **OAuth2**
  (Google; new Gmail accounts default to it). With OAuth2, **Save** opens
  Google's sign-in page and coming back tests the IMAP sign-in at once;
  **Sign in again** renews it. Unlike Thunderbird, the hub has no OAuth
  client of its own (Thunderbird's belongs to Mozilla), so once per hub
  Accounts → Google sign-in explains making yours (Google Cloud console,
  type *Desktop app*, you as a test user) and keeps its ID in
  `SITE/google.toml` and its secret with the accounts' secrets. The
  redirect is to a loopback address (PKCE), so sign in from the hub's
  machine or the desktop, where 127.0.0.1:8080 is the admin service. The
  refresh token is the account's secret, and the fetcher signs in to IMAP
  with XOAUTH2. While the OAuth app is in testing, Google ends the sign-in
  after 7 days. A normal password for Gmail must be an app password (the
  form links to Google's page; needs 2-Step Verification).
- Without the default admin, the first admin is set up in the browser. While no admin can sign in, the
  service keeps a one-time key (`SITE/setup/token`, mode 600) and serves
  `/setup?token=KEY`, where the admin's name (one listed in `admin.toml`, or
  any name, then added there) and password are chosen; it signs straight
  in, and the key is removed. `deploy/install.sh` prints the link, and the
  service logs it. The command line still works:
  `podman exec -it mailhub-admin mailhub-admin passwd NAME`.
- A new hub's first page (`/start`, where its admin lands until the
  choice is made) asks what the hub is to be: **a new hub** (empty: add
  its users and accounts), **restored from a backup** (the destination and
  its password, then a snapshot from the list; [backup.md](backup.md)), or
  **a mirror of another hub**. A hub counts as new while it has no outside
  accounts, no backup destinations and no mail users but its admins.
- While the hub is on hold (after a restore), every page says so, with
  **Resume**.
- It is plain HTTP for now: keep it on 127.0.0.1 (the default) and use
  `ssh -L 10180:127.0.0.1:10180 <host>` until the HTTPS front door (step 3).

Help: every page links **Help**, these documents (`/help`).
