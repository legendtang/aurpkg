#!/usr/bin/env bash
set -euo pipefail

# Push one or more package directories from HEAD of this monorepo to AUR.
# Uses `git archive HEAD <pkg>` so only tracked files are synced, and SSH
# ControlMaster multiplexing to avoid repeated handshakes against aur.archlinux.org.
#
# Usage: push_aur.sh <pkg1> [pkg2 ...]

if [[ $# -eq 0 ]]; then
  echo "No packages specified to push to AUR."
  exit 0
fi

GIT_AUTHOR_NAME="${AUR_GIT_NAME:-Wensheng Tang}"
GIT_AUTHOR_EMAIL="${AUR_GIT_EMAIL:-sp3478@gmail.com}"

ctrl_dir=$(mktemp -d)
work_base=$(mktemp -d)
cleanup() {
  ssh -S "$ctrl_dir/aur.sock" -O exit aur@aur.archlinux.org 2>/dev/null || true
  rm -rf "$ctrl_dir" "$work_base"
}
trap cleanup EXIT

export GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=yes -o ControlMaster=auto -o ControlPath=$ctrl_dir/aur.sock -o ControlPersist=60"

retry() {
  local attempts=$1 delay=$2
  shift 2
  local i
  for ((i = 1; i <= attempts; i++)); do
    if "$@"; then
      return 0
    fi
    if ((i < attempts)); then
      echo "Command failed (attempt $i/$attempts), retrying in ${delay}s..." >&2
      sleep "$delay"
    fi
  done
  return 1
}

pushed=()
unchanged=()
failed=()

for pkg in "$@"; do
  echo "::group::Sync $pkg to AUR"
  if [[ ! -f "$pkg/PKGBUILD" || ! -f "$pkg/.SRCINFO" ]]; then
    echo "::error::Missing PKGBUILD or .SRCINFO in $pkg/"
    failed+=("$pkg")
    echo "::endgroup::"
    continue
  fi

  aur_dir="$work_base/$pkg"
  if ! retry 3 5 git clone "ssh://aur@aur.archlinux.org/${pkg}.git" "$aur_dir"; then
    echo "::error::Failed to clone AUR repo for $pkg"
    failed+=("$pkg")
    echo "::endgroup::"
    continue
  fi

  # Clear working tree in AUR clone while keeping .git
  find "$aur_dir" -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +

  # Export only git-tracked files from HEAD for this package
  git archive HEAD "$pkg" | tar -x --strip-components=1 -C "$aur_dir"

  commit_msg=$(git log -n 1 --pretty='%B' -- "$pkg" | sed -e :a -e '/^\n*$/{$d;N;ba' -e '}')
  if [[ -n "${GITHUB_REPOSITORY:-}" && -n "${GITHUB_RUN_ID:-}" ]]; then
    full_msg="${commit_msg}

Synced from https://github.com/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}"
  else
    full_msg="${commit_msg}"
  fi

  rc=0
  (
    cd "$aur_dir"
    git config user.name "$GIT_AUTHOR_NAME"
    git config user.email "$GIT_AUTHOR_EMAIL"

    if ! git rev-parse --verify HEAD >/dev/null 2>&1; then
      git symbolic-ref HEAD refs/heads/master
    fi

    git add -A
    if git rev-parse --verify HEAD >/dev/null 2>&1 && git diff --cached --quiet; then
      exit 10
    fi

    git commit -m "$full_msg"
    retry 3 5 git push origin HEAD:master
  ) || rc=$?

  if [[ $rc -eq 0 ]]; then
    echo "Pushed $pkg to AUR."
    pushed+=("$pkg")
  elif [[ $rc -eq 10 ]]; then
    echo "$pkg is already up to date on AUR."
    unchanged+=("$pkg")
  else
    echo "::error::Failed to push $pkg to AUR (exit $rc)"
    failed+=("$pkg")
  fi
  echo "::endgroup::"
done

echo "Summary: pushed=${#pushed[@]} (${pushed[*]:-none}), unchanged=${#unchanged[@]} (${unchanged[*]:-none}), failed=${#failed[@]} (${failed[*]:-none})"

if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  {
    echo "### AUR Sync Summary"
    echo "- **Pushed**: ${pushed[*]:-none}"
    echo "- **Unchanged**: ${unchanged[*]:-none}"
    echo "- **Failed**: ${failed[*]:-none}"
  } >> "$GITHUB_STEP_SUMMARY"
fi

if [[ ${#failed[@]} -gt 0 ]]; then
  exit 1
fi
