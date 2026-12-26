#!/bin/bash
# pod-mail: the host's side of backups and restores. Installed by
# deploy/install.sh as ~/.local/share/pod-mail/hubctl.sh (with hubctl.env
# beside it) and run by systemd user units:
#   NAME-backup.timer -> hubctl.sh backup     the nightly backup
#   NAME-ctl.path     -> hubctl.sh requests   what the admin service asks for
#                        (files in ctl/requests/, checked by mailhub-backup)
# The work is done in the mailhub-backup image, with the hub's volumes
# mounted; this script only starts it, pauses the desktop while its home is
# read, and (to restore) stops and starts the hub's services.
#
#   hubctl.sh backup | requests | run ARGS...
set -u
ME=$(cd "$(dirname "$0")" && pwd)
. "$ME/hubctl.env"       # N SITE SHARE BIMG VOLS BACKUP_DIRS UNITS
CTL=$SHARE/ctl
mkdir -p "$CTL/requests" "$SHARE/cache"
exec 9>"$CTL/.lock"
flock 9                  # one at a time: the timer, requests, a restore

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') hubctl: $*" | tee -a "$CTL/backup.log"; }

# the mailhub-backup container, the volumes read-only (rw=1: read-write, to restore)
run_backup() { # rw args...
  local rw=$1; shift
  local args=(--rm --name "$N-backup-run" --network "$N" --security-opt label=disable
              -e "MAILHUB_NAME=$N" -e "MAILHUB_BACKUP_DIRS=$BACKUP_DIRS" -e MAILHUB_STORE_HOST=store
              -v "$SITE:/site:ro" -v "$N-secrets:/secrets:ro"
              -v "$CTL:/ctl" -v "$SHARE/cache:/cache")
  [ -e /etc/localtime ] && args+=(-v /etc/localtime:/etc/localtime:ro)   # (the log in the host's time)
  [ -f "$SHARE/manifest.json" ] && args+=(-v "$SHARE/manifest.json:/meta/manifest.json:ro")
  local v i=0 d
  for v in $VOLS; do
    if [ "$rw" = 1 ]; then args+=(-v "$N-$v:/vol/$v"); else args+=(-v "$N-$v:/vol/$v:ro"); fi
  done
  IFS=: read -r -a dirs <<< "$BACKUP_DIRS"
  for d in "${dirs[@]}"; do
    [ -n "$d" ] && [ -d "$d" ] && args+=(-v "$d:/local/$i")
    i=$((i + 1))
  done
  [ -n "${RESTORE_SITE:-}" ] && args+=(-v "$RESTORE_SITE:/site-restore")
  podman run "${args[@]}" "$BIMG" "$@"
}

# the desktop is paused while its home is read, so that its profiles'
# databases are copied as they are between writes
paused=
pause_desktop() {
  case " $VOLS " in *" desktop-home "*) ;; *) return;; esac
  [ "$(podman inspect -f '{{.State.Status}}' "$N-desktop" 2>/dev/null)" = running ] || return
  podman pause "$N-desktop" >/dev/null 2>&1 && paused=1 || log "could not pause the desktop; backing up its home as it is"
}
unpause_desktop() {
  [ -n "$paused" ] && podman unpause "$N-desktop" >/dev/null 2>&1
  paused=
}
trap unpause_desktop EXIT

do_backup() { # [request file]
  pause_desktop
  if [ $# -gt 0 ]; then run_backup 0 request "/ctl/requests/.work/${1##*/}"; else run_backup 0 backup; fi
  local rc=$?
  unpause_desktop
  return $rc
}

do_requests() {
  local f action
  mkdir -p "$CTL/requests/.work"
  while :; do
    f=$(ls -1tr "$CTL"/requests/*.json 2>/dev/null | head -1)
    [ -n "$f" ] || break
    mv "$f" "$CTL/requests/.work/" || break
    f=$CTL/requests/.work/${f##*/}
    action=$(run_backup 0 request-action "/ctl/requests/.work/${f##*/}" 2>/dev/null | tail -1)
    case "$action" in
      backup) do_backup "$f";;
      snapshots|check|verify) run_backup 0 request "/ctl/requests/.work/${f##*/}";;
      restore) do_restore "$f";;
      *) log "request ${f##*/} refused: not valid";;
    esac
    rm -f "$f"
  done
}

do_restore() { # request file
  log "restore: not available yet"
  return 1
}

case "${1:-}" in
  backup) do_backup;;
  requests) do_requests;;
  run) shift; run_backup 0 "$@";;
  *) echo "usage: hubctl.sh backup | requests | run ARGS..." >&2; exit 2;;
esac
