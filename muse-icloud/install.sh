#!/usr/bin/env bash
# muse-icloud installer for the Muse cloud computer (Linux / macOS; also runs in Git Bash on Windows).
# Usage:  bash install.sh
# Idempotent: safe to re-run.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="$HOME/.local/share/muse-icloud"
BIN_DIR="$HOME/.local/bin"
PYTHON_BIN="${PYTHON_BIN:-}"

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

if [ -z "$PYTHON_BIN" ]; then
  for cand in python3 python; do
    if command -v "$cand" >/dev/null 2>&1; then PYTHON_BIN="$cand"; break; fi
  done
fi
[ -n "$PYTHON_BIN" ] || die "python3 not found. Install Python >= 3.10 first."
command -v "$PYTHON_BIN" >/dev/null 2>&1 || die "PYTHON_BIN ($PYTHON_BIN) not found."

"$PYTHON_BIN" - <<'PY' || die "Python >= 3.10 is required."
import sys
raise SystemExit(0 if sys.version_info >= (3, 10) else 1)
PY

say "[1/5] Python: $("$PYTHON_BIN" --version 2>&1)"
mkdir -p "$DATA_DIR" "$BIN_DIR"

find_venv_python() {
  if [ -x "$DATA_DIR/venv/bin/python" ]; then
    printf '%s' "$DATA_DIR/venv/bin/python"
  elif [ -x "$DATA_DIR/venv/Scripts/python.exe" ]; then
    printf '%s' "$DATA_DIR/venv/Scripts/python.exe"
  fi
}

# ---------------------------------------------------------------------------
# [2/5] Install pyicloud into an isolated venv (fallback: pip --user)
# ---------------------------------------------------------------------------
MODE_FILE="$DATA_DIR/install-mode"
MODE="venv"
VENV_PY="$(find_venv_python || true)"

if [ -n "$VENV_PY" ] && "$VENV_PY" -c "import pyicloud" >/dev/null 2>&1; then
  say "[2/5] Reusing existing venv at $DATA_DIR/venv"
else
  say "[2/5] Creating venv and installing pyicloud (network needed)..."
  rm -rf "$DATA_DIR/venv"
  if "$PYTHON_BIN" -m venv "$DATA_DIR/venv" >/dev/null 2>&1; then
    VENV_PY="$(find_venv_python || true)"
    [ -n "$VENV_PY" ] || die "venv created but python executable not found in $DATA_DIR/venv"
    "$VENV_PY" -m pip install --quiet --upgrade pip >/dev/null 2>&1 || true
    if ! "$VENV_PY" -m pip install --quiet "pyicloud" 2>"$DATA_DIR/pip-error.log"; then
      cat "$DATA_DIR/pip-error.log" >&2 || true
      die "pip install pyicloud failed inside venv. Check network / retry."
    fi
  else
    say "      venv creation failed (missing python3-venv?). Falling back to pip --user."
    MODE="user"
    if ! "$PYTHON_BIN" -m pip install --quiet --user --break-system-packages "pyicloud" 2>"$DATA_DIR/pip-error.log"; then
      "$PYTHON_BIN" -m pip install --quiet --user "pyicloud" 2>>"$DATA_DIR/pip-error.log" || {
        cat "$DATA_DIR/pip-error.log" >&2 || true
        die "pip install pyicloud failed. On Debian/Ubuntu try: apt-get install -y python3-venv python3-pip"
      }
    fi
  fi
fi
printf '%s\n' "$MODE" > "$MODE_FILE"

# ---------------------------------------------------------------------------
# [3/5] Copy the tool
# ---------------------------------------------------------------------------
say "[3/5] Installing tool files to $DATA_DIR"
cp "$HERE/icloud_tool.py" "$DATA_DIR/icloud_tool.py"
chmod 755 "$DATA_DIR/icloud_tool.py" 2>/dev/null || true
[ -f "$HERE/SKILL.md" ] && cp "$HERE/SKILL.md" "$DATA_DIR/SKILL.md"
[ -f "$HERE/README.md" ] && cp "$HERE/README.md" "$DATA_DIR/README.md"

# ---------------------------------------------------------------------------
# [4/5] Wrapper on PATH: ~/.local/bin/muse-icloud
# ---------------------------------------------------------------------------
say "[4/5] Creating launcher $BIN_DIR/muse-icloud"
if [ "$MODE" = "venv" ]; then
  cat > "$BIN_DIR/muse-icloud" <<EOF
#!/bin/sh
exec "$VENV_PY" "$DATA_DIR/icloud_tool.py" "\$@"
EOF
else
  PY_ABS="$(command -v "$PYTHON_BIN")"
  cat > "$BIN_DIR/muse-icloud" <<EOF
#!/bin/sh
exec "$PY_ABS" "$DATA_DIR/icloud_tool.py" "\$@"
EOF
fi
chmod 755 "$BIN_DIR/muse-icloud" 2>/dev/null || true

# Make sure ~/.local/bin is on PATH for future login shells (idempotent).
for rc in "$HOME/.bashrc" "$HOME/.profile"; do
  [ -f "$rc" ] || continue
  if ! grep -q 'muse-icloud PATH' "$rc" 2>/dev/null; then
    case ":$PATH:" in
      *":$BIN_DIR:"*) ;;  # already on PATH, no rc edit needed
      *)
        printf '\n# muse-icloud PATH\nexport PATH="%s:$PATH"\n' "$BIN_DIR" >> "$rc"
        ;;
    esac
  fi
done

# ---------------------------------------------------------------------------
# [5/5] Self-test through the wrapper
# ---------------------------------------------------------------------------
say "[5/5] Self-test"
if "$BIN_DIR/muse-icloud" selftest >"$DATA_DIR/selftest.out" 2>"$DATA_DIR/selftest.err"; then
  SELFTEST="ok"
else
  SELFTEST="failed"
fi

case ":$PATH:" in
  *":$BIN_DIR:"*) ON_PATH="yes" ;;
  *) ON_PATH="no" ;;
esac

cat <<EOF

muse-icloud installed.
  launcher : $BIN_DIR/muse-icloud
  library  : $DATA_DIR/icloud_tool.py
  selftest : $SELFTEST
  on PATH  : $ON_PATH  (if "no", call $BIN_DIR/muse-icloud directly or: export PATH="$BIN_DIR:\$PATH")

Next:
  export ICLOUD_EMAIL="your-apple-id@example.com"
  export ICLOUD_PASSWORD="xxxx-xxxx-xxxx-xxxx"   # App-specific password (recommended)
  muse-icloud auth login --email "\$ICLOUD_EMAIL"
EOF

if [ "$SELFTEST" != "ok" ]; then
  printf -- '--- selftest stdout ---\n' >&2
  cat "$DATA_DIR/selftest.out" >&2 || true
  printf -- '--- selftest stderr ---\n' >&2
  cat "$DATA_DIR/selftest.err" >&2 || true
  exit 1
fi
