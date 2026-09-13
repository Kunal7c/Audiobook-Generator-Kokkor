#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# genAudiobook.sh — launcher for the Kokoro Audiobook Studio (EPUB → WAV)
#
# - Works no matter where this script is placed, and no matter where it is
#   run from. The project (gui.py + .venv) is found via:
#       1. $AUDIOPROJECT_DIR, if set
#       2. This script's own directory (if the project lives next to the .sh)
#       3. The default install location below
# - Activates the archAI1 conda environment (where the Kokoro TTS model is)
# - Starts the web GUI with the project's virtualenv python:
#       http://127.0.0.1:7860
#
# Usage:
#   ./genAudiobook.sh                 # start the GUI on port 7860
#   ./genAudiobook.sh --port 8000     # custom port (any gui.py flag works)
#   ./genAudiobook.sh --host 0.0.0.0  # custom bind address
# ---------------------------------------------------------------------------

set -u

# --- Locate the project (marker file: gui.py) --------------------------------
DEFAULT_PROJECT_DIR="/home/kunalc/SATA1TB/AI/dpHarness/tts-book-download"

is_project() { [ -f "$1/gui.py" ]; }

SCRIPT_DIR="$(dirname "$(readlink -f "$0" 2>/dev/null || realpath "$0" 2>/dev/null || printf '%s\n' "$0")")"

PROJECT_DIR=""
if [ -n "${AUDIOPROJECT_DIR:-}" ] && is_project "$AUDIOPROJECT_DIR"; then
  PROJECT_DIR="$AUDIOPROJECT_DIR"
elif is_project "$SCRIPT_DIR"; then
  PROJECT_DIR="$SCRIPT_DIR"
elif is_project "$DEFAULT_PROJECT_DIR"; then
  PROJECT_DIR="$DEFAULT_PROJECT_DIR"
fi

if [ -z "$PROJECT_DIR" ]; then
  echo "ERROR: cannot find the Audiobook Studio project (need gui.py)." >&2
  echo "       Set AUDIOPROJECT_DIR=/path/to/tts-book-download and try again." >&2
  exit 1
fi
PROJECT_DIR="$(cd "$PROJECT_DIR" && pwd)"
cd "$PROJECT_DIR" || { echo "ERROR: cannot cd to $PROJECT_DIR" >&2; exit 1; }

# --- Conda environment: archAI1 (Kokoro TTS model) --------------------------
# conda is not initialized in non-interactive shells, so load its shell hook
# first — via conda on PATH or from a standard install location.
CONDA_CMD=""
if command -v conda >/dev/null 2>&1; then
  CONDA_CMD="$(command -v conda)"
else
  for base in /opt/miniconda3 "$HOME/miniconda3" "$HOME/miniforge3" \
              "$HOME/anaconda3" "$HOME/mambaforge"; do
    if [ -x "$base/bin/conda" ]; then
      CONDA_CMD="$base/bin/conda"
      break
    fi
  done
fi

if [ -n "$CONDA_CMD" ]; then
  eval "$("$CONDA_CMD" shell.bash hook)"
  conda activate archAI1 || echo "WARNING: conda activate archAI1 failed" >&2
else
  echo "WARNING: conda not found — skipping archAI1 activation" >&2
fi

# --- Python interpreter: prefer the project's virtualenv (full GUI stack) ---
if [ -x "$PROJECT_DIR/.venv/bin/python" ]; then
  PYTHON="$PROJECT_DIR/.venv/bin/python"
else
  echo "WARNING: $PROJECT_DIR/.venv not found — falling back to conda env python" >&2
  PYTHON="python"
fi

exec "$PYTHON" gui.py "$@"
