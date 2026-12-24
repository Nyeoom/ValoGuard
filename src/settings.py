"""Persistent user settings for ValoGuard."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path

APP_DIR_NAME = "ValoGuard"
SETTINGS_FILE_NAME = "settings.json"

# Auto-requeue is opt-in because unwanted re-queues lead to agent-select dodges.
# Auto-locking is on by default so a manually started queue does not dodge either.
DEFAULT_SETTINGS = {
    "auto_requeue": False,
    "auto_lock_agent": True,
}


class SettingsError(Exception):
    """Raised when settings cannot be validated or persisted."""


def default_settings_path() -> Path:
    """Return a writable per-user path for settings.json."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / APP_DIR_NAME / SETTINGS_FILE_NAME
    return Path.home() / ".config" / "valoguard" / SETTINGS_FILE_NAME


def validate_updates(updates) -> dict:
    """Validate a partial settings update and return only known keys."""
    if not isinstance(updates, dict):
        raise SettingsError("Settings update must be an object.")
    clean = {}
    for key, value in updates.items():
        if key not in DEFAULT_SETTINGS:
            raise SettingsError(f"Unknown setting: {key}")
        if not isinstance(value, bool):
            raise SettingsError(f"Setting '{key}' must be true or false.")
        clean[key] = value
    return clean


class SettingsStore:
    """Thread-safe JSON-backed settings store with atomic writes."""

    def __init__(self, path=None):
        self.path = Path(path) if path is not None else default_settings_path()
        self._lock = threading.RLock()
        self._settings = dict(DEFAULT_SETTINGS)
        self.load_error = None
        self.load()

    def load(self) -> dict:
        with self._lock:
            loaded = dict(DEFAULT_SETTINGS)
            self.load_error = None
            try:
                raw = self.path.read_text(encoding="utf-8")
            except FileNotFoundError:
                raw = None
            except OSError as exc:
                self.load_error = f"Could not read settings file: {exc}"
                raw = None

            if raw is not None:
                try:
                    parsed = json.loads(raw)
                except ValueError as exc:
                    self.load_error = f"Settings file is not valid JSON: {exc}"
                else:
                    if not isinstance(parsed, dict):
                        self.load_error = "Settings file must contain a JSON object."
                    else:
                        for key, default in DEFAULT_SETTINGS.items():
                            value = parsed.get(key, default)
                            if isinstance(value, bool):
                                loaded[key] = value
                            else:
                                self.load_error = f"Ignored invalid value for setting '{key}'."
            self._settings = loaded
            return dict(loaded)

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._settings)

    def update(self, updates) -> dict:
        with self._lock:
            clean = validate_updates(updates)
            merged = dict(self._settings)
            merged.update(clean)
            self._write(merged)
            self._settings = merged
            return dict(merged)

    def _write(self, settings: dict) -> None:
        tmp_path = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                dir=str(self.path.parent), prefix=".settings-", suffix=".tmp"
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(settings, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
            tmp_path = None
        except OSError as exc:
            raise SettingsError(f"Could not save settings: {exc}") from exc
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
