#!/bin/sh
# The Xpra session's one application: Thunderbird, started again when it is
# closed or crashes, so attaching always finds it. While the relay settings
# are being applied to its profile (mailhub-desktop), it waits.
# libmailhub-tbwatch tells mailhub-tbwatch about each message it stores.
# Before each start the add-ons in /usr/local/lib/mailhub/addons (ID.xpi)
# are put in every profile: the Mail hub sender (which sends the hub's
# replies, see mailhub-tbsend) and FiltaQuilla (whose filter conditions and
# actions the hub runs, so the Message Filters editor shows them). The sender
# is not signed by addons.thunderbird.net, so the profile's user.js lets
# Thunderbird load add-ons that are not signed and that were installed
# without asking; it also turns on the FiltaQuilla conditions and actions
# the hub runs, and gives the hub's tags (Agent, Agent draft, Agent sort, Expand) names.
# Thunderbird takes in an add-on put there at the next start, but does not
# run it until the start after that, so after a new or changed copy it is
# started, given until it has taken the add-on in (its extensions.json
# changes), and started again.
HOLD=/run/user/1000/mailhub-tb-hold
LIB=/usr/local/lib/mailhub/libmailhub-tbwatch.so
ADDONS=/usr/local/lib/mailhub/addons
install_addon() {
  NEW=
  for p in "$HOME"/.thunderbird/*/; do
    [ -f "$p/prefs.js" ] || continue
    mkdir -p "$p/extensions"
    for x in $ADDONS/*.xpi; do
      [ -r "$x" ] || continue
      a=$(basename "$x")
      cmp -s "$x" "$p/extensions/$a" || cp "$x" "$p/extensions/$a"
      # not taken in yet (new, or Thunderbird was stopped before it got to it)
      [ "$p/extensions.json" -nt "$p/extensions/$a" ] || NEW="$NEW $p/extensions/$a"
    done
    touch "$p/user.js"
    sed -i '/^\/\/ mailhub-send begin/,/^\/\/ mailhub-send end/d' "$p/user.js"
    cat >> "$p/user.js" <<'EOF'
// mailhub-send begin (written by mailhub-thunderbird: the hub's add-ons)
user_pref("xpinstall.signatures.required", false);
user_pref("extensions.autoDisableScopes", 0);
user_pref("extensions.filtaquilla.SubjectRegexEnabled", true);
user_pref("extensions.filtaquilla.HeaderRegexEnabled", true);
user_pref("extensions.filtaquilla.BodyRegexEnabled", true);
user_pref("extensions.filtaquilla.SubjectBodyRegexEnabled", true);
user_pref("extensions.filtaquilla.AttachmentRegexEnabled", true);
user_pref("extensions.filtaquilla.FolderNameEnabled", true);
user_pref("extensions.filtaquilla.SearchBccEnabled", true);
user_pref("extensions.filtaquilla.removeKeyword.enabled", true);
user_pref("extensions.filtaquilla.removeFlagged.enabled", true);
user_pref("extensions.filtaquilla.markUnread.enabled", true);
user_pref("extensions.filtaquilla.markReplied.enabled", true);
user_pref("extensions.filtaquilla.copyAsRead.enabled", true);
user_pref("mailnews.tags.agent.tag", "Agent");
user_pref("mailnews.tags.agent.color", "#7B3FB5");
user_pref("mailnews.tags.agent-draft.tag", "Agent draft");
user_pref("mailnews.tags.agent-draft.color", "#B58A3F");
user_pref("mailnews.tags.agent-sort.tag", "Agent sort");
user_pref("mailnews.tags.agent-sort.color", "#5F8A3F");
user_pref("mailnews.tags.expand.tag", "Expand");
user_pref("mailnews.tags.expand.color", "#3F8AB5");
// mailhub-send end
EOF
  done
}
while :; do
  while [ -e $HOLD ]; do sleep 1; done
  install_addon
  if [ -r $LIB ]; then
    LD_PRELOAD=$LIB${LD_PRELOAD:+:$LD_PRELOAD} MAILHUB_TBWATCH_LOG=$HOME/.mailhub-tbwatch.log thunderbird "$@" &
  else
    thunderbird "$@" &
  fi
  pid=$!
  if [ -n "$NEW" ]; then
    n=0
    for x in $NEW; do
      while ! [ "$(dirname "$(dirname "$x")")/extensions.json" -nt "$x" ] && [ $n -lt 90 ] && kill -0 $pid 2>/dev/null; do
        sleep 1; n=$((n + 1))
      done
    done
    sleep 5
    kill -TERM $pid 2>/dev/null
  fi
  wait $pid
  sleep 2
done
