"""Tests for the ValoGuard bot state machine, auto-requeue and agent locking."""

import random
import re
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from riot import RiotRequestError, RiotUnavailable  # noqa: E402
from settings import SettingsStore  # noqa: E402
from vg_helpers import (  # noqa: E402
    AGENT_CHAMBER,
    AGENT_HUSH,
    AGENT_JETT,
    AGENT_RAZE,
    CHAMBER,
    HUSH,
    JETT,
    MATCH_ID,
    PARTY_ID,
    RAZE,
    BotHarness,
    Clock,
    FakeClient,
    FakeKeyboard,
    FakeWindow,
    FixedRng,
    ingame_presence,
    make_party,
    menus_presence,
    pregame_info,
    pregame_presence,
    presence,
)

import valoguard  # noqa: E402
from valoguard import ValoGuardBot  # noqa: E402


def wait_until(predicate, timeout=3.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class LifecycleTests(BotHarness):
    def test_start_async_runs_and_stops_cleanly(self):
        self.client.presence_error = RiotUnavailable("Riot Client not running")
        bot = self.make_bot(clock=time.monotonic, sleeper=time.sleep)

        self.assertTrue(bot.start_async())
        thread = bot._thread
        self.assertTrue(wait_until(lambda: "ValoGuard started" in self.log_text()))
        self.assertTrue(thread.is_alive())
        self.assertTrue(bot.running)
        # A second start while active is rejected.
        self.assertFalse(bot.start_async())

        bot.stop(wait=True, timeout=2.0)
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertFalse(bot.running)
        self.assertIsNone(bot._thread)
        log = self.log_text()
        self.assertIn("ValoGuard stopped", log)
        self.assertNotIn("auto-stopped", log)
        # A user-requested stop must not send the worker into stopBot().
        self.assertNotIn("stopBot()", self.window.scripts)

        # The bot can be started again after stopping.
        self.assertTrue(bot.start_async())
        second = bot._thread
        self.assertTrue(
            wait_until(
                lambda: self.log_text().count("ValoGuard started") >= 2
            )
        )
        self.assertTrue(second.is_alive())
        bot.stop(wait=True, timeout=2.0)
        second.join(2.0)
        self.assertFalse(second.is_alive())
        self.assertIsNone(bot._thread)
        self.assertTrue(self.log_text().count("ValoGuard stopped") >= 2)

    def test_stop_before_start_does_not_block_next_start(self):
        # Fixed race: a stop() issued while idle must not make the next
        # start_async() exit immediately.
        bot = self.make_bot(clock=time.monotonic, sleeper=time.sleep)
        bot.stop()
        self.assertTrue(bot._stop_requested)
        self.assertTrue(bot.start_async())
        thread = bot._thread
        self.assertTrue(wait_until(lambda: "ValoGuard started" in self.log_text()))
        self.assertTrue(thread.is_alive())
        bot.stop(wait=True, timeout=2.0)
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertIn("ValoGuard stopped", self.log_text())

    def test_auto_stop_after_run_seconds_emits_stopbot(self):
        def sleeper(seconds):
            self.clock.advance(valoguard.RUN_SECONDS + 500)

        bot = self.make_bot(sleeper=sleeper)
        bot.run()

        self.assertFalse(bot.running)
        log = self.log_text()
        self.assertIn("ValoGuard auto-stopped after 80 minutes", log)
        self.assertIn("ValoGuard stopped", log)
        self.assertEqual(self.window.scripts[-1], "stopBot()")
        self.assertNotIn(
            "ValoGuard stopped unexpectedly", log
        )

    def test_client_factory_failure_emits_stopbot_and_logs(self):
        def broken_factory():
            raise RuntimeError("boom")

        bot = self.make_bot(client_factory=broken_factory)
        bot.run()

        self.assertFalse(bot.running)
        self.assertIsNone(bot._thread)
        self.assertIn(
            "ValoGuard stopped unexpectedly: RuntimeError('boom')", self.log_text()
        )
        self.assertEqual(self.window.scripts, ["stopBot()"])

    def test_unexpected_tick_error_is_logged_once_and_loop_continues(self):
        bot = self.make_bot()
        calls = {"n": 0}

        def boom(now):
            calls["n"] += 1
            raise ValueError("boom")

        def sleeper(seconds):
            if calls["n"] >= 3:
                bot._stop_requested = True

        bot._tick = boom
        bot._sleeper = sleeper
        bot.run()

        self.assertEqual(calls["n"], 3)
        lines = self.log_lines_matching("Unexpected error while running: ValueError: boom")
        self.assertEqual(len(lines), 1)
        self.assertIn("ValoGuard stopped", self.log_text())
        self.assertNotIn("stopBot()", self.window.scripts)

    def test_tick_respects_poll_interval_and_offline_retry(self):
        bot = self.prepare()
        self.client.presence = presence("OFFLINE")

        bot._tick(1000.0)
        self.assertEqual(len(self.client.calls_named("get_presence")), 1)
        self.assertEqual(bot._effective_state, "OFFLINE")

        bot._tick(1000.5)
        bot._tick(1002.9)
        self.assertEqual(len(self.client.calls_named("get_presence")), 1)

        bot._tick(1003.0)  # OFFLINE_RETRY_SECONDS (3.0) elapsed
        self.assertEqual(len(self.client.calls_named("get_presence")), 2)

        self.client.presence = menus_presence()
        bot._tick(1005.9)
        self.assertEqual(len(self.client.calls_named("get_presence")), 2)

        bot._tick(1006.0)  # next offline slot
        self.assertEqual(len(self.client.calls_named("get_presence")), 3)
        self.assertEqual(bot._effective_state, "MENUS")

        bot._tick(1006.9)
        self.assertEqual(len(self.client.calls_named("get_presence")), 3)
        bot._tick(1007.0)  # online interval is STATE_POLL_INTERVAL (1.0)
        self.assertEqual(len(self.client.calls_named("get_presence")), 4)

    def test_prepare_run_resets_state_between_runs(self):
        bot = self.prepare()
        bot._effective_state = "INGAME"
        bot._pending_requeue = True
        bot._held_key = "w"
        bot._had_match = True

        bot._prepare_run()
        self.assertEqual(bot._effective_state, "STARTING")
        self.assertFalse(bot._pending_requeue)
        self.assertIsNone(bot._held_key)
        self.assertFalse(bot._had_match)
        self.assertEqual(bot._action_count, 0)


class LoggingAndEmissionTests(BotHarness):
    def test_log_helpers_create_file_and_format(self):
        self.bot._log_status("hello world")
        self.bot._action_log("LOCK AGENT", "Raze")

        lines = self.log_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertRegex(
            lines[0], r"^\[\d{2}:\d{2}:\d{2}(AM|PM)\] hello world$"
        )
        self.assertRegex(
            lines[1],
            r"^\[\d{2}:\d{2}:\d{2}(AM|PM)\] action: LOCK AGENT -> Raze$",
        )

    def test_module_log_helpers(self):
        log_dir = str(self.log_dir)
        valoguard.check_files(log_dir)
        valoguard.status_logger("status line", log_dir)
        valoguard.logger("12:00:00PM", "FORWARD", "0", log_dir)
        text = self.log_text()
        self.assertIn("status line", text)
        self.assertIn("[12:00:00PM] action: FORWARD -> 0", text)
        self.assertRegex(valoguard.current_time_str(), r"^\d{2}:\d{2}:\d{2}(AM|PM)$")

    def test_log_write_failure_prints_to_stderr_instead_of_raising(self):
        blocker = self.tmp_path / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        bot = self.make_bot(log_dir=str(blocker))

        from contextlib import redirect_stderr
        from io import StringIO

        captured = StringIO()
        with redirect_stderr(captured):
            bot._log_status("hello")
        self.assertIn("ValoGuard log write failed", captured.getvalue())

    def test_emit_activity_dedupes_and_escapes(self):
        self.bot._emit_activity("in-game", 'say "hi"')
        self.assertEqual(
            self.window.scripts, ['on_bot_activity("IN-GAME", "SAY \\"HI\\"")']
        )

        self.bot._emit_activity("IN-GAME", 'say "hi"')
        self.assertEqual(len(self.window.scripts), 1)

        self.bot._emit_activity("LOBBY", "WAITING FOR MATCH")
        self.assertEqual(len(self.window.scripts), 2)
        self.assertEqual(self.bot._last_activity, ("LOBBY", "WAITING FOR MATCH"))

    def test_emit_js_swallows_window_errors_and_missing_window(self):
        self.window.error = RuntimeError("window destroyed")
        self.bot._emit_activity("LOBBY", "WAITING FOR MATCH")
        self.assertEqual(self.bot._last_activity, ("LOBBY", "WAITING FOR MATCH"))
        self.bot._emit_js("on_action()")

        bot = self.make_bot(window=None)
        bot._emit_activity("LOBBY", "WAITING FOR MATCH")
        bot._emit_js("on_action()")
        self.assertEqual(bot._last_activity, ("LOBBY", "WAITING FOR MATCH"))

    def test_legacy_helpers(self):
        self.assertEqual(
            [key for _, key in valoguard.MOVE_ACTIONS],
            ["w", "s", "a", "d", "space"],
        )
        self.assertEqual(valoguard.move(99), "ERROR: Index out of range")

    def test_module_wrappers_use_default_bot(self):
        original = valoguard._default_bot
        self.addCleanup(setattr, valoguard, "_default_bot", original)
        valoguard._default_bot = None
        fake_window = FakeWindow()
        valoguard.set_window(fake_window)
        bot = valoguard._default_bot
        self.assertIsInstance(bot, ValoGuardBot)
        self.assertIs(bot._window, fake_window)
        # Stopping an idle default bot is a no-op, not an error.
        valoguard.stop()
        self.assertFalse(bot.running)


class OfflineTests(BotHarness):
    def test_riot_client_unavailable_logs_once_and_recovers(self):
        self.prepare()
        self.client.presence_error = RiotUnavailable(
            "Riot Client lockfile not found. Start Riot Client and try again."
        )
        self.poll()

        self.assertEqual(self.bot._effective_state, "OFFLINE")
        self.assertEqual(
            self.window.last_activity(), ("WAITING FOR RIOT CLIENT", "OPEN RIOT CLIENT")
        )
        needle = "Riot Client unavailable: Riot Client lockfile not found."
        self.assertEqual(len(self.log_lines_matching(needle)), 1)

        self.poll()
        self.assertEqual(self.bot._effective_state, "OFFLINE")
        self.assertEqual(len(self.log_lines_matching(needle)), 1)
        self.assertEqual(
            self.activity_count(
                self.window, ("WAITING FOR RIOT CLIENT", "OPEN RIOT CLIENT")
            ),
            1,
        )

        self.client.presence_error = None
        self.client.presence = menus_presence()
        self.poll()
        self.assertEqual(self.bot._effective_state, "MENUS")
        self.assertEqual(
            self.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )

        # After a successful poll the offline message is logged again.
        self.client.presence_error = RiotUnavailable(
            "Riot Client lockfile not found. Start Riot Client and try again."
        )
        self.poll()
        self.assertEqual(self.bot._effective_state, "OFFLINE")
        self.assertEqual(len(self.log_lines_matching(needle)), 2)

    def test_unexpected_presence_exception_enters_offline(self):
        self.prepare()
        self.client.presence_error = RuntimeError("weird failure")
        self.poll()
        self.assertEqual(self.bot._effective_state, "OFFLINE")
        self.assertEqual(
            self.window.last_activity(), ("WAITING FOR RIOT CLIENT", "OPEN RIOT CLIENT")
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Riot Client unavailable: Unexpected error: RuntimeError('weird failure')"
                )
            ),
            1,
        )

    def test_valorant_offline_never_requeues(self):
        res = self.spawn(auto_requeue=True)
        res.client.presence = presence("OFFLINE")
        res.bot._poll_state(self.clock.now)

        self.assertEqual(res.bot._effective_state, "OFFLINE")
        self.assertEqual(
            res.window.last_activity(), ("WAITING FOR VALORANT", "LAUNCH THE GAME")
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "VALORANT not running - waiting for game", res.log_dir
                )
            ),
            1,
        )

        res.bot._poll_state(self.clock.now)
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "VALORANT not running - waiting for game", res.log_dir
                )
            ),
            1,
        )

        res.client.presence = menus_presence()
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "MENUS")
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )
        self.assertFalse(res.bot._pending_requeue)
        self.assertFalse(res.bot._match_end_processed)
        self.assertEqual(res.client.calls_named("get_party"), [])
        self.assertEqual(res.client.calls_named("join_queue"), [])
        self.assertEqual(
            self.log_lines_matching("Match ended", res.log_dir), []
        )

    def test_disconnect_cancels_pending_requeue(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "INGAME")

        client.core_match_id = None
        client.join_error = RiotRequestError(
            "lobby busy", status=400, code="BAD_REQUEST", transient=False
        )
        bot._poll_state(self.clock.now)  # 404 #1 -> CHECKING
        bot._poll_state(self.clock.now)  # 404 #2 -> POSTGAME, requeue fails once
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(len(client.calls_named("join_queue")), 1)

        client.presence_error = RiotUnavailable("Riot Client closed")
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "OFFLINE")
        self.assertFalse(bot._pending_requeue)
        self.assertFalse(bot._had_match)
        self.assertFalse(bot._match_end_processed)
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Connection lost - auto-requeue canceled", res.log_dir
                )
            ),
            1,
        )
        self.assertEqual(
            res.window.last_activity(), ("WAITING FOR RIOT CLIENT", "OPEN RIOT CLIENT")
        )

        client.presence_error = None
        client.join_error = None
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        self.assertFalse(bot._pending_requeue)


