#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DEST="${HOME}/.gemini/config/plugins/agy-cursor"
BIN_DIR="${HOME}/.local/bin"
UNINSTALL=0

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --bin-dir DIR      Directory for the agy-cursor symlink (default: ~/.local/bin)
  --plugin-dir DIR   Antigravity plugin directory (default: ~/.gemini/config/plugins/agy-cursor)
  --uninstall        Remove installed plugin and CLI symlink
  -h, --help         Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bin-dir)
      BIN_DIR="$2"
      shift 2
      ;;
    --plugin-dir)
      PLUGIN_DEST="$2"
      shift 2
      ;;
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

BIN_DEST="${BIN_DIR}/agy-cursor"

if [[ "${UNINSTALL}" -eq 1 ]]; then
  rm -rf "${PLUGIN_DEST}"
  if [[ -L "${BIN_DEST}" && "$(readlink -f "${BIN_DEST}")" == "${REPO_DIR}/bin/agy-cursor" ]]; then
    rm -f "${BIN_DEST}"
  fi
  echo "Uninstalled agy-cursor plugin and CLI symlink."
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required (>= 3.10)." >&2
  exit 1
fi

python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || {
  echo "Error: Python 3.10+ is required." >&2
  exit 1
}

chmod +x "${REPO_DIR}/bin/agy-cursor"

mkdir -p "${BIN_DIR}"
ln -sfn "${REPO_DIR}/bin/agy-cursor" "${BIN_DEST}"

# Resolve absolute executable path in the installed plugin config so GUI apps
# launched from a desktop menu can start the MCP server even if ~/.local/bin
# is not in their PATH.
rm -rf "${PLUGIN_DEST}"
mkdir -p "${PLUGIN_DEST}/skills/screen-control"
cp "${REPO_DIR}/plugin/plugin.json" "${PLUGIN_DEST}/plugin.json"
cp "${REPO_DIR}/plugin/skills/screen-control/SKILL.md" "${PLUGIN_DEST}/skills/screen-control/SKILL.md"

python3 - "${PLUGIN_DEST}/mcp_config.json" "${BIN_DEST}" <<'PY'
import json, sys
out_path, bin_path = sys.argv[1], sys.argv[2]
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(
        {"mcpServers": {"agy-cursor": {"command": bin_path, "args": ["mcp"]}}},
        fh,
        indent=2,
    )
    fh.write("\n")
PY

echo "Installed agy-cursor:"
echo "  CLI:    ${BIN_DEST} -> ${REPO_DIR}/bin/agy-cursor"
echo "  Plugin: ${PLUGIN_DEST}"

case ":${PATH}:" in
  *":${BIN_DIR}:"*) ;;
  *)
    echo "Note: ${BIN_DIR} is not in your PATH. Add it to your shell profile:"
    echo "  export PATH=\"${BIN_DIR}:\$PATH\""
    ;;
esac

echo ""
echo "Environment check (agy-cursor doctor):"
"${BIN_DEST}" doctor || echo "(Install the missing dependencies above before connecting.)"
if command -v gsettings >/dev/null 2>&1 &&
  [[ "$(gsettings get org.gnome.desktop.interface toolkit-accessibility 2>/dev/null)" == "false" ]]; then
  echo ""
  echo "Browsers hide page text from fast mode until you run: agy-cursor a11y on  (then restart them)"
fi
echo ""
echo "Next: run /mcp (or restart agy) in CLI, or check Plugins > Installed in Antigravity GUI."
