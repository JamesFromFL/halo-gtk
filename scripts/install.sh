#!/usr/bin/env bash
set -euo pipefail

APP_ID="io.github.JamesFromFL.HaloGtk"
APP_NAME="halo-gtk"
REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ "${1:-}" == "--managed" ]]; then
  shift
  exec python3 "$REPO_ROOT/scripts/managed_install.py" install --repository "$REPO_ROOT" "$@"
fi
python3 -I "$REPO_ROOT/scripts/managed_install.py" checkout-guard install
DATA_HOME="${XDG_DATA_HOME:-}"
[[ "$DATA_HOME" = /* ]] || DATA_HOME="$HOME/.local/share"
BIN_DIR="$HOME/.local/bin"
DESKTOP_DIR="$DATA_HOME/applications"
ICON_THEME_DIR="$DATA_HOME/icons/hicolor"
SCHEMA_DIR="$DATA_HOME/glib-2.0/schemas"
STAGE=""
ENVIRONMENT=""
SWAP_ATTEMPTED=0
SWAPPED=0
# The installer owns only this checkout's runtime, even from another activated venv.
unset VIRTUAL_ENV UV_PROJECT_ENVIRONMENT

log() {
  printf '%s\n' "$*"
}

require_command() {
  if ! command -v "$1" >/dev/null 2>&1; then
    printf 'Missing required command: %s\n' "$1" >&2
    exit 1
  fi
}

require_gi_namespace() {
  local namespace="$1"
  local version="$2"
  local package_hint="$3"

  if ! "$ENVIRONMENT/bin/python" -I -c "import gi; gi.require_version('$namespace', '$version'); repo = __import__('gi.repository', fromlist=['$namespace']); getattr(repo, '$namespace')" >/dev/null 2>&1; then
    printf 'Missing required GI namespace: %s-%s\n' "$namespace" "$version" >&2
    printf 'Install the system package first: %s\n' "$package_hint" >&2
    exit 1
  fi
}

require_adw_version() {
  if ! "$ENVIRONMENT/bin/python" -I -c "import gi; gi.require_version('Adw', '1'); from gi.repository import Adw; raise SystemExit(0 if (Adw.get_major_version(), Adw.get_minor_version()) >= (1, 5) else 1)" >/dev/null 2>&1; then
    printf 'Halo requires libadwaita 1.5 or newer.\n' >&2
    printf 'Upgrade the system libadwaita package before installing Halo.\n' >&2
    exit 1
  fi
}

require_gst_element() {
  local element="$1"
  local package_hint="$2"

  if ! "$ENVIRONMENT/bin/python" -I -c "import gi; gi.require_version('Gst', '1.0'); from gi.repository import Gst; Gst.init(None); raise SystemExit(0 if Gst.ElementFactory.find('$element') else 1)" >/dev/null 2>&1; then
    printf 'Missing required GStreamer element: %s\n' "$element" >&2
    printf 'Install the system package first: %s\n' "$package_hint" >&2
    exit 1
  fi
}

require_any_gst_element() {
  local package_hint="$1"
  shift
  local elements="$*"

  if ! "$ENVIRONMENT/bin/python" -I -c "import gi; gi.require_version('Gst', '1.0'); from gi.repository import Gst; Gst.init(None); raise SystemExit(0 if any(Gst.ElementFactory.find(name) for name in '$elements'.split()) else 1)" >/dev/null 2>&1; then
    printf 'Missing required GStreamer audio sink (tried: %s)\n' "$elements" >&2
    printf 'Install the system package first: %s\n' "$package_hint" >&2
    exit 1
  fi
}

refresh_caches() {
  if command -v glib-compile-schemas >/dev/null 2>&1; then
    glib-compile-schemas "$SCHEMA_DIR"
  else
    log "Skipping schema cache refresh: glib-compile-schemas not found"
  fi

  if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
  fi

  if command -v gtk-update-icon-cache >/dev/null 2>&1 && [ -f "$ICON_THEME_DIR/index.theme" ]; then
    gtk-update-icon-cache -q "$ICON_THEME_DIR" >/dev/null 2>&1 || true
  fi
}

stop_running_app() {
  python3 "$REPO_ROOT/scripts/desktop_integration.py" stop "$REPO_ROOT/.venv/bin/$APP_NAME"
}

install_launcher() {
  python3 "$REPO_ROOT/scripts/desktop_integration.py" launcher \
    "$BIN_DIR/$APP_NAME" "$REPO_ROOT/.venv/bin/$APP_NAME"
}

install_desktop_file() {
  python3 "$REPO_ROOT/scripts/desktop_integration.py" desktop \
    "$DESKTOP_DIR/$APP_ID.desktop" "$BIN_DIR/$APP_NAME" "$REPO_ROOT/data/$APP_ID.desktop"
}

install_icons() {
  local src size

  for src in "$REPO_ROOT"/data/icons/hicolor/*/apps/"$APP_ID.png"; do
    [ -f "$src" ] || continue
    size="$(basename "$(dirname "$(dirname "$src")")")"
    mkdir -p "$ICON_THEME_DIR/$size/apps"
    install -m 0644 "$src" "$ICON_THEME_DIR/$size/apps/$APP_ID.png"
  done
}

install_schema() {
  mkdir -p "$SCHEMA_DIR"
  install -m 0644 "$REPO_ROOT/data/$APP_ID.gschema.xml" "$SCHEMA_DIR/$APP_ID.gschema.xml"
}

validate_runtime() {
  require_gi_namespace Adw 1 libadwaita
  require_adw_version
  require_gi_namespace GdkPixbuf 2.0 gdk-pixbuf2
  require_gi_namespace GioUnix 2.0 glib2
  require_gi_namespace Graphene 1.0 graphene
  require_gi_namespace Gst 1.0 gstreamer
  require_gi_namespace Gtk 4.0 gtk4
  require_gi_namespace Notify 0.7 libnotify
  require_gi_namespace Secret 1 libsecret
  require_gst_element appsink gst-plugins-base
  require_gst_element appsrc gst-plugins-base
  require_gst_element audioconvert gst-plugins-base
  require_gst_element audioresample gst-plugins-base
  require_gst_element capsfilter gst-plugins-base
  require_gst_element pulsesrc gst-plugins-good
  require_gst_element queue gst-plugins-base
  require_gst_element videoconvert gst-plugins-base
  require_gst_element volume gst-plugins-base
  require_gst_element gtk4paintablesink gst-plugin-gtk4
  require_gst_element playbin gst-plugins-base
  require_any_gst_element "gst-plugins-good or gst-plugin-pipewire" \
    pulsesink pipewiresink autoaudiosink
}

finish_install() {
  local result=$?
  trap - EXIT
  if [[ -z "$STAGE" ]]; then
    exit "$result"
  fi
  if ((result != 0 && SWAPPED)) && [[ -d "$ENVIRONMENT" ]]; then
    if ! python3 -I "$REPO_ROOT/scripts/managed_install.py" checkout-swap "$STAGE" --restore; then
      printf 'Restore the previous environment from %s\n' "$ENVIRONMENT" >&2
      exit 1
    fi
  fi
  if ((SWAP_ATTEMPTED)); then
    python3 -I "$REPO_ROOT/scripts/managed_install.py" checkout-prune "$STAGE" ||
      printf 'Checkout cleanup incomplete. Preserved %s\n' "$STAGE" >&2
  else
    rm -rf -- "$STAGE"
  fi
  exit "$result"
}

prepare_environment() {
  if [[ -L "$REPO_ROOT/.venv" ]] || {
    [[ -e "$REPO_ROOT/.venv" ]] && [[ ! -f "$REPO_ROOT/.venv/pyvenv.cfg" ]]
  }; then
    printf '%s\n' "Refusing to replace an unrecognized or linked .venv." >&2
    exit 1
  fi

  python3 -I "$REPO_ROOT/scripts/managed_install.py" checkout-prune
  STAGE=$(mktemp -d "$REPO_ROOT/.halo-install.XXXXXXXX")
  trap finish_install EXIT
  ENVIRONMENT="$STAGE/candidate"
  export UV_PROJECT_ENVIRONMENT="$ENVIRONMENT"
  uv venv --system-site-packages --relocatable "$ENVIRONMENT"
  uv --project "$REPO_ROOT" sync --frozen --only-group build --no-build
  uv --project "$REPO_ROOT" sync --frozen --no-dev --group build --no-build-isolation
  validate_runtime
  "$ENVIRONMENT/bin/python" -I "$REPO_ROOT/scripts/ci_import_check.py"
  glib-compile-schemas --strict --dry-run "$REPO_ROOT/data"
}

main() {
  if [ "$#" -ne 0 ]; then
    printf 'Usage: %s\n' "$0" >&2
    exit 2
  fi

  require_command uv
  require_command python3
  require_command flock
  exec {install_lock}<"$REPO_ROOT"
  if ! flock -n "$install_lock"; then
    printf '%s\n' "Another checkout install is running. Retry after it finishes." >&2
    exit 1
  fi

  log "Checking locked dependency graph"
  uv --project "$REPO_ROOT" lock --check --offline

  require_command glib-compile-schemas
  log "Preparing and validating a replacement environment"
  prepare_environment

  stop_running_app
  SWAP_ATTEMPTED=1
  python3 -I "$REPO_ROOT/scripts/managed_install.py" checkout-swap "$STAGE"
  SWAPPED=1
  "$REPO_ROOT/.venv/bin/python" -I "$REPO_ROOT/scripts/ci_import_check.py"

  log "Installing desktop launcher and assets"
  install_launcher
  install_desktop_file
  install_icons
  install_schema

  log "Refreshing desktop caches"
  refresh_caches

  log "Installed Halo. Run it with: $APP_NAME"
}

main "$@"
