"""Tests for the ValoGuard API bridge (src/main.py)."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from settings import DEFAULT_SETTINGS, SettingsError, SettingsStore  # noqa: E402
from valoguard import ValoGuardBot  # noqa: E402

import main  # noqa: E402


class FakeWindow:
    def __init__(self):
        self.destroyed = False
        self.minimized = False

    def destroy(self):
        self.destroyed = True

    def minimize(self):
        self.minimized = True


class FakeBot:
    """Scriptable bot double that never spawns threads or touches the network."""

    def __init__(self, start_result=True, start_error=None):
        self.start_result = start_result
        self.start_error = start_error
        self.start_calls = 0
        self.stop_calls = []
        self.statuses = []

    def start_async(self):
        self.start_calls += 1
        if self.start_error is not None:
            raise self.start_error
        return self.start_result

    def stop(self, wait=False, timeout=None):
        self.stop_calls.append((wait, timeout))

    def _safe_status(self, message):
        self.statuses.append(message)


class MainApiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="valoguard-main-")
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)

        self.original_win = main.win
        self.addCleanup(setattr, main, "win", self.original_win)
        main.win = None

    def make_store(self, name="settings.json"):
        return SettingsStore(self.tmp_path / name)

    def make_bot(self, **kwargs):
        return FakeBot(**kwargs)

    # ── get_settings ────────────────────────────────────────────────────────
    def test_get_settings_defaults(self):
        api = main.Api(store=self.make_store())
        result = api.get_settings()
        self.assertTrue(result["ok"])
        self.assertEqual(result["settings"], dict(DEFAULT_SETTINGS))
        self.assertNotIn("warning", result)

    def test_get_settings_with_warning(self):
        store = self.make_store()
        store.load_error = "Could not read settings file: boom"
        api = main.Api(store=store)
        result = api.get_settings()
        self.assertTrue(result["ok"])
        self.assertEqual(result["warning"], "Could not read settings file: boom")
        self.assertEqual(result["settings"], dict(DEFAULT_SETTINGS))

    def test_get_settings_snapshot_exception_returns_error(self):
        class BrokenStore:
            def __init__(self):
                self.load_error = None

            def snapshot(self):
                raise RuntimeError("boom")

        api = main.Api(store=BrokenStore())
        result = api.get_settings()
        self.assertFalse(result["ok"])
        self.assertEqual(result["settings"], dict(DEFAULT_SETTINGS))
        self.assertIn("Could not load settings: boom", result["error"])

    # ── save_settings ───────────────────────────────────────────────────────
    def test_save_settings_success_persists(self):
        path = self.tmp_path / "persisted.json"
        store = SettingsStore(path)
        api = main.Api(store=store)
        result = api.save_settings({"auto_requeue": True, "auto_lock_agent": False})
        self.assertTrue(result["ok"])
        self.assertEqual(
            result["settings"],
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
        # A fresh store over the same file sees the persisted values.
        self.assertEqual(
            SettingsStore(path).snapshot(),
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

    def test_save_settings_movement_rate(self):
        path = self.tmp_path / "rate.json"
        api = main.Api(store=SettingsStore(path))
        result = api.save_settings({"movement_rate": 175})
        self.assertTrue(result["ok"])
        self.assertEqual(result["settings"]["movement_rate"], 175)
        self.assertEqual(SettingsStore(path).snapshot()["movement_rate"], 175)
        bad = api.save_settings({"movement_rate": 500})
        self.assertFalse(bad["ok"])
        self.assertIn("movement_rate", bad["error"])
        self.assertEqual(bad["settings"]["movement_rate"], 175)

    def test_save_settings_stop_at_rank(self):
        path = self.tmp_path / "rank.json"
        api = main.Api(store=SettingsStore(path))
        result = api.save_settings(
            {"stop_at_rank": True, "stop_at_rank_tier": 12}
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["settings"]["stop_at_rank"])
        self.assertEqual(result["settings"]["stop_at_rank_tier"], 12)
        self.assertEqual(SettingsStore(path).snapshot()["stop_at_rank_tier"], 12)
        bad = api.save_settings({"stop_at_rank_tier": 1})
        self.assertFalse(bad["ok"])
        self.assertIn("stop_at_rank_tier", bad["error"])
        self.assertEqual(bad["settings"]["stop_at_rank_tier"], 12)
        bad_toggle = api.save_settings({"stop_at_rank": "yes"})
        self.assertFalse(bad_toggle["ok"])
        self.assertIn("stop_at_rank", bad_toggle["error"])

    def test_save_settings_auto_surrender(self):
        api = main.Api(store=self.make_store())
        result = api.save_settings({"auto_surrender": True})
        self.assertTrue(result["ok"])
        self.assertTrue(result["settings"]["auto_surrender"])
        bad = api.save_settings({"auto_surrender": "yes"})
        self.assertFalse(bad["ok"])
        self.assertIn("auto_surrender", bad["error"])

    def test_save_settings_validation_error_returns_message(self):
        api = main.Api(store=self.make_store())
        result = api.save_settings({"auto_requeue": "yes"})
        self.assertFalse(result["ok"])
        self.assertIn("Setting 'auto_requeue' must be true or false.", result["error"])
        self.assertEqual(result["settings"], dict(DEFAULT_SETTINGS))

        result = api.save_settings({"unknown_key": True})
        self.assertFalse(result["ok"])
        self.assertIn("Unknown setting: unknown_key", result["error"])

    def test_save_settings_write_failure_returns_message(self):
        store = self.make_store(name="blocked.json")
        (self.tmp_path / "blocked.json").write_text("x", encoding="utf-8")
        store.path = self.tmp_path  # a directory -> write fails
        api = main.Api(store=store)
        result = api.save_settings({"auto_requeue": True})
        self.assertFalse(result["ok"])
        self.assertIn("Could not save settings", result["error"])

    def test_save_settings_unexpected_exception_returns_message(self):
        class ExplodingStore:
            def update(self, updates):
                raise RuntimeError("kaboom")

            def snapshot(self):
                return dict(DEFAULT_SETTINGS)

        api = main.Api(store=ExplodingStore())
        result = api.save_settings({"auto_requeue": True})
        self.assertFalse(result["ok"])
        self.assertIn("Could not save settings: kaboom", result["error"])


    def test_get_agents_returns_sorted_agent_catalog(self):
        api = main.Api(store=self.make_store())
        result = api.get_agents()
        self.assertTrue(result["ok"])
        agents = result["agents"]
        self.assertGreaterEqual(len(agents), 20)
        names = [a["name"] for a in agents]
        self.assertEqual(names, sorted(names, key=str.lower))
        self.assertIn("Jett", names)
        self.assertTrue(all("id" in a and "name" in a for a in agents))

    def test_save_settings_preferred_agent_id(self):
        jett = "add6443a-41bd-e414-f6ad-e58d267f4e95"
        api = main.Api(store=self.make_store())
        res = api.save_settings({"preferred_agent_id": jett})
        self.assertTrue(res["ok"])
        self.assertEqual(res["settings"]["preferred_agent_id"], jett)

        bad = api.save_settings({"preferred_agent_id": "invalid"})
        self.assertFalse(bad["ok"])
        self.assertIn("preferred_agent_id", bad["error"])

    def test_save_settings_lock_random_agent(self):
        path = self.tmp_path / "random.json"
        api = main.Api(store=SettingsStore(path))
        res = api.save_settings(
            {
                "preferred_agent_id": "add6443a-41bd-e414-f6ad-e58d267f4e95",
                "lock_random_agent": True,
            }
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["settings"]["lock_random_agent"])
        self.assertTrue(SettingsStore(path).snapshot()["lock_random_agent"])
        bad = api.save_settings({"lock_random_agent": "yes"})
        self.assertFalse(bad["ok"])
        self.assertIn("lock_random_agent", bad["error"])

    # ── start_bot / stop_bot ────────────────────────────────────────────────
    def test_start_bot_returns_true_and_forwards(self):
        bot = self.make_bot(start_result=True)
        api = main.Api(bot_instance=bot)
        self.assertTrue(api.start_bot())
        self.assertEqual(bot.start_calls, 1)

    def test_start_bot_returns_false_when_rejected(self):
        bot = self.make_bot(start_result=False)
        api = main.Api(bot_instance=bot)
        self.assertFalse(api.start_bot())
        self.assertEqual(bot.start_calls, 1)

    def test_start_bot_exception_logs_status_and_returns_false(self):
        bot = self.make_bot(start_error=RuntimeError("lockfile busy"))
        api = main.Api(bot_instance=bot)
        self.assertFalse(api.start_bot())
        self.assertEqual(len(bot.statuses), 1)
        self.assertIn("Could not start ValoGuard", bot.statuses[0])
        self.assertIn("lockfile busy", bot.statuses[0])

    def test_stop_bot_calls_bot_stop(self):
        bot = self.make_bot()
        api = main.Api(bot_instance=bot)
        self.assertTrue(api.stop_bot())
        self.assertEqual(bot.stop_calls, [(False, None)])

    # ── window helpers ──────────────────────────────────────────────────────
    def test_minimize_window_with_window(self):
        window = FakeWindow()
        main.win = window
        api = main.Api(bot_instance=self.make_bot())
        self.assertTrue(api.minimize_window())
        self.assertTrue(window.minimized)
        self.assertFalse(window.destroyed)

    def test_minimize_window_without_window(self):
        main.win = None
        api = main.Api(bot_instance=self.make_bot())
        self.assertTrue(api.minimize_window())

    def test_close_window_stops_bot_then_destroys_window(self):
        bot = self.make_bot()
        window = FakeWindow()
        main.win = window
        api = main.Api(bot_instance=bot)

        order = []
        real_stop = bot.stop

        def recording_stop(wait=False, timeout=None):
            order.append("stop")
            real_stop(wait, timeout)

        bot.stop = recording_stop
        real_destroy = window.destroy

        def recording_destroy():
            order.append("destroy")
            real_destroy()

        window.destroy = recording_destroy

        self.assertTrue(api.close_window())
        self.assertEqual(order, ["stop", "destroy"])
        self.assertEqual(bot.stop_calls, [(True, 2.0)])
        self.assertTrue(window.destroyed)

    def test_close_window_without_window_still_stops_bot(self):
        bot = self.make_bot()
        main.win = None
        api = main.Api(bot_instance=bot)
        self.assertTrue(api.close_window())
        self.assertEqual(bot.stop_calls, [(True, 2.0)])

    def test_close_window_uses_default_singleton_bot(self):
        # Api() with no bot uses the module-level bot; close_window still stops.
        api = main.Api(store=self.make_store())
        with mock.patch.object(main.bot, "stop") as stop_mock:
            self.assertTrue(api.close_window())
        stop_mock.assert_called_once_with(wait=True, timeout=2.0)

    # ── module wiring ───────────────────────────────────────────────────────
    def test_module_level_objects(self):
        self.assertIsInstance(main.bot, ValoGuardBot)
        self.assertIsInstance(main.settings_store, SettingsStore)
        self.assertEqual(main.WINDOW_WIDTH, 450)
        self.assertGreaterEqual(main.WINDOW_HEIGHT, 400)
        self.assertIn("icon.ico", main._icon)
        # Module bot uses the module store.
        self.assertIs(main.bot.settings, main.settings_store)

    def test_api_defaults_use_module_singletons(self):
        api = main.Api()
        self.assertIs(api._bot, main.bot)
        self.assertIs(api._store, main.settings_store)

    def test_on_closed_stops_module_bot(self):
        with mock.patch.object(main.bot, "stop") as stop_mock:
            main._on_closed()
        stop_mock.assert_called_once_with(wait=True, timeout=2.0)

    def test_api_initial_state(self):
        api = main.Api(store=self.make_store())
        res = api.get_settings()
        self.assertTrue(res["ok"])
        self.assertEqual(res["settings"], dict(DEFAULT_SETTINGS))
        res = api.save_settings({"auto_requeue": True})
        self.assertTrue(res["ok"])
        self.assertTrue(res["settings"]["auto_requeue"])

    def test_on_closed_uses_default_singleton_bot(self):
        # Same as test_on_closed_stops_module_bot but without explicit mock
        with mock.patch.object(main.bot, "stop") as stop_mock:
            main._on_closed()
        stop_mock.assert_called_once_with(wait=True, timeout=2.0)

    # ── single instance guard ───────────────────────────────────────────────
    @unittest.skipUnless(os.name == "nt", "Windows named mutex")
    def test_acquire_single_instance_blocks_second_owner(self):
        name = f"Local\\ValoGuardTest-{id(self)}"
        first = main.acquire_single_instance(name)
        self.assertTrue(first)
        try:
            second = main.acquire_single_instance(name)
            self.assertIsNone(second)
        finally:
            main.release_single_instance(first)
        # After release a new instance can start.
        third = main.acquire_single_instance(name)
        self.assertTrue(third)
        main.release_single_instance(third)

    def test_release_single_instance_ignores_plain_sentinels(self):
        main.release_single_instance(None)
        main.release_single_instance(True)


if __name__ == "__main__":
    unittest.main()