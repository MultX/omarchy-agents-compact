#!/usr/bin/env bash
set -euo pipefail

src=$(cd -- "$(dirname -- "$0")" && pwd)
dest="${XDG_CONFIG_HOME:-$HOME/.config}/omarchy/plugins/mtx.agents"

mkdir -p "$dest/i18n"
install -m 0644 "$src/manifest.json" "$dest/manifest.json"
install -m 0644 "$src/Panel.qml" "$dest/Panel.qml"
install -m 0755 "$src/fetch_usage.py" "$dest/fetch_usage.py"
install -m 0644 "$src/i18n/en.json" "$dest/i18n/en.json"
install -m 0644 "$src/i18n/ru.json" "$dest/i18n/ru.json"

printf 'Installed mtx.agents to %s\n' "$dest"
printf 'Enable it in ~/.config/omarchy/shell.json by replacing "omarchy.agents" with "mtx.agents".\n'
