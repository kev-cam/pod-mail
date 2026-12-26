<!-- man: pod-mail-filters 7 Thunderbird and FiltaQuilla filters run on the hub -->
# Thunderbird filters on the hub

(`store/mailhub_rules.py`, run by the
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
