#!/bin/sh
# Copy local public keys into the Thunderbird desktop's key list.
#
#   deploy/desktop-keys.sh KEYDIR [FILE...]
#
# KEYDIR is SITE/desktop-keys: authorized_keys there is what the desktop
# accepts, and removed lists the key blobs taken out in the admin UI, which
# are never copied in again. Each FILE (default: ~/.ssh/*.pub and
# ~/.ssh/authorized_keys) is read for plain key lines; a line with options in
# front (from=, command=, ...) is skipped, since dropping its options would
# give the key more than it had. Keys already present are left alone.
# Prints the keys it added.
#
# Copyright (c) 2026 D. Kevin Cameron. Licensed under GPLv3; see LICENSE.
set -eu
[ $# -ge 1 ] || { echo "usage: $0 KEYDIR [FILE...]" >&2; exit 2; }
DIR=$1; shift
[ $# -gt 0 ] || set -- "$HOME"/.ssh/*.pub "$HOME/.ssh/authorized_keys"
mkdir -p "$DIR"
AK=$DIR/authorized_keys RM=$DIR/removed
[ -f "$AK" ] || printf '%s\n' \
  "# ssh keys for the pod-mail Thunderbird desktop (user tb). Managed by the" \
  "# admin UI (Desktop keys) and deploy/install.sh, which copies in local keys." > "$AK"
[ -f "$RM" ] || : > "$RM"
srcs=
for f in "$@"; do [ -f "$f" ] && [ -r "$f" ] && srcs="$srcs
$f"; done
[ -n "$srcs" ] || exit 0
new=$(IFS='
'; awk -v ak="$AK" -v rm="$RM" '
  BEGIN { re = "^(ssh-(ed25519|rsa)|ecdsa-sha2-nistp(256|384|521)|sk-(ssh-ed25519|ecdsa-sha2-nistp256)@openssh\\.com)$" }
  { sub(/\r$/, "") }
  FILENAME == ak { if ($1 ~ re) have[$2] = 1; next }
  FILENAME == rm { if (NF) have[$1] = 1; next }
  $1 ~ re && NF >= 2 && !($2 in have) {
    c = ""; for (j = 3; j <= NF; j++) c = c (j > 3 ? " " : "") $j
    print $1 " " $2 (c != "" ? " " c : ""); have[$2] = 1 }
' "$AK" "$RM" $srcs)
[ -n "$new" ] || exit 0
printf '%s\n' "$new" >> "$AK"
printf '%s\n' "$new" | while read -r t b c; do echo "desktop key added: $t ${c:-(no comment)}"; done
