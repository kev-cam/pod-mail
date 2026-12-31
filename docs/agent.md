<!-- man: pod-mail-agent 7 the mail agent: replies, sorting, approval, sending and link expansion -->
# The mail agent

(the store's `mailhub-rules`, the desktop's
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

## Sorting, and job offers

A filter that tags a message **Agent-sort**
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

## Approval by email

(the store's `mailhub-rules`). With approvers set for
a user (Agent page: "Ask for approval by email", with the time zone their
times are in), what waits for approval (a reply, a comment on a post, a
reply in a thread) is also mailed to them, each thing in a message of its
own, through Thunderbird like any reply, with a token in the subject
(`[mailhub #...]`). The message has the text that would go out, between the
marks `===== TEXT =====` and `===== END OF TEXT =====`, and the address of
the Agent page at that draft (`MAILHUB_ADMIN_URL`, or where the admin
interface is published). The approver replies in their own words: "yes",
"no", "post it at midnight", "say X instead of Y", "wait". A text they
change between the marks in their reply is what goes out, to the letter (the
hub takes it from the reply; only the line ends mail programs put in are
undone), and sending it back changed says yes to it unless their words say
otherwise. They may also write another text to use. The answer comes back to
the user's INBOX, goes to the agent before any filter (Claude reads it, with
no tools, and says: do it now, discard it, hold it until a time, keep it
waiting), and the hub does that and tells the approver what was done and
what went out. Only an answer from an approver that carries the token or replies to the hub's message
counts (and not one that fails DMARC); other mail with the token is filtered
like any mail, and automatic answers (out of office) are left alone. With no
answer the request is sent again a day later (`MAILHUB_APPROVAL_REMIND`
seconds; three times at most). Approving or discarding on the Agent page
works as before and settles the request. Requests are kept in
`/var/spool/mailhub/approvals/`. Answers are looked for in the INBOX of
users with filters.

## LinkedIn alerts

With addresses in *Tell about LinkedIn connection requests, accepted
invitations and messages by email* (Agent page), LinkedIn's mail about a
person getting in touch is told to them as it comes: who, what LinkedIn's
message says (without its links, which sign the reader in) and the page to
open. Claude is not asked, and nothing is accepted or answered. People named
in *except from* (the owner) and invitations to follow are not told, nor is
old mail fetched as history. The filters take the message as before.

## Sending through Thunderbird

(`desktop/tbsend.py`, `desktop/tbsend/`).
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

## Expanding links

(`desktop/expand.py`, `desktop/expand/`, the store's
`mailhub-rules`). Notification mail that is little more than a link
(LinkedIn's "X commented on your post"; Facebook's notifications: a
friend suggestion is read from the person's profile, a comment or a tag
from the post; never its security mail; Nextdoor's digests, one neighbour's
post cut short, read in full from the post's own page, with the replies when
the browser is signed in to Nextdoor, and never its Like or Share links) is expanded: a filter tags it **Expand**, the store queues it in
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
