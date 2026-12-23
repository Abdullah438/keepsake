# shellcheck shell=bash
# sourced by keepsake — work under ~/Dev that exists nowhere but this machine
#
# The clone map only helps for code that was pushed. This covers the rest:
#   work/full/REL.tar.gz    folders outside git, and repos with no origin
#   work/repos/REL/         for repos with an origin, only what it lacks:
#                           unpushed.bundle, changes.patch, untracked.tar.gz,
#                           stash-N.patch, and head.tsv (branch + commit)

WORK_BIG_FILE=$((200 * 1024 * 1024))   # untracked files above this are skipped, loudly

# Only things a package manager or build recreates; these folders have no
# other copy, so anything ambiguous (dist/, build/, data/) stays in.
WORK_EXCLUDES=(--exclude=node_modules --exclude=.venv --exclude=venv --exclude=.next
  --exclude=__pycache__ --exclude=.gradle --exclude=.turbo)

# Folders (d) and stray files (f) that belong to no git repo, as KIND<TAB>REL.
# A folder is reported whole unless there is a repo somewhere inside it.
work_loose() {
  local dir=${1:-$DEV_ROOT} e
  [[ -d $dir ]] || return 0
  while IFS= read -r -d '' e; do
    if [[ -f $e ]]; then
      printf 'f\t%s\n' "${e#"$DEV_ROOT"/}"
    elif [[ -e $e/.git ]]; then
      continue
    elif find "$e" -name node_modules -prune -o -name .git -print -quit 2>/dev/null | grep -q .; then
      work_loose "$e"
    elif [[ -n $(find "$e" -type f -print -quit 2>/dev/null) ]]; then
      printf 'd\t%s\n' "${e#"$DEV_ROOT"/}"
    fi
  done < <(find "$dir" -mindepth 1 -maxdepth 1 \( -type d -o -type f \) \
    ! -name node_modules ! -name .venv ! -name venv -print0 2>/dev/null | sort -z)
}

# Every repo, linked worktrees included (their .git is a file).
work_repos() {
  [[ -d $DEV_ROOT ]] || return 0
  find "$DEV_ROOT" \( -name node_modules -o -name .venv -o -name venv \) -prune \
    -o -name .git -print 2>/dev/null | sort | while IFS= read -r g; do
    g=$(dirname "$g")
    [[ $g != "$DEV_ROOT" ]] && printf '%s\n' "${g#"$DEV_ROOT"/}"
  done
}

work_tar() {
  local rel=$1 dest=$2 rc=0
  mkdir -p "$(dirname "$dest")"
  tar -C "$DEV_ROOT" "${WORK_EXCLUDES[@]}" -czf "$dest" -- "$rel" 2> "$dest.errors.log" || rc=$?
  if [[ -s $dest.errors.log ]] && (( rc )); then
    warn "work $rel: some files could not be read (see $(basename "$dest").errors.log)"
  else
    rm -f "$dest.errors.log"
  fi
  [[ -s $dest ]]
}