class AutoRequeueTests(BotHarness):
    def enter_ingame(self, queue_id="swiftplay", match_id=MATCH_ID):
        self.client.presence = ingame_presence(queue_id=queue_id)
        self.client.core_match_id = match_id
        self.poll()
        self.assertEqual(self.bot._effective_state, "INGAME")

    def test_idle_lobby_never_requeues(self):
        res = self.spawn(auto_requeue=True)
        for _ in range(5):
            self.clock.advance(1.0)
            res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "MENUS")
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )
        self.assertFalse(res.bot._pending_requeue)
        self.assertEqual(res.client.calls_named("get_party"), [])
        self.assertEqual(res.client.calls_named("join_queue"), [])
        self.assertEqual(res.client.calls_named("set_party_queue"), [])
        self.assertEqual(self.log_lines_matching("Match ended", res.log_dir), [])

    def test_match_end_coregame_404_arms_requeue_and_joins(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "INGAME")
        self.assertTrue(bot._had_match)
        self.assertEqual(
            res.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )

        # First 404 is not enough to declare the match over.
        client.core_match_id = None
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "INGAME")
        self.assertFalse(bot._pending_requeue)
        self.assertFalse(bot._core_live_ok)
        self.assertEqual(
            res.window.last_activity(), ("IN-GAME", "CHECKING MATCH STATE")
        )
        self.assertEqual(client.calls_named("get_party"), [])

        # Second 404 confirms the match ended and queues are joined.
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertTrue(bot._match_end_processed)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(client.calls_named("get_party"), [("get_party",)])
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(client.calls_named("set_party_queue"), [])
        self.assertEqual(len(client.calls_named("get_coregame_match_id")), 3)
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

        log = self.log_text(res.log_dir)
        self.assertIn("Match started - anti-AFK active", log)
        self.assertIn("Match ended - auto-requeue enabled (swiftplay)", log)
        self.assertRegex(log, r"action: AUTO-REQUEUE -> swiftplay")

    def test_match_end_disabled_stays_in_lobby(self):
        self.prepare()
        self.enter_ingame()
        self.client.core_match_id = None
        self.poll()
        self.assertEqual(self.bot._effective_state, "INGAME")
        self.poll()
        self.assertEqual(self.bot._effective_state, "POSTGAME")
        self.assertFalse(self.bot._pending_requeue)
        self.assertTrue(self.bot._match_end_processed)
        self.assertEqual(
            self.window.last_activity(), ("POST-GAME", "AUTO-REQUEUE OFF")
        )
        self.assertEqual(self.client.calls_named("get_party"), [])
        self.assertEqual(self.client.calls_named("join_queue"), [])
        self.assertIn(
            "Match ended - auto-requeue disabled; staying in lobby",
            self.log_text(),
        )

        self.client.presence = menus_presence()
        self.poll()
        self.assertEqual(self.bot._effective_state, "MENUS")
        self.assertEqual(
            self.window.last_activity(), ("LOBBY", "AUTO-REQUEUE OFF")
        )
        self.assertEqual(self.client.calls_named("join_queue"), [])

    def test_presence_leaving_ingame_also_triggers_requeue(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "INGAME")

        # Presence flips straight to MENUS; core-game is not polled again.
        client.presence = menus_presence(queue_id="swiftplay", party_state="DEFAULT")
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_coregame_match_id")), 1)
        self.assertTrue(bot._match_end_processed)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )
        self.assertIn(
            "Match ended - auto-requeue enabled (swiftplay)",
            self.log_text(res.log_dir),
        )

    def test_presence_leaving_ingame_with_requeue_off_does_not_join(self):
        self.prepare()
        self.enter_ingame()
        self.client.presence = menus_presence()
        self.poll()
        self.assertEqual(self.bot._effective_state, "MENUS")
        self.assertTrue(self.bot._match_end_processed)
        self.assertFalse(self.bot._pending_requeue)
        self.assertEqual(self.client.calls_named("join_queue"), [])
        self.assertEqual(
            self.window.last_activity(), ("LOBBY", "AUTO-REQUEUE OFF")
        )

    def test_agent_select_dodge_never_requeues(self):
        res = self.spawn(auto_requeue=True, auto_lock_agent=False)
        client, bot = res.client, res.bot
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")

        client.presence = pregame_presence(queue_id="swiftplay")
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "PREGAME")
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "AUTO-LOCK OFF")
        )

        # Dodge / agent select ends without a match starting.
        client.presence = menus_presence(queue_id="swiftplay")
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertFalse(bot._pending_requeue)
        self.assertFalse(bot._had_match)
        self.assertFalse(bot._match_end_processed)
        self.assertEqual(client.calls_named("get_party"), [])
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertIn(
            "Agent select ended before the match started - not requeueing",
            self.log_text(res.log_dir),
        )
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )

        bot._poll_state(self.clock.now)
        self.assertEqual(client.calls_named("join_queue"), [])

    def test_enabling_auto_requeue_mid_postgame_does_not_arm(self):
        self.prepare()
        self.enter_ingame()
        self.client.core_match_id = None
        self.poll()  # 404 #1
        self.poll()  # 404 #2 -> POSTGAME, disabled
        self.assertEqual(self.bot._effective_state, "POSTGAME")
        self.assertFalse(self.bot._pending_requeue)
        self.assertEqual(self.client.calls_named("get_party"), [])

        self.store.update({"auto_requeue": True})
        self.poll()  # still postgame (presence INGAME, core 404)
        self.assertEqual(self.bot._effective_state, "POSTGAME")
        self.assertFalse(self.bot._pending_requeue)
        self.assertTrue(self.bot._match_end_processed)
        self.assertEqual(self.client.calls_named("get_party"), [])
        self.assertEqual(
            self.window.last_activity(), ("POST-GAME", "WAITING FOR MATCH")
        )

        self.client.presence = menus_presence()
        self.poll()
        self.assertEqual(self.bot._effective_state, "MENUS")
        self.assertFalse(self.bot._pending_requeue)
        self.assertEqual(self.client.calls_named("join_queue"), [])
        self.assertEqual(
            self.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )

        # A new match end does arm the requeue.
        self.client.presence = ingame_presence()
        self.client.core_match_id = MATCH_ID
        self.poll()
        self.assertEqual(self.bot._effective_state, "INGAME")
        self.client.core_match_id = None
        self.poll()  # 404 #1
        self.poll()  # 404 #2 -> POSTGAME, enabled
        self.assertEqual(
            self.client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(
            len(self.log_lines_matching("Match ended - auto-requeue disabled")), 1
        )
        self.assertEqual(
            len(self.log_lines_matching("Match ended - auto-requeue enabled")), 1
        )

    def test_disabling_auto_requeue_mid_postgame_cancels_pending(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        self.clock.advance(1.0)
        client.core_match_id = None
        client.join_error = RiotRequestError(
            "lobby busy", status=400, code="BAD_REQUEST", transient=False
        )
        bot._poll_state(self.clock.now)  # 404 #1
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)  # 404 #2 -> POSTGAME + failed attempt

        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 1)
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "RETRYING REQUEUE")
        )

        res.store.update({"auto_requeue": False})
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 0)
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-requeue disabled - staying in lobby", res.log_dir
                )
            ),
            1,
        )
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "AUTO-REQUEUE OFF")
        )

        self.clock.advance(10.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        client.presence = menus_presence()
        client.join_error = None
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "AUTO-REQUEUE OFF")
        )

    def test_disabling_auto_requeue_before_match_end_prevents_requeue(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        res.store.update({"auto_requeue": False})
        client.core_match_id = None
        bot._poll_state(self.clock.now)
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertIn(
            "Match ended - auto-requeue disabled; staying in lobby",
            self.log_text(res.log_dir),
        )

    def test_requeue_sets_queue_when_party_queue_differs(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.party = make_party(queue_id="unrated")
        client.presence = menus_presence(queue_id="swiftplay")
        bot._poll_state(self.clock.now)
        self.assertEqual(
            [c for c in client.calls if c[0] in ("set_party_queue", "join_queue")],
            [
                ("set_party_queue", PARTY_ID, "swiftplay"),
                ("join_queue", PARTY_ID),
            ],
        )
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

    def test_requeue_uses_queue_from_party_when_presence_has_none(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id=None)
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(queue_id="swiftplay")
        client.presence = menus_presence(queue_id=None)
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(client.calls_named("set_party_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

    def test_requeue_not_eligible(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(eligible=("unrated",))
        client.presence = menus_presence(queue_id="swiftplay")
        bot._poll_state(self.clock.now)

        self.assertEqual(bot._effective_state, "MENUS")
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "QUEUE NOT AVAILABLE")
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(client.calls_named("set_party_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "QUEUE NOT AVAILABLE")
        )
        self.assertIn(
            "Auto-requeue skipped/failed: Queue 'swiftplay' is not available "
            "for this party (eligible: unrated).",
            self.log_text(res.log_dir),
        )

    def test_requeue_not_party_leader_skipped(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(is_owner=False)
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "SKIPPED - NOT PARTY LEADER")
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "SKIPPED - NOT PARTY LEADER")
        )
        self.assertIn(
            "Auto-requeue skipped/failed: Only the party leader can requeue. "
            "Queue manually or become party leader.",
            self.log_text(res.log_dir),
        )

    def test_requeue_party_not_ready_skipped(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(member_count=2, ready=False)
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "SKIPPED - PARTY NOT READY")
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "SKIPPED - PARTY NOT READY")
        )
        self.assertIn(
            "Auto-requeue skipped/failed: Not all party members are ready in the lobby.",
            self.log_text(res.log_dir),
        )

    def test_requeue_solo_unready_member_still_joins(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(member_count=1, ready=False)
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

    def test_requeue_no_party_404(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party_error = RiotRequestError(
            "resource not found",
            status=404,
            code="RESOURCE_NOT_FOUND",
            transient=False,
        )
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "NO PARTY FOUND")
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "NO PARTY FOUND")
        )
        self.assertIn(
            "Auto-requeue skipped/failed: No active party was found for this account.",
            self.log_text(res.log_dir),
        )

    def test_requeue_party_none_reports_no_party(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = None
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "NO PARTY FOUND")
        self.assertEqual(client.calls_named("join_queue"), [])

    def test_requeue_unexpected_party_state_fails(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(state="CUSTOM_GAME_SETUP")
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "REQUEUE FAILED - SEE LOG")
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "REQUEUE FAILED - SEE LOG")
        )
        self.assertIn(
            "Auto-requeue skipped/failed: Party is not in a queueable state "
            "(CUSTOM_GAME_SETUP).",
            self.log_text(res.log_dir),
        )

    def test_requeue_leaving_matchmaking_retries_then_succeeds(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.party = make_party(state="LEAVING_MATCHMAKING")
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)  # T0 attempt 1 -> transient RequeueError
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 1)
        self.assertEqual(len(client.calls_named("get_party")), 1)
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "RETRYING REQUEUE")
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-requeue attempt failed, retrying: Party is still leaving matchmaking.",
                    res.log_dir,
                )
            ),
            1,
        )

        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)  # T0+1: too early
        self.assertEqual(len(client.calls_named("get_party")), 1)
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "RETRYING REQUEUE")
        )

        client.party = make_party(state="DEFAULT")
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)  # T0+2: retry succeeds
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(len(client.calls_named("get_party")), 2)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

    def test_requeue_transient_error_backoff_and_give_up(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.party_error = RiotRequestError(
            "try later", status=503, code="UNAVAILABLE", transient=True
        )
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)  # attempt 1, next in 2s
        self.assertEqual(len(client.calls_named("get_party")), 1)
        self.assertEqual(bot._requeue_attempts, 1)
        self.assertTrue(bot._pending_requeue)

        self.clock.advance(1.875)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 1)

        self.clock.advance(0.125)  # +2.0
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 2)
        self.assertEqual(bot._requeue_attempts, 2)

        self.clock.advance(4.875)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 2)

        self.clock.advance(0.125)  # +5.0 -> +7.0 total
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 3)
        self.assertEqual(bot._requeue_attempts, 3)

        self.clock.advance(9.875)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 3)

        self.clock.advance(0.125)  # +10.0 -> +17.0 total
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 4)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 0)
        self.assertEqual(bot._requeue_notice, "REQUEUE FAILED - SEE LOG")
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "REQUEUE FAILED - SEE LOG")
        )
        log = self.log_text(res.log_dir)
        self.assertEqual(
            log.count("Auto-requeue attempt failed, retrying: try later"), 1
        )
        self.assertEqual(
            log.count("Auto-requeue failed after 4 attempts: try later"), 1
        )
        self.assertNotIn("Auto-requeue skipped/failed", log)

        self.clock.advance(100.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 4)

    def test_requeue_nontransient_error_on_menus_is_permanent(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.party_error = RiotRequestError(
            "nope", status=400, code="BAD_REQUEST", transient=False
        )
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "REQUEUE FAILED - SEE LOG")
        self.assertEqual(len(client.calls_named("get_party")), 1)
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "REQUEUE FAILED - SEE LOG")
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-requeue skipped/failed: nope", res.log_dir
                )
            ),
            1,
        )

        self.clock.advance(100.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 1)

    def test_requeue_riot_unavailable_is_retried(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.party_error = RiotUnavailable("Riot Client closed")
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 1)
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "RETRYING REQUEUE")
        )

        client.party_error = None
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertTrue(bot._pending_requeue)
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(len(client.calls_named("get_party")), 2)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

    def test_requeue_on_postgame_retries_every_6s_and_gives_up_after_30(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)  # T=1000 INGAME

        client.core_match_id = None
        client.join_error = RiotRequestError(
            "cannot join from postgame",
            status=400,
            code="BAD_REQUEST",
            transient=False,
        )
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)  # 404 #1
        self.assertEqual(bot._effective_state, "INGAME")
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)  # 404 #2 -> POSTGAME + attempt 1
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 1)
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "RETRYING REQUEUE")
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-requeue attempt on post-game screen failed: cannot join from postgame",
                    res.log_dir,
                )
            ),
            1,
        )

        self.clock.advance(5.875)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("join_queue")), 1)

        self.clock.advance(0.125)  # +6.0 -> attempt 2
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("join_queue")), 2)
        self.assertEqual(bot._requeue_attempts, 2)

        for _ in range(40):
            if not bot._pending_requeue:
                break
            self.clock.advance(6.0)
            bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 0)
        self.assertEqual(len(client.calls_named("join_queue")), 30)
        self.assertEqual(bot._requeue_notice, "REQUEUE FAILED - SEE LOG")
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "REQUEUE FAILED - SEE LOG")
        )
        log = self.log_text(res.log_dir)
        self.assertEqual(
            log.count("Auto-requeue failed while on post-game screen: cannot join from postgame"),
            1,
        )
        self.assertNotIn("Auto-requeue attempt failed, retrying", log)

        self.clock.advance(12.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("join_queue")), 30)

    def test_requeue_postgame_retry_resets_when_returning_to_menus(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.join_script = [
            RiotRequestError(
                "postgame busy", status=400, code="BAD_REQUEST", transient=False
            )
        ]
        client.core_match_id = None
        bot._poll_state(self.clock.now)  # 404 #1
        bot._poll_state(self.clock.now)  # 404 #2 -> POSTGAME + attempt 1 fails
        self.assertEqual(bot._requeue_attempts, 1)
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(len(client.calls_named("join_queue")), 1)

        # Presence reaches the lobby one second later, long before the 6s
        # post-game retry: the retry counter resets and the join happens now.
        self.clock.advance(1.0)
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 0)
        self.assertEqual(len(client.calls_named("join_queue")), 2)
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )
        log = self.log_text(res.log_dir)
        self.assertIn(
            "Auto-requeue attempt on post-game screen failed: postgame busy", log
        )
        self.assertNotIn("Auto-requeue attempt failed, retrying", log)

    def test_requeue_already_in_queue_returns_queue_without_joining(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.party = make_party(state="MATCHMAKING", queue_id="swiftplay")
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(len(client.calls_named("get_party")), 1)
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(client.calls_named("set_party_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )
        self.assertRegex(
            self.log_text(res.log_dir), r"action: AUTO-REQUEUE -> swiftplay"
        )

    def test_requeue_success_shows_queueing_during_grace_and_presence(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)  # 1000 INGAME

        client.presence = menus_presence(queue_id="swiftplay", party_state="DEFAULT")
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)  # 1001 join succeeds -> grace until 1016
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._auto_queueing_until, self.clock.now + 15.0)
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

        # Presence has not caught up yet, but the grace period keeps QUEUEING.
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "QUEUEING")
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

        # Party presence confirms matchmaking.
        client.presence = menus_presence(
            queue_id="swiftplay", party_state="MATCHMAKING"
        )
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "QUEUEING")
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

        # If presence never confirms, the grace expires and the bot falls back
        # to the lobby state.
        client.presence = menus_presence(queue_id="swiftplay", party_state="DEFAULT")
        self.clock.advance(13.0)  # now = 1001 + 15 = 1016
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )

    def test_manual_queue_clears_previous_requeue_notice(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(is_owner=False)
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._requeue_notice, "SKIPPED - NOT PARTY LEADER")

        client.presence = menus_presence(
            queue_id="swiftplay", party_state="MATCHMAKING"
        )
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "QUEUEING")
        self.assertIsNone(bot._requeue_notice)
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )


