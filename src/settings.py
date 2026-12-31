"""Persistent user settings for ValoGuard."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from pathlib import Path

APP_DIR_NAME = "ValoGuard"
SETTINGS_FILE_NAME = "settings.json"

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

_BOOL_KEYS = frozenset(
    {
        "auto_requeue",
        "auto_lock_agent",
        "lock_random_agent",
        "auto_surrender",
        "stop_at_rank",
    }
)

# Movement rate is a percentage of the base anti-AFK pace: 100% pauses 6-10s
# after each burst, 200% pauses half as long, 50% twice as long.
MOVEMENT_RATE_MIN = 50
MOVEMENT_RATE_MAX = 200
MOVEMENT_RATE_DEFAULT = 100

# Competitive tiers from Riot's MMR payload: 3 = Iron 1 ... 27 = Radiant.
# The target defaults to the lowest rank (Iron 1) so enabling the option
# without picking a rank stops once the account is at the bottom.
STOP_AT_RANK_TIER_MIN = 3
STOP_AT_RANK_TIER_MAX = 27
STOP_AT_RANK_TIER_DEFAULT = 3

# Auto-requeue is opt-in because unwanted re-queues lead to agent-select dodges.
# When enabled, activating the bot also starts queueing from the lobby.
# Auto-locking is on by default so a manually started queue does not dodge either.
# lock_random_agent forces a random owned agent; when off, preferred_agent_id
# targets a specific agent (with a random fallback if unavailable). A missing
# preferred_agent_id also falls back to random.
# Auto-surrender is opt-in: it sends /ff at the start of round 5, votes yes
# (F5) on surrender votes, and retries at the start of the second half if the
# round-5 vote did not pass.
# stop_at_rank is opt-in: when enabled, the current act's competitive rank is
# checked before every auto-requeue and queueing stops once the rank is at or
# below stop_at_rank_tier.
DEFAULT_SETTINGS = {
    "auto_requeue": False,
    "auto_lock_agent": True,
    "lock_random_agent": True,
    "auto_surrender": False,
    "preferred_agent_id": None,
    "movement_rate": MOVEMENT_RATE_DEFAULT,
    "stop_at_rank": False,
    "stop_at_rank_tier": STOP_AT_RANK_TIER_DEFAULT,
}


class SettingsError(Exception):
    """Raised when settings cannot be validated or persisted."""


def default_settings_path() -> Path:
    """Return a writable per-user path for settings.json."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / APP_DIR_NAME / SETTINGS_FILE_NAME
    return Path.home() / ".config" / "valoguard" / SETTINGS_FILE_NAME


def _validate_value(key: str, value):
    if key in _BOOL_KEYS:
        if not isinstance(value, bool):
            raise SettingsError(f"Setting '{key}' must be true or false.")
        return value
    if key == "movement_rate":
        if isinstance(value, bool) or not isinstance(value, int):
            raise SettingsError(
                "Setting 'movement_rate' must be a whole number between "
                f"{MOVEMENT_RATE_MIN} and {MOVEMENT_RATE_MAX}."
            )
        if value < MOVEMENT_RATE_MIN or value > MOVEMENT_RATE_MAX:
            raise SettingsError(
                "Setting 'movement_rate' must be between "
                f"{MOVEMENT_RATE_MIN} and {MOVEMENT_RATE_MAX}."
            )
        return value
    if key == "stop_at_rank_tier":
        if isinstance(value, bool) or not isinstance(value, int):
            raise SettingsError(
                "Setting 'stop_at_rank_tier' must be a whole number between "
                f"{STOP_AT_RANK_TIER_MIN} and {STOP_AT_RANK_TIER_MAX}."
            )
        if value < STOP_AT_RANK_TIER_MIN or value > STOP_AT_RANK_TIER_MAX:
            raise SettingsError(
                "Setting 'stop_at_rank_tier' must be between "
                f"{STOP_AT_RANK_TIER_MIN} and {STOP_AT_RANK_TIER_MAX}."
            )
        return value
    if key == "preferred_agent_id":
        if value is None:
            return None
        if not isinstance(value, str):
            raise SettingsError(
                "Setting 'preferred_agent_id' must be a valid agent ID or null."
            )
        cleaned = value.strip().lower()
        if not cleaned:
            return None
        if not _UUID_RE.match(cleaned):
            raise SettingsError(
                "Setting 'preferred_agent_id' must be a valid agent ID or null."
            )
        return cleaned
    raise SettingsError(f"Unknown setting: {key}")


def validate_updates(updates) -> dict:
    """Validate a partial settings update and return only known keys."""
    if not isinstance(updates, dict):
        raise SettingsError("Settings update must be an object.")
    clean = {}
    for key, value in updates.items():
        if key not in DEFAULT_SETTINGS:
            raise SettingsError(f"Unknown setting: {key}")
        clean[key] = _validate_value(key, value)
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
                        legacy_preferred = parsed.get("preferred_agent_id")
                        had_specific_agent = (
                            isinstance(legacy_preferred, str)
                            and bool(legacy_preferred.strip())
                        )
                        for key, default in DEFAULT_SETTINGS.items():
                            if key not in parsed:
                                # Files from before lock_random_agent existed
                                # keep a saved target active; otherwise default
                                # to random locking.
                                if (
                                    key == "lock_random_agent"
                                    and had_specific_agent
                                ):
                                    loaded[key] = False
                                else:
                                    loaded[key] = default
                                continue
                            try:
                                loaded[key] = _validate_value(key, parsed[key])
                            except SettingsError:
                                self.load_error = (
                                    f"Ignored invalid value for setting '{key}'."
                                )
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