# Saves what origin doesn't have. Prints a short summary, or nothing if clean.
work_repo_delta() {
  local rel=$1 dest=$2
  local repo="$DEV_ROOT/$rel" what=() n i f size
  local -a small=()
  git -C "$repo" rev-parse -q --verify HEAD >/dev/null 2>&1 || return 0
  mkdir -p "$dest"

  n=$(git -C "$repo" rev-list --count HEAD --branches --not --remotes 2>/dev/null || echo 0)
  if (( n )); then
    if git -C "$repo" bundle create "$dest/unpushed.bundle" HEAD --branches --not --remotes >/dev/null 2>&1; then
      what+=("$n unpushed")
    else
      rm -f "$dest/unpushed.bundle"; warn "work $rel: could not save $n unpushed commit(s)"
    fi
  fi

  if ! git -C "$repo" diff --quiet HEAD -- 2>/dev/null; then
    if git -C "$repo" diff --binary --no-ext-diff --no-textconv --no-color \
        --src-prefix=a/ --dst-prefix=b/ HEAD -- > "$dest/changes.patch" 2>/dev/null; then
      what+=("$(git -C "$repo" diff --name-only HEAD -- | wc -l) changed")
    else
      rm -f "$dest/changes.patch"; warn "work $rel: could not save uncommitted changes"
    fi
    [[ -s $dest/changes.patch ]] || rm -f "$dest/changes.patch"
  fi

  while IFS= read -r -d '' f; do
    [[ $f == */ ]] && continue   # a nested repo; work_repos lists it itself
    size=$(stat -c %s -- "$repo/$f" 2>/dev/null || echo 0)
    if (( size > WORK_BIG_FILE )); then
      warn "work $rel: skipped large untracked file $f ($(( size / 1048576 ))M)"
    else
      small+=("$f")
    fi
  done < <(git -C "$repo" ls-files -z --others --exclude-standard 2>/dev/null)
  if ((${#small[@]})); then
    if printf '%s\0' "${small[@]}" \
        | tar -C "$repo" --null --verbatim-files-from -T - -czf "$dest/untracked.tar.gz" 2>/dev/null; then
      what+=("${#small[@]} untracked")
    else
      warn "work $rel: some untracked files could not be read"
    fi
  fi

  n=$(git -C "$repo" stash list 2>/dev/null | wc -l)
  for (( i = 0; i < n; i++ )); do
    git -C "$repo" stash show -p --include-untracked --binary "stash@{$i}" > "$dest/stash-$i.patch" 2>/dev/null \
      || warn "work $rel: could not save stash $i"
  done
  (( n )) && what+=("$n stashed")

  if ((${#what[@]} == 0)); then
    rm -rf "$dest"
    return 0
  fi
  printf '%s\t%s\n' "$(git -C "$repo" symbolic-ref -q --short HEAD || echo HEAD)" \
    "$(git -C "$repo" rev-parse HEAD)" > "$dest/head.tsv"
  local IFS=,
  printf '%s' "${what[*]}"
}

dev_backup_work() {
  local out="$1/work" kind rel sum nfull=0 nrepo=0
  command -v git >/dev/null 2>&1 || { warn "git not installed — unpushed work not backed up"; return 0; }
  mkdir -p "$out/full" "$out/repos"
  chmod go= "$out"
  : > "$out/FULL.tsv"
  : > "$out/REPOS.txt"

  while IFS=$'\t' read -r kind rel; do
    [[ -n $rel ]] || continue
    if (( DRY_RUN )); then printf '  work %s (whole)\n' "$rel"; continue; fi
    if work_tar "$rel" "$out/full/$rel.tar.gz"; then
      printf '%s\t%s\n' "$kind" "$rel" >> "$out/FULL.tsv"
      nfull=$((nfull + 1))
    else
      warn "work $rel: backup FAILED"
    fi
  done < <(work_loose
           work_repos | while IFS= read -r rel; do
             git -C "$DEV_ROOT/$rel" remote get-url origin >/dev/null 2>&1 || printf 'd\t%s\n' "$rel"
           done)

  while IFS= read -r rel; do
    git -C "$DEV_ROOT/$rel" remote get-url origin >/dev/null 2>&1 || continue
    if (( DRY_RUN )); then printf '  work %s (what origin lacks)\n' "$rel"; continue; fi
    sum=$(work_repo_delta "$rel" "$out/repos/$rel")
    # Warnings go to stderr or stdout depending on warn(); the folder decides.
    if [[ -f $out/repos/$rel/head.tsv ]]; then
      printf '%s\n' "$rel" >> "$out/REPOS.txt"
      nrepo=$((nrepo + 1))
      info "work $rel: $sum"
    fi
  done < <(work_repos)
  find "$out/repos" -depth -type d -empty -delete 2>/dev/null || true
  (( DRY_RUN )) || info "work: $nfull folder(s) saved whole, unpushed work from $nrepo repo(s)"
}

work_restore_repo() {
  local src=$1 rel=$2
  local repo="$DEV_ROOT/$rel" branch head ref b p
  if [[ ! -e $repo/.git ]]; then
    warn "work $rel: not cloned here — its saved work is in $src"
    return 0
  fi
  if [[ -n $(git -C "$repo" status --porcelain 2>/dev/null) ]]; then
    warn "work $rel: has local changes, left alone — saved work is in $src"
    return 0
  fi
  IFS=$'\t' read -r branch head < "$src/head.tsv"

  if [[ -f $src/unpushed.bundle ]]; then
    if git -C "$repo" fetch -q "$src/unpushed.bundle" '+refs/heads/*:refs/keepsake/*' '+HEAD:refs/keepsake-head' 2>/dev/null; then
      while IFS= read -r ref; do
        b=${ref#refs/keepsake/}
        if ! git -C "$repo" show-ref -q --verify "refs/heads/$b"; then
          git -C "$repo" branch -q --no-track "$b" "$ref"
        elif ! git -C "$repo" merge-base --is-ancestor "$ref" "$b"; then
          if [[ $(git -C "$repo" symbolic-ref -q --short HEAD) == "$b" ]]; then
            git -C "$repo" merge -q --ff-only "$ref" >/dev/null 2>&1
          else
            git -C "$repo" merge-base --is-ancestor "$b" "$ref" && git -C "$repo" branch -q -f "$b" "$ref"
          fi || warn "work $rel: branch $b has diverged — saved version is refs/keepsake/$b"
        fi
      done < <(git -C "$repo" for-each-ref --format='%(refname)' refs/keepsake/)
    else
      warn "work $rel: could not read unpushed.bundle — is the clone up to date?"
    fi
  fi

  if [[ $branch == HEAD ]]; then
    git -C "$repo" checkout -q --detach "$head" 2>/dev/null || true
  else
    git -C "$repo" checkout -q "$branch" 2>/dev/null || true
  fi
  if [[ -f $src/changes.patch ]]; then
    git -C "$repo" apply --binary "$src/changes.patch" 2>/dev/null \
      || git -C "$repo" apply --binary --3way "$src/changes.patch" 2>/dev/null \
      || warn "work $rel: uncommitted changes did not apply (made on ${head:0:9}) — see $src/changes.patch"
  fi
  if [[ -f $src/untracked.tar.gz ]]; then
    tar -C "$repo" --skip-old-files -xzf "$src/untracked.tar.gz" || warn "work $rel: untracked files not fully restored"
  fi
  for p in "$src"/stash-*.patch; do
    [[ -e $p ]] && info "work $rel: a stash was saved as $p (git apply to use it)"
  done
  return 0
}

dev_restore_work() {
  local src="$1/dev/work" kind rel
  [[ -d $src ]] || return 0
  while IFS=$'\t' read -r kind rel; do
    [[ -n $rel ]] || continue
    if [[ -e $DEV_ROOT/$rel ]]; then
      info "work $rel: already exists, left alone"
    elif (( DRY_RUN )); then
      printf '  work %s\n' "$rel"
    else
      mkdir -p "$DEV_ROOT"
      tar -C "$DEV_ROOT" -xzf "$src/full/$rel.tar.gz" || warn "work $rel: restore failed"
    fi
  done < "$src/FULL.tsv"
  while IFS= read -r rel; do
    [[ -n $rel ]] || continue
    if (( DRY_RUN )); then printf '  work %s (unpushed work)\n' "$rel"; continue; fi
    work_restore_repo "$src/repos/$rel" "$rel"
  done < "$src/REPOS.txt"
}
