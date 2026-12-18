# ---------------------------------------------------------------------------
# studio/prefs.py — persisted UI preferences
# Responsibility: remember the last source/output folder across restarts.
# Stored in .studio_prefs.json at the project root (gitignored).
# ---------------------------------------------------------------------------
import json
import threading

from .app import BASE_DIR

_PREFS_FILE = BASE_DIR / ".studio_prefs.json"
_lock = threading.Lock()


def _read() -> dict:
    try:
        data = json.loads(_PREFS_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def get_pref(key: str, default: str = "") -> str:
    with _lock:
        return _read().get(key) or default


def save_pref(key: str, value: str) -> None:
    with _lock:
        data = _read()
        data[key] = value
        _PREFS_FILE.write_text(json.dumps(data, indent=2))
