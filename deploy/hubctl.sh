#!/bin/bash
# pod-mail: the host's side of backups and restores. Installed by
# deploy/install.sh as ~/.local/share/pod-mail/NAME/hubctl.sh (with hubctl.env
# beside it) and run by systemd user units:
#   NAME-backup.timer -> hubctl.sh backup     the nightly backup
#   NAME-ctl.path     -> hubctl.sh requests   what the admin service asks for
#                        (files in ctl/requests/, checked by mailhub-backup)
#   NAME-drill.timer  -> hubctl.sh drill      monthly: each destination's newest
#                        snapshot restored into a scratch directory and checked
#   NAME-standby.timer -> hubctl.sh standby   (a hub with a vault) restore the
#                        newest snapshot of the hub it is a standby of
# The work is done in the mailhub-backup image, with the hub's volumes
# mounted; this script only starts it, pauses the desktop while its home is
# read, and (to restore) stops and starts the hub's services. While the hub
# is on hold (SITE/hold: after a restore) the desktop is not started (its
# unit's ExecCondition); "resume" lifts the hold and starts it.
#
#   hubctl.sh backup | requests | drill | standby | run ARGS...
set -u
ME=$(cd "$(dirname "$0")" && pwd)
. "$ME/hubctl.env"       # N SITE SHARE BIMG VOLS BACKUP_DIRS UNITS VAULT
CTL=$SHARE/ctl
mkdir -p "$CTL/requests" "$SHARE/cache"
exec 9>"$CTL/.lock"
flock 9                  # one at a time: the timer, requests, a restore

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') hubctl: $*" | tee -a "$CTL/backup.log"; }

# a volume's directory, bind-mounted rather than mounted as a volume: Podman
# gives an empty volume to the owner of the mount point in each container
# that mounts it (here root), and the store could then not make a new
# user's Maildir. Nothing for a volume that does not exist (none is made).
volpath() { podman volume inspect -f '{{.Mountpoint}}' "$1" 2>/dev/null; }

# the mailhub-backup container, the volumes and the site directory read-only
# (rw=1: read-write, to restore; rw=secrets: the secrets read-write, to pair)
run_backup() { # rw args...
  local rw=$1; shift
  local site=:ro sec=:ro
  [ "$rw" = 1 ] && site=
  [ "$rw" = secrets ] && sec=
  local args=(--rm --name "$N-backup-run" --network "$N" --security-opt label=disable
              -e "MAILHUB_NAME=$N" -e "MAILHUB_BACKUP_DIRS=$BACKUP_DIRS" -e MAILHUB_STORE_HOST=store
              -v "$SITE:/site$site" -v "$(volpath "$N-secrets"):/secrets$sec"
              -v "$CTL:/ctl" -v "$SHARE/cache:/cache")
  [ -e /etc/localtime ] && args+=(-v /etc/localtime:/etc/localtime:ro)   # (the log in the host's time)
  [ -f "$SHARE/manifest.json" ] && args+=(-v "$SHARE/manifest.json:/meta/manifest.json:ro")
  local v i=0 d p
  if [ "${VAULT:-}" = 1 ] && p=$(volpath "$N-vault") && [ -n "$p" ]; then
    args+=(-v "$p:/vaultvol:ro")    # (a standby reads its mirror there)
  fi
  for v in $VOLS; do
    p=$(volpath "$N-$v") && [ -n "$p" ] || continue
    if [ "$rw" = 1 ]; then args+=(-v "$p:/vol/$v"); else args+=(-v "$p:/vol/$v:ro"); fi
  done
  IFS=: read -r -a dirs <<< "$BACKUP_DIRS"
  for d in "${dirs[@]}"; do
    [ -n "$d" ] && [ -d "$d" ] && args+=(-v "$d:/local/$i")
    i=$((i + 1))
  done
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
      snapshots|check|verify|drill) run_backup 0 request "/ctl/requests/.work/${f##*/}";;
      restore) do_restore "$f";;
      resume) do_resume;;
      pair) run_backup secrets request "/ctl/requests/.work/${f##*/}";;
      standby) do_standby;;
      *) log "request ${f##*/} refused: not valid";;
    esac
    rm -f "$f"
  done
}

do_restore() { # request file
  local w=/ctl/requests/.work/${1##*/} rc u
  log "restore: first a snapshot of the hub as it is"
  pause_desktop
  run_backup 0 request-prepare "$w"
  rc=$?
  unpause_desktop
  if [ $rc != 0 ]; then
    log "restore not done: the snapshot of the hub as it is failed"
    return 1
  fi
  log "restore: stopping the hub ($UNITS)"
  systemctl --user stop $UNITS
  run_backup 1 request "$w"
  rc=$?
  log "restore: starting the hub again$([ -e "$SITE/hold" ] && echo ', on hold')"
  for u in $UNITS; do systemctl --user start "$u" || log "restore: $u did not start"; done
  return $rc
}

# a standby: the newest snapshot of its mirror restored, the hub stopped
# meanwhile and started again on hold
do_standby() {
  [ "${VAULT:-}" = 1 ] || return 0
  local what
  what=$(run_backup 0 standby-check 2>/dev/null | tail -1)
  case "$what" in
    "restore "*) ;;
    *) return 0;;
  esac
  log "standby: restoring the mirror's snapshot ${what#restore }"
  systemctl --user stop $UNITS
  run_backup 1 standby-restore "${what#restore }"
  local rc=$?
  for u in $UNITS; do systemctl --user start "$u" || log "standby: $u did not start"; done
  return $rc
}

do_resume() {
  rm -f "$SITE/hold"
  log "resumed: the hold is lifted"
  case " $UNITS " in *" $N-desktop "*) systemctl --user start "$N-desktop" || log "the desktop did not start";; esac
}

case "${1:-}" in
  backup) do_backup;;
  requests) do_requests;;
  standby) do_standby;;
  drill) run_backup 0 drill;;
  run) shift; run_backup 0 "$@";;
  *) echo "usage: hubctl.sh backup | requests | drill | standby | run ARGS..." >&2; exit 2;;
esac
