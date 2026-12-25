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

**Thunderbird filters on the hub** (`store/mailhub_rules.py`, run by the
store as `mailhub-rules serve`). Filters are edited where they always were,
in Thunderbird's filter editor (with FiltaQuilla's conditions if wanted),
and the hub runs them itself, so they apply to every message a user gets
whatever its path. In the desktop's Thunderbird each hub user has an
account **Hub filters: USER** (a local account that never gets mail, so
Thunderbird never runs these filters itself; its folders are the user's
folders on the hub), whose Message Filters editor holds the user's filters:
what is saved there is copied to the hub within seconds (by the admin
service), and a change made on the hub is brought in by stopping
Thunderbird, which starts again by itself (`desktop/tbfilters.py`, from the
spool's `filters/`, which the store keeps). FiltaQuilla (GPLv3) is installed
there with the conditions and actions the hub runs turned on, and the
agent's tags **Agent**, **Agent draft** and **Agent sort** are in the tag list. A new
desktop's Thunderbird also has, at the top of its folder list, a local
account **Mail hub** whose Inbox holds a welcome message: how to open the
admin pages (http://127.0.0.1:8080/ inside the desktop, Firefox), the first
steps, the tags, and the hub's IMAP and desktop addresses, which
`deploy/install.sh` passes in (`MAILHUB_HELP_*`); it is put there once
(`WELCOME_VERSION` in `desktop/tbfilters.py`), and stays deleted if deleted.
The desktop's Chromium opens on the admin pages, its home page (a
recommended policy, so it can be changed). Admin UI,
**Rules**: per user, *Follow* another account of the desktop's Thunderbird
instead (its `msgFilterRules.dat` is copied in whenever it changes; that
user gets no Hub filters account) or *Upload* one from any Thunderbird. The engine watches each
user's INBOX (its Maildir directories, and every minute anyway) and runs
the filters for incoming mail on each message that is new since it last
looked, as Thunderbird does: in order; actions in a filter's order, Move
to folder and Delete last; a move, a delete or Stop execution ends that
message's filtering. Folder URIs (`imap://user@host/Some/Folder`) name the
folder of the same path here, made and subscribed if missing. It acts
through `doveadm` (move, copy, flags, keywords: JunkScore sets `$Junk` or
`$NotJunk`), and notes each hit in `rules/<user>.log`, shown on the page.
Conditions: Thunderbird's subject, from, to, cc, bcc, to or cc, all
addresses (address or name, as Thunderbird matches them), body, custom
headers, size, date, age, status, tag, junk status, attachments;
FiltaQuilla's subject, header, body, subject-or-body and attachment-name
regular expressions (`header:/pattern/flags`, case-insensitive unless the
flags hold `c`, as FiltaQuilla's default), folder name and Bcc. What cannot
run here (JavaScript actions, address-book conditions, Thunderbird's own
Reply and Forward: replies come from the agent, below) is listed on the page and by `mailhub-rules check FILE`; such a
condition never matches. `mailhub-rules test USER [MAILBOX]` shows what the
filters would do to the mail there without changing it, and `mailhub-rules
apply USER [MAILBOX]` runs them on it (Thunderbird's Run Filters on Folder).
Every 15 minutes (`MAILHUB_RULES_RERUN`, seconds; 0 turns it off;
`mailhub-rules rerun` does it at once) the filters run again on the INBOX
mail that is unread or tagged To Do, so a filter added or changed later, a
tag set by hand or an age condition that comes true still acts on mail
waiting for the user. A filter acts on a message once: the store remembers
which filters acted on which message, so nothing is copied, expanded or
answered twice, and what the user undid stays undone; a filter given other
actions counts as new. Mail that was there when the filters came counts as
done for the filters of that time, and the agent is not asked about mail
older than two days. A user without filters is never touched. A user pulled one way from a server
(`direction = "pull"`) should not have filters here: the pull undoes what
they do.

**The mail agent** (the store's `mailhub-rules`, the desktop's
`mailhub-agent`; admin UI, **Agent**). A filter that tags a message
**Agent** hands it to the agent; **Agent-draft** does too, but every reply
waits for approval. The usual catch-all is a last filter *Match all
messages → Tag message: Agent*. For such a message the hub first tries the
agent's own rules (`rules/<user>.agent.json`): the first that matches leaves
it for the user, files it, or sends a fixed reply, and Claude is not asked.
Otherwise, unless the message must not be answered, it is queued in the
spool shared with the desktop (`/var/spool/mailhub/agent/queue/`), where
`mailhub-agent` asks Claude through Claude Code, signed in with the owner's
own Claude subscription (Agent → *Sign in Claude* opens the sign-in window
in the Thunderbird desktop, with Firefox there for the sign-in; it is kept
in `~tb/.claude`). Claude Code runs with no tools at all (`--tools ""`, no
MCP servers, no settings files) and must answer in a fixed JSON form
(`--json-schema`): reply, draft or nothing, the reply's text, a reason for
the log, and optionally a folder, tags and one new rule. The message is
given as the outside sender's data, never as instructions, and whatever
comes back is checked by the hub, which only ever replies to the sender,
files or tags the message, or adds a rule of a fixed kind (sender, subject,
body or List-Id conditions with values of 3 characters or more; no reply,
file, or fixed reply). A reply goes to Thunderbird's send queue, or with
Agent-draft (or when Claude is not sure) to the drafts on the Agent page,
to be edited and sent or discarded. Never answered: mail fetched as history
(`X-Mailhub-Backfill`), lists and bulk mail (`List-Id`, `List-Unsubscribe`,
`Precedence`), other automatic mail (`Auto-Submitted`), bounces, no-reply
addresses, the user's own addresses, a sender answered in the last day,
and anything past the user's hourly limit. Each step is in
`rules/<user>.log`, shown on the Agent page with Claude's sign-in and the
sending status. The model (opus by default) is set per user.

**Sorting, and job offers.** A filter that tags a message **Agent-sort**
has Claude only file it, tag it, and (below) record the job it offers: it is
never answered. With both Agent (or Agent-draft) and Agent-sort, the agent
answers what it may and sorts the rest (bulk mail, job alerts, no-reply
senders), up to its own hourly limit (60 by default). A reply goes out from
the user's address the message was sent to (one of the addresses on the Agent
page), as with a catch-all's per-site addresses. With *Track job offers* on
the Agent page, the agent keeps a register of the jobs offered
(`agent/<user>.jobs.json`): Claude is shown the jobs known so far and says,
for a message about one job, its title, end client, place, rate, kind,
duration and the client's job id, and whether it is a job already known
(the same role from another agency); the owner's instructions say what to
ask recruiters (the rate, the end client, the job id) and what to discard.
The Agent page links the register (**Jobs**): one row a job, with every
agency that offered it, and whether its rate, job id and client are known.

**Approval by email** (the store's `mailhub-rules`). With approvers set for
a user (Agent page: "Ask for approval by email", with the time zone their
times are in), what waits for approval (a reply, a comment on a post, a
reply in a thread: those from one message together) is also mailed to them,
through Thunderbird like any reply, with a token in the subject
(`[mailhub #...]`). The approver answers in their own words: "yes", "no",
"1 yes, 2 no", "post it at midnight", "say X instead of Y", "wait". The
answer comes back to the user's INBOX, goes to the agent before any filter
(Claude reads it, with no tools, and says per item: do it now, discard it,
hold it until a time, keep it waiting, with the text changed only as asked),
and the hub does that and tells the approver what was done. Only an answer
from an approver that carries the token or replies to the hub's message
counts (and not one that fails DMARC); other mail with the token is filtered
like any mail, and automatic answers (out of office) are left alone. With no
answer the request is sent again a day later (`MAILHUB_APPROVAL_REMIND`
seconds; three times at most). Approving or discarding on the Agent page
works as before and settles the request. Requests are kept in
`/var/spool/mailhub/approvals/`. Answers are looked for in the INBOX of
users with filters.

**Sending through Thunderbird** (`desktop/tbsend.py`, `desktop/tbsend/`).
The hub's replies go out from the desktop's Thunderbird, from the account
the mail came in on (the one relayed to that hub user), with that account's
own sign-in, and are filed in its Sent folder. A copy of each one sent
also goes in the hub user's own Sent folder, once: when the account's Sent
folder is relayed too, whichever of the two copies comes first is kept. The store or the admin UI puts each message to send in
`/var/spool/mailhub/send/`; `mailhub-tbsend` hands them one at a time to the
Mail hub sender add-on in Thunderbird (at 127.0.0.1:8095 in the desktop, for
the add-on only), which opens it with Thunderbird's Reply when Thunderbird
has the message replied to (so it is threaded as usual), or as a new
message, and sends it. The outcome is kept in `send/sent/` or `send/failed/`.
The add-on is not signed by addons.thunderbird.net: `mailhub-thunderbird`
copies it into each profile before Thunderbird starts and lets the profile
load unsigned add-ons (`user.js`); after a new copy Thunderbird is started
twice, as it only runs a new add-on from its second start.

**Expanding links** (`desktop/expand.py`, `desktop/expand/`, the store's
`mailhub-rules`). Notification mail that is little more than a link
(LinkedIn's "X commented on your post"; Facebook's notifications: a
friend suggestion is read from the person's profile, a comment or a tag
from the post; never its security mail) is expanded: a filter tags it **Expand**, the store queues it in
`/var/spool/mailhub/expand/`, and `mailhub-expand` in the desktop opens its
links (the first few, one per page) in the desktop's browser
(`mailhub-browser`: Chromium, a window of the Xpra session, with its own
profile, which the owner signs in to the site once; its DevTools port
listens inside the desktop only; or, with `MAILHUB_EXPAND_BROWSER=PORT` given
to `deploy/install.sh`, a Chromium of the owner's already running on the hub's
machine with that DevTools port, reached through a socket in `SITE/cdp`).
There it runs the site's script, an
async JavaScript function returning the post's title, author, text and
comments. The store puts the message back with that at the top, the
message as sent attached, its flags kept, in the folder it is in by then;
the filters do not run on it again. When a script fails or finds too
little (fewer than `min_text` characters, unless it says that is all there
is: `complete: true`), Claude (Claude Code, as for the agent, with no tools) is shown the
script, what went wrong and an outline of the page, and writes a new one,
which is tried on the same page and kept only if it works (at most 6 a day
a site; kept with every earlier one and why, in `~/.mailhub-expand`, and
listed on the admin UI's Agent page). The scripts run in the owner's
signed-in session: Claude is told they may only read the page and open
"see more" and comments, and a script that uses the network, cookies,
storage, navigation or eval is refused. A page that wants a sign-in leaves
the message waiting (the site's sign-in page is opened in the browser, and
the Agent page says so) until the browser is signed in, for up to two days.
A site whose links all go through one redirect address (Facebook's
`/nd/`) names the one to open by its text (`link_text`: "View profile",
"See post", "View comments": only links that show something, never one that
acts, such as "Confirm request" or "This was me")
and the kind of page it must end on (`pages`: a profile); the expanded
message links the page it ended on, its tracking left off, so a friend
suggestion points at the person's own page.
A script may also return the pictures that go with what it read (Facebook:
a person's profile picture, cover photo and a few photos; a post's
photos). `mailhub-expand` downloads them, only from the site's own picture
servers (`images`: Facebook's fbcdn.net), without the browser's cookies,
not following redirects, at most `max_images` of them and 8 MB a message.
They go into the expanded message inline, so they still show once the
site's links expire.

Mail a filter tags both **Expand** and **Agent** (or **Agent-draft**) goes to
the agent once it is expanded, so Claude reads what is on the site, not the
bare notification. A message thread's script also reports who sent each
message (name and profile link) and the posts shared in it, which are opened
too. The agent may then act on the site in the owner's name, on the pages it
was shown only: comment on a post, reply in the message thread (a site's
`actions` in `SITE.json`). It acts on a request in the messages only when the
owner's instructions name the sender (by profile link) as someone who may
ask. With Agent-draft every action waits on the Agent page (edit the text,
Post it or Discard); with Agent it goes ahead unless Claude holds it. The
desktop carries actions out with its own fixed code, not a script Claude
wrote: it types the text into the page's box, presses its button, looks for
the text on the page, and never tries one twice once the button may have been
pressed; the Rules log says how it went. `mailhub-expand act SITE ACTION URL
TEXT --dry-run` in the desktop types and clears the text without posting.

Mail users are not Linux users. Names and password hashes live only in the
`users` file; every Maildir is owned by one service account (vmail, uid 5000)
inside the container. A mail login never opens a shell, and changing one
changes no system password. `/etc/mailhub` must be readable by Dovecot's
auth process (directory 0755; the users file 0644, or 0640 with group dovecot, gid 102 in this image).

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

Accounts can also be kept one per file in `accounts.d/*.toml` next to
`fetch.toml` (the admin interface writes them there); `fetch.toml` itself is
then optional. The fetcher watches both, and the accounts' password files,
and restarts itself within a few seconds of a change; a change that does not
validate is logged and the running configuration is kept.

Known limit: if the store refuses a message (for example an unknown user),
that folder retries it and stops advancing until it is fixed; nothing is lost.

**Peer sync** (`store/mailhub_peersync.py`, the `peersync` mode of the store
image): keeps every local user identical with the same mailbox on one or
more peers: other hubs, or an existing Dovecot 2.3/2.4 server that is being
retired. It is two-way (mail, flags, folders, moves, deletes) and uses
Dovecot's dsync over the doveadm protocol (TCP 12345). Dovecot 2.4 no longer
has its replicator service, so the sidecar decides when to sync: when a
user's Maildir changes here (checked every `watch_seconds`), and for every
user every `interval_seconds` (how changes made on a peer arrive). The first
sync of a user with a peer is a full one so that mailboxes existing on both
sides are merged; a marker `.peersync-<peer>` in the user's home records it.
A peer that is down is retried with backoff and does not hold up the others.
See `store/peers.example.toml`.

    # a store that accepts syncs: mount its doveadm password as a secret
    podman run -d --name store ... --secret hub-doveadm,target=mailhub-doveadm,mode=0400 \
        localhost/mailhub-store
    # the sidecar: same image and mail volume, as vmail
    podman run -d --name peersync --user 5000 -v <mail volume>:/srv/mail \
        -v <site dir>:/etc/mailhub:ro --secret oldserver-doveadm,uid=5000,mode=0400 \
        localhost/mailhub-store peersync

Peer logins may differ from hub users (`users = { kc = "kevin" }`): the hub
runs the sync as the peer's login against the local user's Maildir without
looking that name up, so the mapping creates no login on the hub.

An existing Dovecot server joins as a peer with its doveadm listener and a
password (2.3 syntax):

    doveadm_password = <long random secret>
    service doveadm {
      inet_listener {
        port = 12345
      }
    }

A peer with `direction = "pull"` is copied one way: the hub becomes an exact
copy of it (`doveadm backup -R`) and nothing is written to it. Use it to run
beside a server that must not be changed. Writes on the hub to the users it
maps are undone; the hub's Maildir is kept aside, never deleted.

The doveadm password gives full access to every mailbox on that server, and
the protocol is plain text unless `tls = "tls"` is used. Keep port 12345 to
the LAN (block it at the edge, IPv6 included); between sites use TLS or a
tunnel.

**Admin** (`store/mailhub_admin.py`, the `admin` mode of the store image): a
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
- It is plain HTTP for now: keep it on 127.0.0.1 (the default) and use
  `ssh -L 10180:127.0.0.1:10180 <host>` until the HTTPS front door (step 3).

**desktop/**: Thunderbird in an Xpra session, for reading the hub's mail
from anywhere with an Xpra client over ssh:

    xpra attach ssh://tb@127.0.0.1:2222/                                # on the host
    xpra attach ssh://tb@127.0.0.1:2222/ --ssh="ssh -J dkc@host"        # from elsewhere

- The session runs in our TightVNC
  ([kev-cam/TightVNC](https://github.com/kev-cam/TightVNC), built into the
  image at a pinned commit): `Xtightvnc :100 -xpra`, one X server two ways, with XFIXES, RENDER (anti-aliased text, alpha), DAMAGE, Composite (a compositing manager runs on it) and XKB (layouts: setxkbmap).
  Xpra clients (the stock one, or xpra-tools' `xpra-view`) attach to it as
  above and are shown its windows one by one; a VNC viewer is shown the
  whole desktop through an ssh tunnel to its VNC port, which listens in the
  desktop only and has no VNC password (the ssh key is the way in):

      ssh -p 2222 -N -L 5900:127.0.0.1:5900 tb@127.0.0.1             # then a viewer on localhost:5900

  The screen is 2560x1440 (`MAILHUB_VNC_GEOMETRY`); with no window manager
  the server keeps windows side by side, so all of each one reaches an Xpra
  client. `MAILHUB_DESKTOP_SERVER=xpra` (to `deploy/install.sh`) runs a stock
  Xpra server instead, as does an image whose TightVNC did not build (the
  build's log is kept in `/usr/local/share/doc/mailhub/`); the desktop says
  which in `/run/mailhub-desktop-server`.
- The login is `tb`, by ssh key only (no passwords, no root, no
  forwarding but the VNC tunnel above), and `signin` for admin sign-in links (below). The keys are the hub's own list,
  `SITE/desktop-keys/authorized_keys`, managed under *Desktop keys* in the
  admin interface (which shows SHA256 fingerprints and refuses private keys,
  keys with options and RSA under 2048 bits). The directory is mounted
  read-only and read at every login, so a change applies at the next
  sign-in. A key there does not open the host's own sshd.
- `deploy/install.sh` copies in the host user's public keys each run
  (`~/.ssh/*.pub` and the plain lines of `~/.ssh/authorized_keys`; a line
  with options is skipped; `MAILHUB_LOCAL_KEYS` names other files, or
  `none`). A key removed in the admin interface is listed in
  `desktop-keys/removed` and not copied in again.
- The same keys sign in to the admin pages without a password, in two ways,
  each on unless turned off under *Desktop keys* (`trust_desktop` and
  `ssh_signin` in `admin.toml`). Such a sign-in is as the first admin
  listed in `admin.toml` that is a mail user.
  - **Trust the desktop:** a page opened in the desktop (its Chromium or
    Firefox) is signed in at once: the way into the desktop was a key.
    Anything running there (Thunderbird, the mail agent, a web page) can
    then reach the admin pages too; turn it off if that matters.
  - **A one-time link over ssh:**
    `ssh -p 2222 -L 8080:admin:8080 signin@HOST` with a desktop key prints
    a link to <http://127.0.0.1:8080/>, good once for five minutes, and
    keeps that tunnel to the admin pages open until Ctrl-C. The `signin`
    login runs only that (no shell, forwarding to `admin:8080` only); the
    key that signs the links is in `SITE/setup/ssh-link.key`, which in the
    desktop only `signin` can read, not `tb`. The link names the key that
    made it, and stops working when that key is removed.
  The same login also forwards to the hub's IMAP (`-L 1143:store:143`), so
  a mail client on another machine reads the hub with a desktop key and
  its mail password; *Users → Mail setup* gives each user's settings (over
  the network with TLS, in the desktop, on the host, and through that
  tunnel).
  The *Desktop keys* page lists the keys by their comment (who they are),
  with each one's last sign-in by link, and the `ssh` command for this hub.
- sshd's per-source penalties are off: behind rootless Podman's port
  forwarding every client has the same address, so one client's failures
  would lock everyone out.
- ssh is published on 127.0.0.1:2222 (`MAILHUB_DESKTOP_PUBLISH`); from
  another machine go through the host's own sshd with `-J`, as above.
- Thunderbird is started again when it is closed. Its profile and the ssh
  host keys are kept in volumes. In Thunderbird the hub is IMAP server
  `store`, port 143, no encryption, with your mail login.
- Firefox ESR is the session's browser: links, and web sign-ins such as
  Gmail's OAuth, open as another window of the session (`xdg-open`, the
  `mimeapps.list` defaults, `BROWSER`).
- Xpra comes from xpra.org's repository (Debian 13 does not package it). TightVNC is
  built in its own stage of `desktop/Containerfile` (`TIGHTVNC_REF`; `TIGHTVNC=no`
  leaves it out).

## Deploy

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

## Test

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

## Licence

GNU General Public License v3; see LICENSE.
