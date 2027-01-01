#!/usr/bin/env bash
set -euo pipefail
REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ "${1:-}" == "--managed" ]]; then
  shift
  exec python3 "$REPO_ROOT/scripts/managed_install.py" uninstall "$@"
fi
python3 -I "$REPO_ROOT/scripts/managed_install.py" checkout-guard uninstall

APP_ID="io.github.JamesFromFL.HaloGtk"
APP_NAME="halo-gtk"
DATA_HOME="${XDG_DATA_HOME:-}"
[[ "$DATA_HOME" = /* ]] || DATA_HOME="$HOME/.local/share"
BIN_DIR="$HOME/.local/bin"
DESKTOP_DIR="$DATA_HOME/applications"
ICON_THEME_DIR="$DATA_HOME/icons/hicolor"
SCHEMA_DIR="$DATA_HOME/glib-2.0/schemas"

log() {
  printf '%s\n' "$*"
}

refresh_caches() {
  if command -v glib-compile-schemas >/dev/null 2>&1 && [ -d "$SCHEMA_DIR" ]; then
    glib-compile-schemas "$SCHEMA_DIR"
  fi

  if command -v update-desktop-database >/dev/null 2>&1 && [ -d "$DESKTOP_DIR" ]; then
    update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
  fi

  if command -v gtk-update-icon-cache >/dev/null 2>&1 && [ -f "$ICON_THEME_DIR/index.theme" ]; then
    gtk-update-icon-cache -q "$ICON_THEME_DIR" >/dev/null 2>&1 || true
  fi
}

main() {
  local icon

  if [ "$#" -ne 0 ]; then
    printf 'Usage: %s\n' "$0" >&2
    exit 2
  fi

  python3 -I "$REPO_ROOT/scripts/desktop_integration.py" check-owner \
    "$BIN_DIR/$APP_NAME" "$DESKTOP_DIR/$APP_ID.desktop" "$REPO_ROOT/data/$APP_ID.desktop"

  log "Removing launcher"
  rm -f "$BIN_DIR/$APP_NAME"

  log "Removing autostart entry"
  python3 -I "$REPO_ROOT/scripts/managed_install.py" remove-checkout-autostart

  log "Removing desktop file"
  rm -f "$DESKTOP_DIR/$APP_ID.desktop"

  log "Removing icons"
  for icon in "$ICON_THEME_DIR"/*/apps/"$APP_ID.png"; do
    [ -e "$icon" ] || continue
    if [[ ! -L "$icon" ]] && cmp -s "$icon" "$REPO_ROOT/data/icons/hicolor/${icon#"$ICON_THEME_DIR/"}"; then
      rm -f "$icon"
    fi
  done

  log "Removing GSettings schema"
  local schema="$SCHEMA_DIR/$APP_ID.gschema.xml"
  if [[ ! -L "$schema" ]] && cmp -s "$schema" "$REPO_ROOT/data/$APP_ID.gschema.xml"; then
    rm -f "$schema"
  fi

  log "Refreshing desktop caches"
  refresh_caches

  log "Uninstalled Halo desktop integration"
  log "Ring credentials and user data were preserved"
}

main "$@"