class AgentLockTests(BotHarness):
    def test_auto_lock_disabled_does_nothing(self):
        res = self.spawn(auto_lock_agent=False)
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)

        self.assertEqual(bot._effective_state, "PREGAME")
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "AUTO-LOCK OFF")
        )
        self.assertEqual(client.call_names(), ["get_presence"])
        self.assertIn(
            "Agent select detected (auto-lock off)", self.log_text(res.log_dir)
        )

    def test_auto_lock_selects_then_locks_random_owned_agent(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH]
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(taken=[CHAMBER])
        bot._poll_state(self.clock.now)

        self.assertEqual(bot._effective_state, "PREGAME")
        # FixedRng identity shuffle => candidates preserve owned order minus
        # Chamber, so Raze is the first candidate.
        self.assertEqual(
            client.calls,
            [
                ("get_presence",),
                ("get_pregame_match",),
                ("get_owned_agents", False),
                ("select_agent", MATCH_ID, RAZE),
                ("lock_agent", MATCH_ID, RAZE),
            ],
        )
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(bot._pregame_locked_name, "Raze")
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED RAZE")
        )
        log = self.log_text(res.log_dir)
        self.assertIn("Agent select detected (auto-lock on)", log)
        self.assertRegex(log, r"action: LOCK AGENT -> Raze")

        # Further polls during the same pick phase do not re-lock.
        calls_before = len(client.calls)
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls[calls_before:], [("get_presence",)]
        )
        self.assertEqual(
            self.activity_count(res.window, ("AGENT SELECT", "LOCKED RAZE")), 1
        )


    def test_auto_lock_prefers_selected_specific_agent(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH],
            preferred_agent_id=HUSH,
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)

        self.assertEqual(
            client.calls_named("select_agent"), [("select_agent", MATCH_ID, HUSH)]
        )
        self.assertEqual(
            client.calls_named("lock_agent"), [("lock_agent", MATCH_ID, HUSH)]
        )
        self.assertEqual(bot._pregame_locked_name, "Hush")
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED HUSH")
        )
        self.assertIn("Agent select detected (auto-lock: Hush)", self.log_text(res.log_dir))

    def test_auto_lock_falls_back_to_random_when_preferred_agent_taken(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH],
            preferred_agent_id=HUSH,
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(taken=[HUSH])
        bot._poll_state(self.clock.now)

        self.assertEqual(
            client.calls_named("lock_agent"), [("lock_agent", MATCH_ID, CHAMBER)]
        )
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )
        self.assertIn(
            "Preferred agent Hush is already taken; falling back to random owned agent",
            self.log_text(res.log_dir),
        )

    def test_auto_lock_falls_back_to_random_when_preferred_agent_not_owned(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE],
            preferred_agent_id=HUSH,
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)

        self.assertEqual(
            client.calls_named("lock_agent"), [("lock_agent", MATCH_ID, CHAMBER)]
        )
        self.assertIn(
            "Preferred agent Hush is not owned; falling back to random owned agent",
            self.log_text(res.log_dir),
        )

    def test_auto_lock_falls_back_on_409_when_preferred_agent_sniped(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH],
            preferred_agent_id=HUSH,
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        client.lock_script = [
            RiotRequestError("already taken", status=409),
            None,
        ]
        bot._poll_state(self.clock.now)

        self.assertEqual(
            client.calls_named("lock_agent"),
            [("lock_agent", MATCH_ID, HUSH), ("lock_agent", MATCH_ID, CHAMBER)],
        )
        self.assertEqual(bot._pregame_locked_name, "Chamber")
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_auto_lock_excludes_taken_agents_from_candidates(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH],
            rng=FixedRng(shuffle=lambda items: items.reverse()),
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(taken=[CHAMBER, HUSH])
        bot._poll_state(self.clock.now)
        self.assertEqual(res.rng.shuffle_calls, 1)
        self.assertEqual(
            client.calls_named("lock_agent"), [("lock_agent", MATCH_ID, RAZE)]
        )
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED RAZE")
        )

    def test_auto_lock_can_lock_agent_already_hovered_by_self(self):
        # parse_pregame excludes the local player from taken ids, so a hovered
        # agent remains a valid candidate.
        res = self.spawn(owned_agents=[AGENT_CHAMBER, AGENT_RAZE])
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(
            agent_id=CHAMBER, self_state="selected", taken=[RAZE]
        )
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls_named("select_agent"),
            [("select_agent", MATCH_ID, CHAMBER)],
        )
        self.assertEqual(
            client.calls_named("lock_agent"),
            [("lock_agent", MATCH_ID, CHAMBER)],
        )
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_auto_lock_is_random_across_seeds(self):
        locked = set()
        for seed in range(40):
            store = SettingsStore(self.tmp_path / f"seed-{seed}.json")
            client = FakeClient(
                owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH]
            )
            client.presence = pregame_presence()
            client.pregame = pregame_info()
            clock = Clock()
            bot = ValoGuardBot(
                settings=store,
                client_factory=lambda c=client: c,
                keyboard_module=FakeKeyboard(),
                window=FakeWindow(),
                log_dir=str(self.tmp_path / f"seed-log-{seed}"),
                clock=clock,
                sleeper=lambda seconds: None,
                rng=random.Random(seed),
                focus_checker=lambda: True,
            )
            bot._prepare_run()
            bot._poll_state(clock.now)
            locks = client.calls_named("lock_agent")
            self.assertEqual(len(locks), 1)
            locked.add(locks[0][2])
        self.assertEqual(locked, {CHAMBER, RAZE, HUSH})

    def test_all_owned_agents_taken_waits_until_one_frees_up(self):
        res = self.spawn(owned_agents=[AGENT_CHAMBER, AGENT_RAZE])
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(taken=[CHAMBER, RAZE])
        bot._poll_state(self.clock.now)

        self.assertEqual(bot._effective_state, "PREGAME")
        self.assertTrue(bot._pregame_waiting_for_agent)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(bot._pregame_attempts, 0)
        self.assertEqual(client.calls_named("select_agent"), [])
        self.assertEqual(client.calls_named("lock_agent"), [])
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "WAITING - ALL OWNED TAKEN"),
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-lock waiting: all owned agents are selected or locked by teammates",
                    res.log_dir,
                )
            ),
            1,
        )

        # Keep watching well past PREGAME_MAX_LOCK_ATTEMPTS without failing.
        for _ in range(10):
            bot._poll_state(self.clock.now)
        self.assertTrue(bot._pregame_waiting_for_agent)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(bot._pregame_attempts, 0)
        self.assertEqual(
            self.log_lines_matching("LOCK FAILED", res.log_dir), []
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-lock waiting: all owned agents", res.log_dir
                )
            ),
            1,
        )

        # A teammate releases Raze, so Chamber becomes available.
        client.pregame = pregame_info(taken=[RAZE])
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._pregame_waiting_for_agent)
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(
            client.calls_named("lock_agent"),
            [("lock_agent", MATCH_ID, CHAMBER)],
        )
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_agent_already_locked_is_detected_without_posting(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(agent_id=CHAMBER, self_state="locked")
        bot._poll_state(self.clock.now)

        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(client.calls_named("get_owned_agents"), [])
        self.assertEqual(client.calls_named("select_agent"), [])
        self.assertEqual(client.calls_named("lock_agent"), [])
        self.assertIn("Agent already locked: Chamber", self.log_text(res.log_dir))

        calls_before = len(client.calls)
        bot._poll_state(self.clock.now)
        self.assertEqual(client.calls[calls_before:], [("get_presence",)])

    def test_agent_already_locked_without_agent_id(self):
        res = self.spawn()
        res.client.presence = pregame_presence()
        res.client.pregame = pregame_info(agent_id=None, self_state="locked")
        res.bot._poll_state(self.clock.now)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED AGENT")
        )
        self.assertTrue(res.bot._pregame_done_match_id)

    def test_auto_lock_does_not_call_agent_name_when_not_locked(self):
        # Sanity guard: unlocking flow never touches agent_name.
        res = self.spawn(owned_agents=[AGENT_CHAMBER])
        res.client.presence = pregame_presence()
        res.client.pregame = pregame_info()
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.client.calls_named("agent_name"), [])

    def test_race_400_409_tries_next_candidate_in_same_poll(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH],
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        client.select_script = [None, None, None]
        client.lock_script = [
            RiotRequestError("taken", status=409, code="CONFLICT", transient=False),
            RiotRequestError("bad", status=400, code="BAD_REQUEST", transient=False),
            None,
        ]
        bot._poll_state(self.clock.now)

        self.assertEqual(
            client.calls[2:],
            [
                ("get_owned_agents", False),
                ("select_agent", MATCH_ID, CHAMBER),
                ("lock_agent", MATCH_ID, CHAMBER),
                ("select_agent", MATCH_ID, RAZE),
                ("lock_agent", MATCH_ID, RAZE),
                ("select_agent", MATCH_ID, HUSH),
                ("lock_agent", MATCH_ID, HUSH),
            ],
        )
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(bot._pregame_locked_name, "Hush")
        self.assertEqual(bot._pregame_attempts, 0)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED HUSH")
        )
        log = self.log_text(res.log_dir)
        self.assertRegex(log, r"action: LOCK AGENT -> Hush")
        self.assertNotIn("LOCK FAILED", log)

    def test_race_only_tries_three_candidates_per_poll_then_retries(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH, AGENT_JETT],
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        conflict = RiotRequestError(
            "taken", status=409, code="CONFLICT", transient=False
        )
        client.lock_script = [conflict, conflict, conflict, None]
        bot._poll_state(self.clock.now)

        self.assertEqual(
            client.calls_named("select_agent"),
            [
                ("select_agent", MATCH_ID, CHAMBER),
                ("select_agent", MATCH_ID, RAZE),
                ("select_agent", MATCH_ID, HUSH),
            ],
        )
        self.assertEqual(len(client.calls_named("lock_agent")), 3)
        self.assertEqual(bot._pregame_attempts, 1)
        self.assertFalse(bot._pregame_failed)
        self.assertIsNone(bot._pregame_done_match_id)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKING... RETRY 1")
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-lock attempt failed, retrying: taken", res.log_dir
                )
            ),
            1,
        )

        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("select_agent")), 4)
        self.assertEqual(len(client.calls_named("lock_agent")), 4)
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_lock_404_waits_for_pick_phase_without_counting_attempt(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        client.select_error = RiotRequestError(
            "not in pick phase",
            status=404,
            code="RESOURCE_NOT_FOUND",
            transient=False,
        )
        bot._poll_state(self.clock.now)

        self.assertEqual(bot._pregame_attempts, 0)
        self.assertFalse(bot._pregame_failed)
        self.assertIsNone(bot._pregame_done_match_id)
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "WAITING FOR PICK PHASE"),
        )
        self.assertEqual(client.calls_named("lock_agent"), [])

        client.select_error = None
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_pregame_lookup_404_or_none_waits_for_pick_phase(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame_error = RiotRequestError(
            "resource not found",
            status=404,
            code="RESOURCE_NOT_FOUND",
            transient=False,
        )
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_attempts, 0)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "WAITING FOR PICK PHASE"),
        )
        self.assertEqual(client.calls_named("get_owned_agents"), [])

        client.pregame_error = None
        client.pregame = None
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_attempts, 0)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "WAITING FOR PICK PHASE"),
        )

        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_permanent_pregame_error_fails_immediately(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame_error = RiotRequestError(
            "forbidden", status=403, code="FORBIDDEN", transient=False
        )
        bot._poll_state(self.clock.now)

        self.assertTrue(bot._pregame_failed)
        self.assertEqual(bot._pregame_attempts, 1)
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "LOCK FAILED - PICK MANUALLY"),
        )
        log = self.log_text(res.log_dir)
        self.assertEqual(len(self.log_lines_matching("Auto-lock failed: forbidden", res.log_dir)), 1)
        self.assertNotIn("retrying", log)

        calls_before = len(client.calls)
        bot._poll_state(self.clock.now)
        self.assertEqual(client.calls[calls_before:], [("get_presence",)])

    def test_permanent_lock_error_fails_immediately(self):
        res = self.spawn(owned_agents=[AGENT_CHAMBER, AGENT_RAZE])
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        client.lock_error = RiotRequestError(
            "not allowed", status=403, code="FORBIDDEN", transient=False
        )
        bot._poll_state(self.clock.now)

        self.assertTrue(bot._pregame_failed)
        self.assertEqual(bot._pregame_attempts, 1)
        self.assertEqual(
            client.calls_named("lock_agent"), [("lock_agent", MATCH_ID, CHAMBER)]
        )
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "LOCK FAILED - PICK MANUALLY"),
        )
        self.assertEqual(
            len(self.log_lines_matching("Auto-lock failed: not allowed", res.log_dir)),
            1,
        )

    def test_transient_errors_retry_then_fail_after_max_attempts(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame_error = RiotRequestError(
            "down", status=503, code="UNAVAILABLE", transient=True
        )
        for attempt in range(1, 6):
            bot._poll_state(self.clock.now)
            self.assertEqual(bot._pregame_attempts, attempt)
            self.assertFalse(bot._pregame_failed)
            self.assertEqual(
                res.window.last_activity(),
                ("AGENT SELECT", f"LOCKING... RETRY {attempt}"),
            )

        bot._poll_state(self.clock.now)  # 6th failure reaches the limit
        self.assertEqual(bot._pregame_attempts, 6)
        self.assertTrue(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "LOCK FAILED - PICK MANUALLY"),
        )
        log = self.log_text(res.log_dir)
        self.assertEqual(
            log.count("Auto-lock attempt failed, retrying: down"), 1
        )
        self.assertEqual(log.count("Auto-lock failed: down"), 1)
        self.assertEqual(len(client.calls_named("get_pregame_match")), 6)

        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_pregame_match")), 6)

    def test_transient_error_then_success(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame_error = RiotUnavailable("Riot Client restarting")
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_attempts, 1)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKING... RETRY 1")
        )

        client.pregame_error = None
        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_empty_owned_agents_retries_then_fails(self):
        res = self.spawn(owned_agents=[])
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        for attempt in range(1, 6):
            bot._poll_state(self.clock.now)
            self.assertEqual(bot._pregame_attempts, attempt)
            self.assertFalse(bot._pregame_failed)
            self.assertEqual(
                res.window.last_activity(),
                ("AGENT SELECT", f"LOCKING... RETRY {attempt}"),
            )
        bot._poll_state(self.clock.now)
        self.assertTrue(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "LOCK FAILED - PICK MANUALLY"),
        )
        self.assertEqual(client.calls_named("select_agent"), [])
        log = self.log_text(res.log_dir)
        self.assertEqual(
            log.count(
                "Auto-lock failed: no owned agents were returned by Riot"
            ),
            1,
        )

    def test_owned_agents_permanent_error_fails_immediately(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        client.owned_error = RiotRequestError(
            "bad request", status=400, code="BAD_REQUEST", transient=False
        )
        bot._poll_state(self.clock.now)
        self.assertTrue(bot._pregame_failed)
        self.assertEqual(bot._pregame_attempts, 1)
        self.assertEqual(client.calls_named("select_agent"), [])
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "LOCK FAILED - PICK MANUALLY"),
        )
        self.assertEqual(
            len(self.log_lines_matching("Auto-lock failed: bad request", res.log_dir)),
            1,
        )

    def test_owned_agents_transient_error_retries_then_succeeds(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        client.owned_script = [RiotUnavailable("temporary")]
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_attempts, 1)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKING... RETRY 1")
        )

        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_next_agent_select_resets_previous_lock(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE],
            rng=FixedRng(shuffle=lambda items: items.sort(key=lambda a: a.name)),
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(taken=[CHAMBER], match_id=MATCH_ID)
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_locked_name, "Raze")

        # Back to lobby without a match (dodge), then a second agent select.
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertIsNone(bot._pregame_done_match_id)
        self.assertIsNone(bot._pregame_locked_name)

        client.presence = pregame_presence()
        client.pregame = pregame_info(
            taken=[RAZE, HUSH], match_id="match-two"
        )
        client.owned = [AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH]
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls_named("lock_agent"),
            [
                ("lock_agent", MATCH_ID, RAZE),
                ("lock_agent", "match-two", CHAMBER),
            ],
        )
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_toggling_auto_lock_off_resets_failure_and_can_resume(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame_error = RiotRequestError(
            "forbidden", status=403, code="FORBIDDEN", transient=False
        )
        bot._poll_state(self.clock.now)
        self.assertTrue(bot._pregame_failed)

        res.store.update({"auto_lock_agent": False})
        client.pregame_error = None
        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "AUTO-LOCK OFF")
        )
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(bot._pregame_attempts, 0)

        res.store.update({"auto_lock_agent": True})
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls_named("lock_agent"),
            [("lock_agent", MATCH_ID, CHAMBER)],
        )
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_live_toggle_off_while_waiting_resets_wait_flag(self):
        res = self.spawn(owned_agents=[AGENT_CHAMBER])
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(taken=[CHAMBER])
        bot._poll_state(self.clock.now)
        self.assertTrue(bot._pregame_waiting_for_agent)

        res.store.update({"auto_lock_agent": False})
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._pregame_waiting_for_agent)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "AUTO-LOCK OFF")
        )


