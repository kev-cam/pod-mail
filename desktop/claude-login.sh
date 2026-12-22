#!/bin/sh
# "Claude sign-in" in the desktop's menu: sign Claude Code in, with the
# owner's own Claude subscription, for the mail agent (mailhub-agent). The
# sign-in is kept in /home/tb/.claude; nothing of it leaves the desktop.
export DISABLE_AUTOUPDATER=1
unset ANTHROPIC_API_KEY
cd "$HOME"
echo "Mail hub: sign Claude Code in for the mail agent, with your Claude subscription."
echo
if claude auth status >/dev/null 2>&1; then
  echo "Claude Code is signed in already:"
  claude auth status
  echo
  printf "Sign in again (another account)? [y/N] "
  read a
  case "$a" in [yY]*) claude auth logout;; *) printf "\nPress Enter to close. "; read a; exit 0;; esac
fi
echo "A Firefox window opens for the sign-in (if it does not, open the link shown below)."
echo
claude auth login --claudeai
echo
if claude auth status >/dev/null 2>&1; then
  echo "Signed in. The mail agent uses this sign-in from now on."
else
  echo "Not signed in. Close this window and choose Claude sign-in again to retry."
fi
printf "\nPress Enter to close. "
read a
