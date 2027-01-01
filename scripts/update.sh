#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ "${1:-}" == "--managed" ]]; then
  shift
  exec python3 "$REPO_ROOT/scripts/managed_install.py" update --repository "$REPO_ROOT" "$@"
fi
python3 -I "$REPO_ROOT/scripts/managed_install.py" checkout-guard update

git_here() {
  git -C "$REPO_ROOT" "$@"
}

require_clean() {
  local changes
  changes=$(git_here status --porcelain)
  if [[ -n "$changes" ]]; then
    printf '%s\n' "Refusing to update because the working tree has local changes." >&2
    printf '%s\n' "Review and commit or stash them before running scripts/update.sh." >&2
    exit 1
  fi
}

preflight() (
  # Use the same installer and editable import checks as the final activation.
  # Keep all test launches, caches and desktop files away from the user's profile.
  local stage
  stage=$(mktemp -d)
  trap 'rm -rf -- "$stage"' EXIT
  mkdir -m 700 "$stage/source" "$stage/home" "$stage/runtime"
  git_here archive --format=tar "$1" | tar -x -C "$stage/source"
  export UV_CACHE_DIR="${UV_CACHE_DIR:-$(uv cache dir)}"
  # Preserve the caller's GStreamer search order before switching profiles.
  # A colon in a directory name would add unintended search paths.
  local data="${XDG_DATA_HOME:-}" plugins plugin_key=GST_PLUGIN_PATH existing
  [[ "$data" = /* ]] || data="$HOME/.local/share"
  plugins="${data%/}/gstreamer-1.0/plugins"
  if [[ -d "$plugins" && "$plugins" != *:* ]]; then
    if [[ -v GST_PLUGIN_PATH_1_0 ]]; then
      plugin_key=GST_PLUGIN_PATH_1_0
    fi
    existing="${!plugin_key-}"
    if [[ ":${existing}:" != *":$plugins:"* ]]; then
      export "$plugin_key=${existing:+$existing:}$plugins"
    fi
  fi
  unset GST_REGISTRY GST_REGISTRY_1_0
  export HOME="$stage/home" XDG_RUNTIME_DIR="$stage/runtime"
  export XDG_CONFIG_HOME="$HOME/config" XDG_DATA_HOME="$HOME/data"
  export XDG_STATE_HOME="$HOME/state" XDG_CACHE_HOME="$HOME/cache"
  export GSETTINGS_BACKEND=memory DBUS_SESSION_BUS_ADDRESS="unix:path=$stage/no-session-bus"
  unset DISPLAY WAYLAND_DISPLAY PYTHONPATH PYTHONHOME
  "$stage/source/scripts/install.sh"
)

update_checkout() {
  if (($#)); then
    printf 'Usage: %s [--managed [options]]\n' "$0" >&2
    exit 2
  fi
  local original candidate branch
  require_clean
  original=$(git_here rev-parse HEAD)
  branch=$(git_here symbolic-ref HEAD)
  git_here fetch
  candidate=$(git_here rev-parse --verify '@{upstream}^{commit}')
  if ! git_here merge-base --is-ancestor "$original" "$candidate"; then
    printf '%s\n' "The upstream revision is not a fast-forward. Review your branch." >&2
    exit 1
  fi
  if [[ "$original" == "$candidate" ]]; then
    exec "$REPO_ROOT/scripts/install.sh"
  fi

  printf '%s\n' "Checking the proposed upgrade before changing the checkout"
  preflight "$candidate"
  python3 -I "$REPO_ROOT/scripts/managed_install.py" checkout-guard update
  require_clean
  [[ "$(git_here rev-parse HEAD)" == "$original" && "$(git_here symbolic-ref HEAD)" == "$branch" ]]
  python3 -I "$REPO_ROOT/scripts/desktop_integration.py" stop "$REPO_ROOT/.venv/bin/halo-gtk"
  require_clean
  [[ "$(git_here rev-parse HEAD)" == "$original" && "$(git_here symbolic-ref HEAD)" == "$branch" ]]
  git_here merge --ff-only "$candidate"
  if ! "$REPO_ROOT/scripts/install.sh"; then
    # Never discard edits or move a branch switched by another process.
    if [[ "$(git_here rev-parse HEAD)" == "$candidate" &&
          "$(git_here symbolic-ref HEAD)" == "$branch" ]] &&
       changes=$(git_here status --porcelain) && [[ -z "$changes" ]]; then
      git_here reset --keep "$original"
      printf '%s\n' "Upgrade failed. Restored the previous checkout." >&2
    else
      printf 'Checkout changed during upgrade. Review it before restoring %s.\n' "$original" >&2
    fi
    exit 1
  fi
}

update_checkout "$@"