class IntegratedFlowTests(BotHarness):
    def test_full_solo_flow_lock_play_requeue_and_play_again(self):
        res = self.spawn(
            auto_requeue=True,
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE],
        )
        client, bot, window, keyboard = res.client, res.bot, res.window, res.keyboard

        def step():
            self.clock.advance(1.0)
            bot._tick(self.clock.now)

        # 1. Idle lobby.
        client.presence = menus_presence(queue_id="swiftplay")
        step()
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertEqual(window.last_activity(), ("LOBBY", "WAITING FOR MATCH"))
        self.assertEqual(keyboard.events, [])

        # 2. Agent select starts; Chamber is taken, so Raze is locked.
        client.presence = pregame_presence(queue_id="swiftplay")
        client.pregame = pregame_info(taken=[CHAMBER], match_id=MATCH_ID)
        step()
        self.assertEqual(bot._effective_state, "PREGAME")
        self.assertEqual(
            client.calls_named("select_agent"),
            [("select_agent", MATCH_ID, RAZE)],
        )
        self.assertEqual(
            client.calls_named("lock_agent"),
            [("lock_agent", MATCH_ID, RAZE)],
        )
        self.assertEqual(window.last_activity(), ("AGENT SELECT", "LOCKED RAZE"))
        self.assertEqual(keyboard.events, [])

        # 3. Match starts (presence INGAME + live core-game).
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        step()
        self.assertEqual(bot._effective_state, "INGAME")
        self.assertTrue(bot._had_match)
        self.assertEqual(window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE"))
        self.assertEqual(keyboard.events, [])

        # 4. Anti-AFK presses a key while the match is confirmed live.
        step()
        self.assertEqual(keyboard.events, [("press", "w")])
        self.assertEqual(keyboard.down, ["w"])
        self.assertEqual(bot._action_count, 1)
        self.assertIn("on_action()", window.scripts)

        # 5. First core-game 404 pauses input but does not end the match yet.
        client.core_match_id = None
        step()
        self.assertEqual(bot._effective_state, "INGAME")
        self.assertEqual(
            window.last_activity(), ("IN-GAME", "CHECKING MATCH STATE")
        )
        self.assertEqual(keyboard.events, [("press", "w")])

        # 6. Second 404 confirms the match ended; the held key is released and
        #    the auto-requeue joins the same queue.
        step()
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertEqual(
            keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertEqual(keyboard.down, [])
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))

        # 7. Presence is still INGAME but the grace period shows IN QUEUE.
        step()
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertEqual(window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))
        self.assertEqual(keyboard.events, [("press", "w"), ("release", "w")])

        # 8. Presence returns to the lobby with matchmaking active.
        client.presence = menus_presence(
            queue_id="swiftplay", party_state="MATCHMAKING"
        )
        step()
        self.assertEqual(bot._effective_state, "QUEUEING")
        self.assertEqual(window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))

        # 9. The next agent select locks an agent again.
        client.presence = pregame_presence(queue_id="swiftplay")
        client.pregame = pregame_info(taken=[CHAMBER], match_id="match-two")
        step()
        self.assertEqual(bot._effective_state, "PREGAME")
        self.assertEqual(len(client.calls_named("select_agent")), 2)
        self.assertEqual(len(client.calls_named("lock_agent")), 2)
        self.assertEqual(window.last_activity(), ("AGENT SELECT", "LOCKED RAZE"))
        self.assertEqual(keyboard.events, [("press", "w"), ("release", "w")])

        # 10. Second match starts.
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = "match-two"
        step()
        self.assertEqual(bot._effective_state, "INGAME")
        self.assertTrue(bot._had_match)

        # 11. First 404 of the second match.
        client.core_match_id = None
        step()
        self.assertEqual(bot._effective_state, "INGAME")
        self.assertEqual(
            window.last_activity(), ("IN-GAME", "CHECKING MATCH STATE")
        )
        # The bot pressed a key while the second match was live.
        self.assertEqual(keyboard.events[-1], ("press", "w"))

        # 12. Second 404 ends the second match and requeues again.
        step()
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertEqual(keyboard.down, [])
        self.assertEqual(
            keyboard.released, ["w", "w"]
        )
        self.assertEqual(len(client.calls_named("join_queue")), 2)
        self.assertEqual(window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))
        self.assertNotIn("stopBot()", window.scripts)


if __name__ == "__main__":
    unittest.main()
