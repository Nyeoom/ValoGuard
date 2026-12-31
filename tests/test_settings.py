"""Tests for the persistent settings store."""

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from settings import (  # noqa: E402
    DEFAULT_SETTINGS,
    MOVEMENT_RATE_DEFAULT,
    MOVEMENT_RATE_MAX,
    MOVEMENT_RATE_MIN,
    STOP_AT_RANK_TIER_DEFAULT,
    STOP_AT_RANK_TIER_MAX,
    STOP_AT_RANK_TIER_MIN,
    SettingsError,
    SettingsStore,
    default_settings_path,
    validate_updates,
)


class SettingsValidationTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(
            DEFAULT_SETTINGS,
            {
                "auto_requeue": False,
                "auto_lock_agent": True,
                "lock_random_agent": True,
                "auto_surrender": False,
                "preferred_agent_id": None,
                "movement_rate": 100,
                "stop_at_rank": False,
                "stop_at_rank_tier": 3,
            },
        )

    def test_validate_accepts_known_booleans(self):
        self.assertEqual(
            validate_updates({"auto_requeue": True}), {"auto_requeue": True}
        )
        self.assertEqual(validate_updates({}), {})

    def test_validate_rejects_non_dict(self):
        for bad in (None, [], "auto_requeue", 1, True):
            with self.assertRaises(SettingsError):
                validate_updates(bad)

    def test_validate_rejects_unknown_keys(self):
        with self.assertRaises(SettingsError) as ctx:
            validate_updates({"auto_requeue": True, "nope": False})
        self.assertIn("Unknown setting", str(ctx.exception))
        self.assertIn("nope", str(ctx.exception))

    def test_validate_rejects_non_boolean_values(self):
        for key in (
            "auto_lock_agent",
            "lock_random_agent",
            "auto_requeue",
            "auto_surrender",
            "stop_at_rank",
        ):
            for value in (1, 0, "true", None, [], {}):
                with self.assertRaises(SettingsError):
                    validate_updates({key: value})

    def test_lock_random_agent_default_is_on(self):
        self.assertTrue(DEFAULT_SETTINGS["lock_random_agent"])
        self.assertEqual(
            validate_updates({"lock_random_agent": False}),
            {"lock_random_agent": False},
        )

    def test_auto_surrender_is_opt_in(self):
        self.assertFalse(DEFAULT_SETTINGS["auto_surrender"])
        self.assertEqual(
            validate_updates({"auto_surrender": True}), {"auto_surrender": True}
        )

    def test_movement_rate_defaults_and_bounds(self):
        self.assertEqual(MOVEMENT_RATE_DEFAULT, 100)
        self.assertEqual(DEFAULT_SETTINGS["movement_rate"], 100)
        self.assertEqual((MOVEMENT_RATE_MIN, MOVEMENT_RATE_MAX), (50, 200))
        for value in (50, 100, 125, 175, 200):
            self.assertEqual(
                validate_updates({"movement_rate": value}),
                {"movement_rate": value},
            )

    def test_movement_rate_rejects_invalid_values(self):
        for bad in (0, 49, 201, -100, 100.0, 100.5, "100", None, True, False, [], {}):
            with self.assertRaises(SettingsError):
                validate_updates({"movement_rate": bad})

    def test_stop_at_rank_defaults_and_bounds(self):
        self.assertFalse(DEFAULT_SETTINGS["stop_at_rank"])
        self.assertEqual(STOP_AT_RANK_TIER_DEFAULT, 3)
        self.assertEqual(DEFAULT_SETTINGS["stop_at_rank_tier"], 3)
        self.assertEqual((STOP_AT_RANK_TIER_MIN, STOP_AT_RANK_TIER_MAX), (3, 27))
        self.assertEqual(
            validate_updates({"stop_at_rank": True}), {"stop_at_rank": True}
        )
        for value in (3, 12, 15, 27):
            self.assertEqual(
                validate_updates({"stop_at_rank_tier": value}),
                {"stop_at_rank_tier": value},
            )

    def test_stop_at_rank_rejects_invalid_values(self):
        for bad in (1, 0, 2, 28, 99, -3, 12.0, "12", None, True, False, [], {}):
            with self.assertRaises(SettingsError):
                validate_updates({"stop_at_rank_tier": bad})
        for bad in (1, 0, "true", None, [], {}):
            with self.assertRaises(SettingsError):
                validate_updates({"stop_at_rank": bad})



    def test_validate_preferred_agent_id_accepts_uuid_null_and_empty(self):
        jett = "ADD6443A-41BD-E414-F6AD-E58D267F4E95"
        self.assertEqual(
            validate_updates({"preferred_agent_id": jett}),
            {"preferred_agent_id": jett.lower()},
        )
        self.assertEqual(
            validate_updates({"preferred_agent_id": None}),
            {"preferred_agent_id": None},
        )
        self.assertEqual(
            validate_updates({"preferred_agent_id": "   "}),
            {"preferred_agent_id": None},
        )

    def test_validate_preferred_agent_id_rejects_invalid_values(self):
        for bad in ("jett", "not-a-uuid", 123, True, [], {}):
            with self.assertRaises(SettingsError):
                validate_updates({"preferred_agent_id": bad})


class SettingsStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="valoguard-settings-")
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.path = self.tmp_path / "nested" / "settings.json"

    def test_missing_file_uses_defaults_without_warning(self):
        store = SettingsStore(self.path)
        self.assertEqual(store.snapshot(), DEFAULT_SETTINGS)
        self.assertIsNone(store.load_error)
        self.assertFalse(self.path.exists())

    def test_update_persists_and_reloads(self):
        store = SettingsStore(self.path)
        saved = store.update({"auto_requeue": True})
        self.assertEqual(
            saved,
            {
                "auto_requeue": True,
                "auto_lock_agent": True,
                "lock_random_agent": True,
                "auto_surrender": False,
                "preferred_agent_id": None,
                "movement_rate": 100,
                "stop_at_rank": False,
                "stop_at_rank_tier": 3,
            },
        )
        self.assertEqual(store.snapshot(), saved)

        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(
            raw,
            {
                "auto_requeue": True,
                "auto_lock_agent": True,
                "lock_random_agent": True,
                "auto_surrender": False,
                "preferred_agent_id": None,
                "movement_rate": 100,
                "stop_at_rank": False,
                "stop_at_rank_tier": 3,
            },
        )

        reloaded = SettingsStore(self.path)
        self.assertEqual(reloaded.snapshot(), saved)
        self.assertIsNone(reloaded.load_error)

    def test_partial_update_keeps_other_values(self):
        store = SettingsStore(self.path)
        store.update({"auto_requeue": True})
        store.update({"auto_lock_agent": False})
        self.assertEqual(
            store.snapshot(),
            {
                "auto_requeue": True,
                "auto_lock_agent": False,
                "lock_random_agent": True,
                "auto_surrender": False,
                "preferred_agent_id": None,
                "movement_rate": 100,
                "stop_at_rank": False,
                "stop_at_rank_tier": 3,
            },
        )

    def test_failed_validation_does_not_change_state_or_file(self):
        store = SettingsStore(self.path)
        with self.assertRaises(SettingsError):
            store.update({"auto_requeue": "yes"})
        self.assertEqual(store.snapshot(), DEFAULT_SETTINGS)
        self.assertFalse(self.path.exists())

        store.update({"auto_requeue": True})
        before = self.path.read_text(encoding="utf-8")
        with self.assertRaises(SettingsError):
            store.update({"auto_requeue": False, "unknown": True})
        self.assertEqual(
            store.snapshot(),
            {
                "auto_requeue": True,
                "auto_lock_agent": True,
                "lock_random_agent": True,
                "auto_surrender": False,
                "preferred_agent_id": None,
                "movement_rate": 100,
                "stop_at_rank": False,
                "stop_at_rank_tier": 3,
            },
        )
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_snapshot_is_a_copy(self):
        store = SettingsStore(self.path)
        snapshot = store.snapshot()
        snapshot["auto_requeue"] = True
        self.assertFalse(store.snapshot()["auto_requeue"])

    def test_corrupt_json_falls_back_to_defaults_with_warning(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        store = SettingsStore(self.path)
        self.assertEqual(store.snapshot(), DEFAULT_SETTINGS)
        self.assertIn("not valid JSON", store.load_error)

    def test_non_object_json_falls_back_with_warning(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("[true, false]", encoding="utf-8")
        store = SettingsStore(self.path)
        self.assertEqual(store.snapshot(), DEFAULT_SETTINGS)
        self.assertIn("JSON object", store.load_error)

    def test_invalid_field_type_keeps_valid_other_field(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            json.dumps({"auto_requeue": "yes", "auto_lock_agent": False}),
            encoding="utf-8",
        )
        store = SettingsStore(self.path)
        self.assertEqual(
            store.snapshot(),
            {
                "auto_requeue": False,
                "auto_lock_agent": False,
                "lock_random_agent": True,
                "auto_surrender": False,
                "preferred_agent_id": None,
                "movement_rate": 100,
                "stop_at_rank": False,
                "stop_at_rank_tier": 3,
            },
        )
        self.assertIn("auto_requeue", store.load_error)

    def test_missing_keys_in_file_use_defaults(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"auto_requeue": True}), encoding="utf-8")
        store = SettingsStore(self.path)
        self.assertEqual(
            store.snapshot(),
            {
                "auto_requeue": True,
                "auto_lock_agent": True,
                "lock_random_agent": True,
                "auto_surrender": False,
                "preferred_agent_id": None,
                "movement_rate": 100,
                "stop_at_rank": False,
                "stop_at_rank_tier": 3,
            },
        )
        self.assertIsNone(store.load_error)

    def test_save_after_corrupt_load_rewrites_valid_file(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("garbage", encoding="utf-8")
        store = SettingsStore(self.path)
        store.update({"auto_requeue": True})
        reloaded = SettingsStore(self.path)
        self.assertEqual(
            reloaded.snapshot(),
            {
                "auto_requeue": True,
                "auto_lock_agent": True,
                "lock_random_agent": True,
                "auto_surrender": False,
                "preferred_agent_id": None,
                "movement_rate": 100,
                "stop_at_rank": False,
                "stop_at_rank_tier": 3,
            },
        )
        self.assertIsNone(reloaded.load_error)

    def test_write_failure_raises_settings_error_and_keeps_state(self):
        # A directory at the target path makes os.replace fail.
        self.path.mkdir(parents=True)
        (self.path / "blocker").write_text("x", encoding="utf-8")
        store = SettingsStore(self.path)
        with self.assertRaises(SettingsError) as ctx:
            store.update({"auto_requeue": True})
        self.assertIn("Could not save settings", str(ctx.exception))
        self.assertEqual(store.snapshot(), DEFAULT_SETTINGS)
        leftovers = [p.name for p in self.path.parent.iterdir() if p.name.startswith(".settings-")]
        self.assertEqual(leftovers, [])

    def test_unreadable_path_records_load_warning(self):
        self.path.mkdir(parents=True)
        store = SettingsStore(self.path)
        self.assertEqual(store.snapshot(), DEFAULT_SETTINGS)
        self.assertIsNotNone(store.load_error)
        self.assertIn("Could not read settings file", store.load_error)

    def test_concurrent_updates_are_serialized(self):
        store = SettingsStore(self.path)
        errors = []

        def writer(key, values):
            try:
                for value in values:
                    store.update({key: value})
            except Exception as exc:  # pragma: no cover - only on failure
                errors.append(exc)

        threads = [
            threading.Thread(target=writer, args=("auto_requeue", [True, False] * 20)),
            threading.Thread(target=writer, args=("auto_lock_agent", [False, True] * 20)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        final = SettingsStore(self.path)
        self.assertIsNone(final.load_error)
        self.assertEqual(final.snapshot(), store.snapshot())

    def test_default_path_uses_appdata(self):
        with mock.patch.dict(os.environ, {"APPDATA": str(self.tmp_path)}, clear=False):
            path = default_settings_path()
        self.assertEqual(path, self.tmp_path / "ValoGuard" / "settings.json")

    def test_default_path_falls_back_to_home(self):
        env = dict(os.environ)
        env.pop("APPDATA", None)
        with mock.patch.dict(os.environ, env, clear=True):
            path = default_settings_path()
        self.assertEqual(path.name, "settings.json")
        self.assertEqual(path.parent.name, "valoguard")



    def test_auto_surrender_persists_and_old_files_default_off(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            json.dumps(
                {"auto_requeue": False, "auto_lock_agent": True, "preferred_agent_id": None}
            ),
            encoding="utf-8",
        )
        old_store = SettingsStore(self.path)
        self.assertFalse(old_store.snapshot()["auto_surrender"])
        saved = old_store.update({"auto_surrender": True})
        self.assertTrue(saved["auto_surrender"])
        reloaded = SettingsStore(self.path)
        self.assertTrue(reloaded.snapshot()["auto_surrender"])
        self.assertIsNone(reloaded.load_error)

    def test_movement_rate_persists_and_old_files_default_100(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            json.dumps(
                {
                    "auto_requeue": False,
                    "auto_lock_agent": True,
                    "lock_random_agent": True,
                    "auto_surrender": False,
                    "preferred_agent_id": None,
                }
            ),
            encoding="utf-8",
        )
        old_store = SettingsStore(self.path)
        self.assertEqual(old_store.snapshot()["movement_rate"], 100)
        self.assertIsNone(old_store.load_error)

        saved = old_store.update({"movement_rate": 175})
        self.assertEqual(saved["movement_rate"], 175)
        reloaded = SettingsStore(self.path)
        self.assertEqual(reloaded.snapshot()["movement_rate"], 175)
        self.assertIsNone(reloaded.load_error)

        # Out-of-range values in a hand-edited file fall back to the default.
        self.path.write_text(json.dumps({"movement_rate": 999}), encoding="utf-8")
        fallback = SettingsStore(self.path)
        self.assertEqual(fallback.snapshot()["movement_rate"], 100)
        self.assertIn("movement_rate", fallback.load_error or "")

    def test_stop_at_rank_persists_and_old_files_default_off(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            json.dumps(
                {
                    "auto_requeue": True,
                    "auto_lock_agent": True,
                    "lock_random_agent": True,
                    "auto_surrender": False,
                    "preferred_agent_id": None,
                    "movement_rate": 100,
                }
            ),
            encoding="utf-8",
        )
        old_store = SettingsStore(self.path)
        self.assertFalse(old_store.snapshot()["stop_at_rank"])
        self.assertEqual(old_store.snapshot()["stop_at_rank_tier"], 3)
        self.assertIsNone(old_store.load_error)

        saved = old_store.update(
            {"stop_at_rank": True, "stop_at_rank_tier": 15}
        )
        self.assertTrue(saved["stop_at_rank"])
        self.assertEqual(saved["stop_at_rank_tier"], 15)
        reloaded = SettingsStore(self.path)
        self.assertTrue(reloaded.snapshot()["stop_at_rank"])
        self.assertEqual(reloaded.snapshot()["stop_at_rank_tier"], 15)
        self.assertIsNone(reloaded.load_error)

        # Out-of-range values in a hand-edited file fall back to the default.
        self.path.write_text(
            json.dumps({"stop_at_rank_tier": 99}), encoding="utf-8"
        )
        fallback = SettingsStore(self.path)
        self.assertEqual(fallback.snapshot()["stop_at_rank_tier"], 3)
        self.assertIn("stop_at_rank_tier", fallback.load_error or "")

    def test_lock_random_agent_persists_and_old_files_migrate(self):
        jett = "add6443a-41bd-e414-f6ad-e58d267f4e95"
        self.path.parent.mkdir(parents=True)
        # Older file without lock_random_agent but with a saved target keeps
        # that target active instead of suddenly switching to random.
        self.path.write_text(
            json.dumps(
                {
                    "auto_requeue": False,
                    "auto_lock_agent": True,
                    "auto_surrender": False,
                    "preferred_agent_id": jett,
                    "movement_rate": 100,
                    "stop_at_rank": False,
                    "stop_at_rank_tier": 3,
                }
            ),
            encoding="utf-8",
        )
        old = SettingsStore(self.path)
        self.assertFalse(old.snapshot()["lock_random_agent"])
        self.assertIsNone(old.load_error)

        # Older files that used the default random target stay random.
        self.path.write_text(
            json.dumps(
                {
                    "auto_requeue": False,
                    "auto_lock_agent": True,
                    "auto_surrender": False,
                    "preferred_agent_id": None,
                }
            ),
            encoding="utf-8",
        )
        random_old = SettingsStore(self.path)
        self.assertTrue(random_old.snapshot()["lock_random_agent"])

        saved = random_old.update({"lock_random_agent": False})
        self.assertFalse(saved["lock_random_agent"])
        reloaded = SettingsStore(self.path)
        self.assertFalse(reloaded.snapshot()["lock_random_agent"])
        self.assertIsNone(reloaded.load_error)

    def test_preferred_agent_id_persists_and_clears(self):
        jett = "add6443a-41bd-e414-f6ad-e58d267f4e95"
        store = SettingsStore(self.path)
        saved = store.update({"preferred_agent_id": jett.upper()})
        self.assertEqual(saved["preferred_agent_id"], jett)
        reloaded = SettingsStore(self.path)
        self.assertEqual(reloaded.snapshot()["preferred_agent_id"], jett)
        self.assertIsNone(reloaded.load_error)

        cleared = reloaded.update({"preferred_agent_id": None})
        self.assertIsNone(cleared["preferred_agent_id"])
        self.assertIsNone(SettingsStore(self.path).snapshot()["preferred_agent_id"])


if __name__ == "__main__":
    unittest.main()
