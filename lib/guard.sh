# shellcheck shell=bash
# sourced by keepsake — growth check, upload approval, failure alerts
#
# Per-snapshot state lives beside the snapshots, in .state/NAME.held and
# .state/NAME.pushed, never inside them: a snapshot must stay byte-identical
# to what SHA256SUMS and the uploaded copy say it is.

GROWTH_MIN_BYTES=${KEEPSAKE_GROWTH_MIN:-314572800}   # 300M; smaller jumps are never suspicious
max_growth=${max_growth:-50}              # percent; 0 turns the check off
STAGE=""                                  # what an unattended run was doing

state_file() { printf '%s/.state/%s.%s' "$(dirname "$1")" "$(basename "$1")" "$2"; }
state_has()  { [[ -e $(state_file "$1" "$2") ]]; }
state_set() {
  local f; f=$(state_file "$1" "$2")
  mkdir -p "$(dirname "$f")"
  printf '%s\n' "${3:-$(date -Iseconds)}" > "$f"
}
state_clear() {
  local snap=$1 k; shift
  for k in "$@"; do rm -f -- "$(state_file "$snap" "$k")"; done
}

bytes_of() { du -sb -- "$1" 2>/dev/null | cut -f1; }
human()    { numfmt --to=iec "$1" 2>/dev/null || printf '%s bytes' "$1"; }

unattended() { [[ ! -t 0 || ! -t 1 ]]; }

# EXIT trap for backup/prune/s3: a timer has nobody watching its output.
alert_on_failure() {
  local rc=$1 what=$2
  (( rc )) || return 0
  unattended || return 0
  case $STAGE in
    push) dev_notify "Backup saved on this machine, but the cloud upload failed. See: journalctl --user -u keepsake-backup" critical ;;
    *)    dev_notify "keepsake $what failed. See: journalctl --user -u keepsake-backup" critical ;;
  esac
}

# The three files that added the most between two snapshots.
growth_culprits() {
  local old=$1 new=$2 size path
  local -A was=()
  while IFS=$'\t' read -r size path; do was["$path"]=$size; done \
    < <(find "$old" -type f -printf '%s\t%P\n' 2>/dev/null)
  while IFS=$'\t' read -r size path; do
    size=$(( size - ${was["$path"]:-0} ))
    (( size > 1048576 )) && printf '%s\t%s\n' "$size" "$path"
  done < <(find "$new" -type f -printf '%s\t%P\n' 2>/dev/null) \
    | sort -rn | sed -n 1,3p | while IFS=$'\t' read -r size path; do
      printf '  +%s  %s\n' "$(human "$size")" "$path"
    done
}

# Prints why snapshot $1 looks suspicious, or nothing if it doesn't.
# The baseline is the newest earlier snapshot of the same groups that is not
# itself held; comparing with a held one would wave the second night through.
growth_reason() {
  local snap=$1 d base="" held=0 now was
  [[ $max_growth =~ ^[0-9]+$ ]] && (( max_growth )) || return 0
  while IFS=$'\t' read -r _ _ d; do
    [[ $d != "$snap" ]] || continue
    cmp -s "$d/meta/groups" "$snap/meta/groups" || continue
    if state_has "$d" held; then held=1; else base=$d; fi
  done < <(list_snapshot_dirs "$(dirname "$snap")")
  if [[ -z $base ]]; then
    (( held )) && printf 'earlier backups are still waiting for approval\n'
    return 0
  fi
  now=$(bytes_of "$snap"); was=$(bytes_of "$base")
  [[ -n $now && -n $was ]] || return 0
  (( now - was > GROWTH_MIN_BYTES && now * 100 > was * (100 + max_growth) )) || return 0
  printf 'grew from %s to %s\n' "$(human "$was")" "$(human "$now")"
  growth_culprits "$base" "$snap"
}

# 0: go ahead and upload. 1: held (snapshot kept, nothing uploaded).
growth_gate() {
  local snap=$1 reason name reply
  name=$(basename "$snap")
  reason=$(growth_reason "$snap")
  [[ -n $reason ]] || return 0
  warn "$name $reason"
  if (( ! WANT_PUSH )); then
    unattended && dev_notify "Backup $name $reason" critical
    return 0
  fi
  (( WANT_YES )) && return 0
  if ! unattended; then
    read -r -p "Upload it anyway? [y/N] " reply || reply=""
    [[ $reply == [yY]* ]] && return 0
  fi
  state_set "$snap" held "$reason"
  warn "upload held — approve: keepsake approve $name   discard: keepsake delete $name"
  unattended && dev_notify "Upload on hold: $name $reason
To upload it: keepsake approve $name" critical
  return 1
}

cmd_approve() {
  local dir=${DEST_OVERRIDE:-$DATA_DIR} name=${1:-} f snap
  if [[ -z $name ]]; then
    local any=0
    for f in "$dir"/.state/*.held; do
      [[ -e $f ]] || continue
      any=1
      name=$(basename "$f" .held)
      printf '%s%s%s %s\n' "$C_BOLD" "$name" "$C_RESET" "$(cat "$f")"
    done
    if (( any )); then
      info "upload one with: keepsake approve NAME"
    else
      info "nothing is waiting for approval"
    fi
    return 0
  fi
  snap=$(resolve_snapshot "$name")
  state_has "$snap" held || die "$(basename "$snap") is not waiting for approval"
  STAGE=push
  s3_push_dir "$snap"
}

# "20G" -> bytes. Empty or 0 means no limit.
parse_size() {
  [[ -n ${1:-} && $1 != 0 ]] || { printf '0\n'; return 0; }
  numfmt --from=iec "${1%[bB]}" 2>/dev/null || die "not a size: $1 (try 20G)"
}

# Which snapshots to drop. stdin: BYTES<TAB>NAME oldest first; prints names.
# Drops everything beyond KEEP, then the oldest until the rest fit in MAX.
# The size limit never cuts below the 3 newest, nor the snapshot named $3.
prune_choose() {
  local keep=$1 max=$2 protect=${3:-} size name total=0 i left
  local -a names=() sizes=()
  while IFS=$'\t' read -r size name; do
    [[ -n $name ]] || continue
    names+=("$name"); sizes+=("$size"); total=$(( total + size ))
  done
  left=${#names[@]}
  for (( i = 0; i < ${#names[@]}; i++ )); do
    if (( left > keep )); then :
    elif (( max > 0 && total > max && left > 3 )) && [[ ${names[i]} != "$protect" ]]; then :
    else
      (( max > 0 && total > max && left > 3 )) && continue
      break
    fi
    printf '%s\n' "${names[i]}"
    total=$(( total - sizes[i] )); left=$(( left - 1 ))
  done
}
