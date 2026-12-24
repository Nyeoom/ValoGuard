# ValoGuard.py - Anti-AFK tool for VALORANT
# MIT License - Copyright (c) 2026 Qode
# See LICENSE file for full license text

from __future__ import annotations

import json
import os
import random
import sys
import threading
import time
from datetime import datetime

try:
    import keyboard
except ImportError:  # Allows headless tests / importing helpers without the dependency.
    keyboard = None

from riot import (
    QUEUE_STATES,
    RiotClient,
    RiotError,
    RiotRequestError,
    RiotUnavailable,
)
from settings import SettingsStore

LOG_DIR = "log"
LOG_FILE = os.path.join(LOG_DIR, "log.txt")
RUN_SECONDS = 4800  # 80 minutes
MOVE_HOLD_SECONDS = 2
MOVE_PAUSE_SECONDS = 1
LISTENER_LOOP_DELAY = 0.2

STATE_POLL_INTERVAL = 1.0
OFFLINE_RETRY_SECONDS = 3.0

CORE_NOT_FOUND_CONFIRM = 2
PREGAME_MAX_LOCK_ATTEMPTS = 6
LOCK_CANDIDATES_PER_POLL = 3

POSTGAME_REQUEUE_RETRY_SECONDS = 6.0
POSTGAME_REQUEUE_MAX_ATTEMPTS = 30
REQUEUE_RETRY_DELAYS = (2.0, 5.0, 10.0, 15.0)
REQUEUE_MAX_ATTEMPTS = len(REQUEUE_RETRY_DELAYS)
AUTO_QUEUEING_GRACE_SECONDS = 15.0

GAME_PROCESS_NAME = "valorant-win64-shipping.exe"

MOVE_ACTIONS = [
    ("FORWARD", "w"),
    ("BACKWARDS", "s"),
    ("LEFT", "a"),
    ("RIGHT", "d"),
    ("UP", "space"),
]


class RequeueError(Exception):
    def __init__(self, message, permanent=False, short=None):
        super().__init__(message)
        self.permanent = permanent
        self.short = short


def current_time_str():
    return datetime.now().strftime("%H:%M:%S%p")


def _log_path(log_dir=LOG_DIR):
    return os.path.join(log_dir, "log.txt")


def check_files(log_dir=LOG_DIR):
    os.makedirs(log_dir, exist_ok=True)
    path = _log_path(log_dir)
    if not os.path.exists(path):
        with open(path, "a", encoding="utf-8"):
            pass


def logger(timestamp, action, info, log_dir=LOG_DIR):
    check_files(log_dir)
    text = "[" + timestamp + "] action: " + action + " -> " + info
    with open(_log_path(log_dir), "a", encoding="utf-8") as log:
        log.write(text + "\n")


def status_logger(text, log_dir=LOG_DIR):
    check_files(log_dir)
    with open(_log_path(log_dir), "a", encoding="utf-8") as log:
        log.write(text + "\n")


# ── Legacy keyboard helpers (kept for compatibility) ─────────────────────────
def perform_movement(key_to_press):
    keyboard.press(key_to_press)
    time.sleep(MOVE_HOLD_SECONDS)
    keyboard.release(key_to_press)
    time.sleep(MOVE_PAUSE_SECONDS)


def write_to_team(message):
    keyboard.press_and_release("enter")
    time.sleep(0.2)
    keyboard.write(message)
    keyboard.press_and_release("enter")


def write_to_global(message):
    keyboard.press_and_release("shift+enter")
    time.sleep(0.2)
    keyboard.write(message)
    keyboard.press_and_release("enter")


def move(index):
    try:
        action, key_to_press = MOVE_ACTIONS[index]
    except IndexError:
        return "ERROR: Index out of range"
    perform_movement(key_to_press)
    return action


# ── Foreground window check ──────────────────────────────────────────────────
def _build_windows_focus_probe():
    """Create a fast probe returning the foreground process executable name.

    Returns "" when there is no foreground window and None when the process
    name cannot be determined.
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    process_query_limited_information = 0x1000

    def focused_process_name():
        try:
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return ""
            pid = wintypes.DWORD(0)
            if not user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
                return None
            if not pid.value:
                return ""
            handle = kernel32.OpenProcess(
                process_query_limited_information, False, pid.value
            )
            if not handle:
                return None
            try:
                buffer = ctypes.create_unicode_buffer(1024)
                size = wintypes.DWORD(len(buffer))
                if not kernel32.QueryFullProcessImageNameW(
                    handle, 0, buffer, ctypes.byref(size)
                ):
                    return None
                return os.path.basename(buffer.value).lower()
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None

    return focused_process_name


_focus_probe = None
_focus_probe_failed = False


def _focused_process_name():
    global _focus_probe, _focus_probe_failed
    if os.name != "nt":
        return None
    if _focus_probe is None and not _focus_probe_failed:
        try:
            _focus_probe = _build_windows_focus_probe()
        except Exception:
            _focus_probe_failed = True
            return None
    if _focus_probe is None:
        return None
    return _focus_probe()


def default_focus_checker():
    """Return True while VALORANT is the foreground window.

    Movement keys are synthesized OS-wide and therefore land in whichever app
    has focus. If the foreground process cannot be determined we fail open so
    anti-AFK keeps working; when another app is clearly focused we pause.
    """
    name = _focused_process_name()
    if not name:
        return name is None
    return name == GAME_PROCESS_NAME


# ── Bot ──────────────────────────────────────────────────────────────────────
class ValoGuardBot:
    """Anti-AFK, auto-requeue and random owned-agent locking state machine.

    Movement keys are only sent while a live match is confirmed through Riot's
    core-game endpoint and the game window is focused. This prevents stray
    Space/WASD presses from clicking "Play Again" on the post-game screen,
    typing into other apps, or interfering with agent select.
    """

    def __init__(
        self,
        settings=None,
        client_factory=None,
        keyboard_module=None,
        window=None,
        log_dir=None,
        clock=None,
        sleeper=None,
        rng=None,
        focus_checker=None,
    ):
        self.settings = settings if settings is not None else SettingsStore()
        self._client_factory = client_factory or RiotClient
        self._keyboard = keyboard if keyboard_module is None else keyboard_module
        self._window = window
        self._log_dir = log_dir if log_dir is not None else LOG_DIR
        self._clock = clock or time.monotonic
        self._sleeper = sleeper or time.sleep
        self._rng = rng or random.Random()
        self._focus_checker = focus_checker or default_focus_checker

        self.running = False
        self._client = None
        self._thread = None
        self._thread_lock = threading.Lock()
        self._stop_requested = False
        self._reset_runtime_state()

    # ── public API ──
    def set_window(self, window):
        self._window = window

    def start_async(self) -> bool:
        with self._thread_lock:
            if self.running:
                return False
            self.running = True
            self._stop_requested = False
            try:
                thread = threading.Thread(
                    target=self._thread_entry, name="ValoGuardBot", daemon=True
                )
                self._thread = thread
                thread.start()
            except Exception:
                self.running = False
                self._thread = None
                raise
            return True

    def run(self):
        """Run synchronously until stopped (legacy entry point)."""
        with self._thread_lock:
            if self.running:
                return
            self.running = True
            self._stop_requested = False
        self._thread_entry()

    def stop(self, wait=False, timeout=2.0):
        self._stop_requested = True
        if wait:
            thread = self._thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout)
        # Release immediately even when the worker is still blocked in a
        # network call so a movement key is never left held down.
        self._release_held_key()

    # ── lifecycle ──
    def _thread_entry(self):
        try:
            self._thread_main()
        finally:
            with self._thread_lock:
                if self._thread is threading.current_thread():
                    self._thread = None

    def _thread_main(self):
        js_reset = False
        try:
            if self._execute_run():
                js_reset = True
        except Exception as exc:
            js_reset = True
            self._safe_status(f"ValoGuard stopped unexpectedly: {exc!r}")
        finally:
            self._release_held_key()
            self.running = False
            if js_reset:
                self._emit_js("stopBot()")

    def _execute_run(self):
        self._prepare_run()
        start_time = self._clock()
        auto_stopped = False

        self._log_status("ValoGuard started")
        self._emit_activity("CONNECTING", "LOCATING RIOT CLIENT")

        try:
            while not self._stop_requested:
                now = self._clock()
                if (now - start_time) > RUN_SECONDS:
                    auto_stopped = True
                    break
                try:
                    self._tick(now)
                except Exception as exc:
                    self._log_unexpected_error(exc)
                if (self._clock() - start_time) > RUN_SECONDS:
                    auto_stopped = True
                    break
                self._sleeper(LISTENER_LOOP_DELAY)
        finally:
            self._release_held_key()
            if auto_stopped:
                self._log_status("ValoGuard auto-stopped after 80 minutes")
            self._safe_status("ValoGuard stopped")
        return auto_stopped

    def _reset_runtime_state(self):
        self._client = None
        self._effective_state = "STARTING"
        self._had_match = False
        self._match_start_logged = False
        self._match_end_processed = False
        self._pending_requeue = False
        self._requeue_attempts = 0
        self._next_requeue_at = 0.0
        self._requeue_notice = None
        self._auto_queueing_until = 0.0
        self._last_queue_id = None

        self._core_seen = False
        self._core_not_found = 0
        self._core_live_ok = False

        self._pregame_done_match_id = None
        self._pregame_locked_name = None
        self._pregame_failed = False
        self._pregame_attempts = 0
        self._pregame_waiting_for_agent = False

        self._held_key = None
        self._held_release_at = 0.0
        self._next_move_at = 0.0
        self._action_count = 0
        self._movement_error_detail = None
        self._focus_paused = False

        self._last_activity = None
        self._offline_log_key = None
        self._unexpected_error_logged = None
        self._next_poll_at = 0.0

    def _prepare_run(self):
        self._reset_runtime_state()
        self._client = self._client_factory()

    # ── logging / UI bridge ──
    def _write_log(self, writer, *args):
        try:
            writer(*args, self._log_dir)
        except OSError as exc:
            print(f"ValoGuard log write failed: {exc}", file=sys.stderr)

    def _log_status(self, text):
        self._write_log(status_logger, "[" + current_time_str() + "] " + text)

    def _safe_status(self, text):
        try:
            self._log_status(text)
        except Exception:
            pass

    def _action_log(self, action, info):
        self._write_log(logger, current_time_str(), action, str(info))

    def _log_unexpected_error(self, exc):
        message = f"{type(exc).__name__}: {exc}"
        if message == self._unexpected_error_logged:
            return
        self._unexpected_error_logged = message
        self._log_status(f"Unexpected error while running: {message}")

    def _emit_js(self, script):
        try:
            if self._window:
                self._window.evaluate_js(script)
        except Exception:
            pass

    def _emit_activity(self, label, detail):
        label = str(label or "").upper()
        detail = str(detail or "").upper()
        key = (label, detail)
        if key == self._last_activity:
            return
        self._last_activity = key
        self._emit_js(
            f"on_bot_activity({json.dumps(label)}, {json.dumps(detail)})"
        )

    # ── main loop tick ──
    def _tick(self, now):
        self._movement_tick(now)
        if now >= self._next_poll_at:
            self._poll_state(now)
            interval = (
                OFFLINE_RETRY_SECONDS
                if self._effective_state == "OFFLINE"
                else STATE_POLL_INTERVAL
            )
            self._next_poll_at = now + interval

    # ── state polling ──
    def _poll_state(self, now):
        settings = self.settings.snapshot()
        try:
            presence = self._client.get_presence()
        except RiotError as exc:
            self._enter_offline("Riot Client", str(exc), now)
            return
        except Exception as exc:
            self._enter_offline("Riot Client", f"Unexpected error: {exc!r}", now)
            return

        loop_state = (presence.loop_state or "").upper()
        if loop_state not in ("OFFLINE", ""):
            self._offline_log_key = None

        if loop_state == "PREGAME":
            self._on_pregame(now, presence, settings)
        elif loop_state == "INGAME":
            self._on_ingame_presence(now, presence, settings)
        elif loop_state in ("OFFLINE", ""):
            self._enter_offline(
                "VALORANT", "VALORANT is not running", now, valorant_missing=True
            )
        else:
            self._on_menu_presence(now, presence, settings)

        if (
            self._pending_requeue
            and self._effective_state in ("MENUS", "POSTGAME")
        ):
            self._process_requeue(now, settings)

    def _begin_new_match_cycle(self):
        self._had_match = False
        self._match_start_logged = False
        self._match_end_processed = False
        self._pending_requeue = False
        self._requeue_attempts = 0
        self._next_requeue_at = 0.0
        self._requeue_notice = None
        self._auto_queueing_until = 0.0
        self._reset_core_tracking()

    def _reset_core_tracking(self):
        self._core_seen = False
        self._core_not_found = 0
        self._core_live_ok = False

    def _reset_pregame(self):
        self._pregame_done_match_id = None
        self._pregame_locked_name = None
        self._pregame_failed = False
        self._pregame_attempts = 0
        self._pregame_waiting_for_agent = False

    @staticmethod
    def _queue_label(queue_id):
        return (
            str(queue_id or "matchmaking")
            .replace("_", " ")
            .replace("-", " ")
            .upper()
        )

    def _is_queueing(self, presence, now):
        party_state = (presence.party_state or "").upper() if presence else ""
        return party_state in QUEUE_STATES or now < self._auto_queueing_until

    # ── pre-game / agent select ──
    def _on_pregame(self, now, presence, settings):
        previous = self._effective_state
        if previous != "PREGAME":
            self._begin_new_match_cycle()
            self._reset_pregame()
            self._last_queue_id = presence.queue_id or self._last_queue_id
            self._effective_state = "PREGAME"
            if not settings["auto_lock_agent"]:
                lock_text = "auto-lock off"
            elif settings.get("preferred_agent_id"):
                target_name = self._client.agent_name(settings["preferred_agent_id"])
                lock_text = f"auto-lock: {target_name}"
            else:
                lock_text = "auto-lock on"
            self._log_status(f"Agent select detected ({lock_text})")
        else:
            self._last_queue_id = presence.queue_id or self._last_queue_id
            self._effective_state = "PREGAME"
        self._handle_pregame(now, settings)

    def _handle_pregame(self, now, settings):
        if not settings["auto_lock_agent"]:
            if (
                self._pregame_failed
                or self._pregame_attempts
                or self._pregame_waiting_for_agent
            ):
                self._pregame_failed = False
                self._pregame_attempts = 0
                self._pregame_waiting_for_agent = False
            self._emit_activity("AGENT SELECT", "AUTO-LOCK OFF")
            return

        if self._pregame_done_match_id:
            name = self._pregame_locked_name or "AGENT"
            self._emit_activity("AGENT SELECT", f"LOCKED {name.upper()}")
            return

        if self._pregame_failed:
            self._emit_activity("AGENT SELECT", "LOCK FAILED - PICK MANUALLY")
            return

        try:
            info = self._client.get_pregame_match()
        except RiotRequestError as exc:
            if exc.status == 404:
                self._emit_activity("AGENT SELECT", "WAITING FOR PICK PHASE")
                return
            self._pregame_attempts += 1
            self._fail_or_retry_lock(
                str(exc), permanent=(not exc.transient and exc.status not in (429,))
            )
            return
        except RiotUnavailable as exc:
            self._pregame_attempts += 1
            self._fail_or_retry_lock(str(exc), permanent=False)
            return
        except RiotError as exc:
            self._pregame_attempts += 1
            self._fail_or_retry_lock(str(exc), permanent=False)
            return

        if info is None:
            self._emit_activity("AGENT SELECT", "WAITING FOR PICK PHASE")
            return

        if info.self_state == "locked":
            name = (
                self._client.agent_name(info.self_agent_id)
                if info.self_agent_id
                else "AGENT"
            )
            self._pregame_done_match_id = info.match_id
            self._pregame_locked_name = name
            self._log_status(f"Agent already locked: {name}")
            self._emit_activity("AGENT SELECT", f"LOCKED {name.upper()}")
            return

        self._attempt_pregame_lock(info, preferred_agent_id=settings.get("preferred_agent_id"))

    def _attempt_pregame_lock(self, info, preferred_agent_id=None):
        try:
            owned = self._client.get_owned_agents()
        except RiotRequestError as exc:
            self._pregame_attempts += 1
            self._fail_or_retry_lock(
                str(exc), permanent=(not exc.transient and exc.status not in (429,))
            )
            return
        except RiotError as exc:
            self._pregame_attempts += 1
            self._fail_or_retry_lock(str(exc), permanent=False)
            return

        if not owned:
            self._pregame_attempts += 1
            self._fail_or_retry_lock(
                "no owned agents were returned by Riot", permanent=False
            )
            return

        candidates = [
            agent for agent in owned if agent.id.lower() not in info.taken_agent_ids
        ]
        if not candidates:
            # Teammates may switch picks before locking starts, so keep watching
            # instead of giving up after a few seconds.
            if not self._pregame_waiting_for_agent:
                self._pregame_waiting_for_agent = True
                self._log_status(
                    "Auto-lock waiting: all owned agents are selected or locked by teammates"
                )
            self._emit_activity("AGENT SELECT", "WAITING - ALL OWNED TAKEN")
            return
        self._pregame_waiting_for_agent = False

        target_id = (preferred_agent_id or "").strip().lower() or None
        if target_id:
            preferred = [a for a in candidates if a.id.lower() == target_id]
            others = [a for a in candidates if a.id.lower() != target_id]
            self._rng.shuffle(others)
            if preferred:
                candidates = preferred + others
            else:
                owned_ids = {a.id.lower() for a in owned}
                target_name = self._client.agent_name(target_id)
                reason = "already taken" if target_id in owned_ids else "not owned"
                self._log_status(
                    f"Preferred agent {target_name} is {reason}; falling back to random owned agent"
                )
                candidates = others
        else:
            self._rng.shuffle(candidates)

        last_error = None
        for agent in candidates[:LOCK_CANDIDATES_PER_POLL]:
            try:
                self._client.select_agent(info.match_id, agent.id)
                self._client.lock_agent(info.match_id, agent.id)
            except RiotRequestError as exc:
                if exc.status == 404:
                    self._emit_activity("AGENT SELECT", "WAITING FOR PICK PHASE")
                    return
                if exc.status in (400, 409):
                    last_error = exc
                    continue
                self._pregame_attempts += 1
                self._fail_or_retry_lock(
                    str(exc),
                    permanent=(not exc.transient and exc.status not in (429,)),
                )
                return
            except RiotUnavailable as exc:
                self._pregame_attempts += 1
                self._fail_or_retry_lock(str(exc), permanent=False)
                return
            except RiotError as exc:
                self._pregame_attempts += 1
                self._fail_or_retry_lock(str(exc), permanent=False)
                return

            self._pregame_done_match_id = info.match_id
            self._pregame_locked_name = agent.name
            self._action_log("LOCK AGENT", agent.name)
            self._emit_activity("AGENT SELECT", f"LOCKED {agent.name.upper()}")
            return

        self._pregame_attempts += 1
        self._fail_or_retry_lock(
            str(last_error) if last_error else "no owned agent could be locked",
            permanent=False,
        )

    def _fail_or_retry_lock(self, message, permanent):
        if permanent or self._pregame_attempts >= PREGAME_MAX_LOCK_ATTEMPTS:
            self._pregame_failed = True
            self._log_status(f"Auto-lock failed: {message}")
            self._emit_activity("AGENT SELECT", "LOCK FAILED - PICK MANUALLY")
            return
        if self._pregame_attempts == 1:
            self._log_status(f"Auto-lock attempt failed, retrying: {message}")
        self._emit_activity(
            "AGENT SELECT", f"LOCKING... RETRY {self._pregame_attempts}"
        )

    # ── in-game observation & match-end detection ──
    def _ingame_detail(self):
        if self._movement_error_detail:
            return self._movement_error_detail
        if self._focus_paused:
            return "PAUSED - GAME NOT FOCUSED"
        return "ANTI-AFK ACTIVE"

    def _on_ingame_presence(self, now, presence, settings):
        previous = self._effective_state
        if previous == "PREGAME":
            self._reset_pregame()

        probe_error = None
        core_match_id = None
        try:
            core_match_id = self._client.get_coregame_match_id()
        except RiotError as exc:
            probe_error = exc

        if probe_error is None and core_match_id:
            if previous != "INGAME":
                if not (previous == "LOADING" and not self._match_end_processed):
                    self._reset_pregame()
                    self._begin_new_match_cycle()
            self._effective_state = "INGAME"
            self._core_seen = True
            self._core_not_found = 0
            self._core_live_ok = True
            self._pending_requeue = False
            self._last_queue_id = presence.queue_id or self._last_queue_id
            self._had_match = True
            if not self._match_start_logged:
                self._match_start_logged = True
                self._log_status("Match started - anti-AFK active")
            self._emit_activity("IN-GAME", self._ingame_detail())
            return

        if probe_error is None and not core_match_id:
            if self._core_seen:
                self._core_not_found += 1
                self._core_live_ok = False
                if (
                    self._core_not_found >= CORE_NOT_FOUND_CONFIRM
                    or previous != "INGAME"
                ):
                    self._effective_state = "POSTGAME"
                    self._on_match_ended(now, settings)
                    self._emit_passive_activity(settings, presence=presence, now=now)
                    return
                self._effective_state = "INGAME"
                self._emit_activity("IN-GAME", "CHECKING MATCH STATE")
                return
            self._effective_state = "LOADING"
            if previous == "PREGAME":
                self._emit_activity("LOADING", "ENTERING MATCH")
            else:
                self._emit_activity("WAITING", "CONFIRMING MATCH")
            return

        # Core-game probe failed (network/API error). Stop sending keys until we
        # can confirm the match is still live, but keep the match state so a
        # transient failure does not drop tracking.
        self._core_live_ok = False
        if previous == "INGAME":
            self._effective_state = "INGAME"
            self._emit_activity("IN-GAME", "RECONNECTING TO RIOT API")
            return
        if previous == "POSTGAME":
            self._effective_state = "POSTGAME"
            self._on_match_ended(now, settings)
            self._emit_passive_activity(settings, presence=presence, now=now)
            return
        self._effective_state = "LOADING"
        if previous == "PREGAME":
            self._emit_activity("LOADING", "ENTERING MATCH")
        else:
            self._emit_activity("WAITING", "CONFIRMING MATCH")

    def _on_menu_presence(self, now, presence, settings):
        previous = self._effective_state
        if previous == "PREGAME":
            self._reset_pregame()
            self._log_status(
                "Agent select ended before the match started - not requeueing"
            )
        elif (
            previous in ("INGAME", "LOADING", "POSTGAME")
            and self._had_match
            and not self._match_end_processed
        ):
            self._on_match_ended(now, settings)

        if previous == "POSTGAME" and self._pending_requeue:
            self._requeue_attempts = 0
            self._next_requeue_at = now

        self._reset_core_tracking()

        if self._is_queueing(presence, now):
            self._effective_state = "QUEUEING"
            if self._pending_requeue:
                self._pending_requeue = False
                self._requeue_attempts = 0
            self._requeue_notice = None
            self._last_queue_id = presence.queue_id or self._last_queue_id
            self._emit_activity(
                "IN QUEUE", self._queue_label(presence.queue_id or self._last_queue_id)
            )
            return

        self._effective_state = "MENUS"
        self._emit_passive_activity(settings, presence=presence, now=now)

    def _on_match_ended(self, now, settings):
        if self._match_end_processed:
            return
        self._match_end_processed = True
        self._reset_pregame()
        self._pending_requeue = False
        self._requeue_attempts = 0
        self._next_requeue_at = now
        self._requeue_notice = None
        self._auto_queueing_until = 0.0
        queue_hint = self._last_queue_id or "unknown queue"
        if settings["auto_requeue"]:
            self._pending_requeue = True
            self._log_status(f"Match ended - auto-requeue enabled ({queue_hint})")
        else:
            self._log_status("Match ended - auto-requeue disabled; staying in lobby")

    def _emit_passive_activity(self, settings, presence=None, now=None):
        label = "POST-GAME" if self._effective_state == "POSTGAME" else "LOBBY"
        if presence is not None and now is not None and self._is_queueing(presence, now):
            self._emit_activity(
                "IN QUEUE", self._queue_label(presence.queue_id or self._last_queue_id)
            )
            return
        if self._pending_requeue:
            if settings["auto_requeue"]:
                detail = (
                    "RETRYING REQUEUE"
                    if self._requeue_attempts > 0
                    else "AUTO-REQUEUE ARMED"
                )
            else:
                detail = "AUTO-REQUEUE OFF"
        elif self._requeue_notice:
            detail = self._requeue_notice
        elif self._match_end_processed and self._had_match:
            detail = (
                "WAITING FOR MATCH"
                if settings["auto_requeue"]
                else "AUTO-REQUEUE OFF"
            )
        else:
            detail = "WAITING FOR MATCH"
        self._emit_activity(label, detail)

    # ── auto-requeue ──
    def _process_requeue(self, now, settings):
        if not self._pending_requeue:
            return
        if not settings["auto_requeue"]:
            self._pending_requeue = False
            self._requeue_attempts = 0
            self._log_status("Auto-requeue disabled - staying in lobby")
            self._emit_passive_activity(settings, now=now)
            return
        if self._effective_state not in ("MENUS", "POSTGAME"):
            if self._effective_state in ("PREGAME", "INGAME", "QUEUEING"):
                self._pending_requeue = False
            return
        if now < self._next_requeue_at:
            return

        try:
            queue_id = self._attempt_requeue()
        except RequeueError as exc:
            self._handle_requeue_failure(
                str(exc), now, settings, permanent=exc.permanent, short=exc.short
            )
            return
        except RiotUnavailable as exc:
            self._handle_requeue_failure(
                str(exc), now, settings, permanent=False, short=None
            )
            return
        except RiotRequestError as exc:
            permanent = not (
                exc.transient or self._effective_state == "POSTGAME"
            )
            self._handle_requeue_failure(
                str(exc), now, settings, permanent=permanent, short=None
            )
            return
        except RiotError as exc:
            self._handle_requeue_failure(
                str(exc), now, settings, permanent=False, short=None
            )
            return

        self._pending_requeue = False
        self._requeue_attempts = 0
        self._requeue_notice = None
        self._auto_queueing_until = now + AUTO_QUEUEING_GRACE_SECONDS
        self._last_queue_id = queue_id
        self._action_log("AUTO-REQUEUE", queue_id)
        self._emit_activity("IN QUEUE", self._queue_label(queue_id))

    def _attempt_requeue(self):
        try:
            party = self._client.get_party()
        except RiotRequestError as exc:
            if exc.status == 404:
                raise RequeueError(
                    "No active party was found for this account.",
                    permanent=True,
                    short="NO PARTY FOUND",
                ) from exc
            raise
        if party is None:
            raise RequeueError(
                "No active party was found for this account.",
                permanent=True,
                short="NO PARTY FOUND",
            )
        if not party.is_owner:
            raise RequeueError(
                "Only the party leader can requeue. Queue manually or become party leader.",
                permanent=True,
                short="SKIPPED - NOT PARTY LEADER",
            )
        if party.state in QUEUE_STATES:
            return party.queue_id or self._last_queue_id or "matchmaking"
        if party.state == "LEAVING_MATCHMAKING":
            raise RequeueError("Party is still leaving matchmaking.", permanent=False)
        if party.state != "DEFAULT":
            raise RequeueError(
                f"Party is not in a queueable state ({party.state or 'UNKNOWN'}).",
                permanent=True,
                short="REQUEUE FAILED - SEE LOG",
            )
        if party.member_count > 1 and not party.members_ready:
            raise RequeueError(
                "Not all party members are ready in the lobby.",
                permanent=True,
                short="SKIPPED - PARTY NOT READY",
            )
        queue_id = self._last_queue_id or party.queue_id
        if not queue_id:
            raise RequeueError(
                "No previous queue mode was found for this party.",
                permanent=True,
                short="REQUEUE FAILED - SEE LOG",
            )
        if party.eligible_queues and queue_id not in party.eligible_queues:
            raise RequeueError(
                f"Queue '{queue_id}' is not available for this party "
                f"(eligible: {', '.join(party.eligible_queues)}).",
                permanent=True,
                short="QUEUE NOT AVAILABLE",
            )
        if party.queue_id != queue_id:
            self._client.set_party_queue(party.id, queue_id)
        self._client.join_queue(party.id)
        return queue_id

    def _handle_requeue_failure(self, message, now, settings, permanent, short):
        self._requeue_attempts += 1

        if self._effective_state == "POSTGAME":
            if self._requeue_attempts == 1:
                self._log_status(
                    f"Auto-requeue attempt on post-game screen failed: {message}"
                )
            if self._requeue_attempts >= POSTGAME_REQUEUE_MAX_ATTEMPTS:
                self._log_status(
                    f"Auto-requeue failed while on post-game screen: {message}"
                )
                self._pending_requeue = False
                self._requeue_attempts = 0
                self._requeue_notice = short or "REQUEUE FAILED - SEE LOG"
                self._emit_passive_activity(settings, now=now)
                return
            self._next_requeue_at = now + POSTGAME_REQUEUE_RETRY_SECONDS
            self._emit_passive_activity(settings, now=now)
            return

        if permanent:
            self._log_status(f"Auto-requeue skipped/failed: {message}")
            self._pending_requeue = False
            self._requeue_attempts = 0
            self._requeue_notice = short or "REQUEUE FAILED - SEE LOG"
            self._emit_passive_activity(settings, now=now)
            return

        if self._requeue_attempts >= REQUEUE_MAX_ATTEMPTS:
            self._log_status(
                f"Auto-requeue failed after {self._requeue_attempts} attempts: {message}"
            )
            self._pending_requeue = False
            self._requeue_attempts = 0
            self._requeue_notice = short or "REQUEUE FAILED - SEE LOG"
            self._emit_passive_activity(settings, now=now)
            return

        if self._requeue_attempts == 1:
            self._log_status(f"Auto-requeue attempt failed, retrying: {message}")
        delay = REQUEUE_RETRY_DELAYS[
            min(self._requeue_attempts - 1, len(REQUEUE_RETRY_DELAYS) - 1)
        ]
        self._next_requeue_at = now + delay
        self._emit_passive_activity(settings, now=now)

    # ── offline handling ──
    def _enter_offline(self, component, message, now, valorant_missing=False):
        had_pending = self._pending_requeue
        if had_pending:
            self._log_status("Connection lost - auto-requeue canceled")
        self._reset_pregame()
        self._begin_new_match_cycle()
        self._effective_state = "OFFLINE"
        self._focus_paused = False
        log_key = f"{component}:{message}"
        if log_key != self._offline_log_key:
            self._offline_log_key = log_key
            if valorant_missing:
                self._log_status("VALORANT not running - waiting for game")
            else:
                self._log_status(f"{component} unavailable: {message}")
        if valorant_missing:
            self._emit_activity("WAITING FOR VALORANT", "LAUNCH THE GAME")
        else:
            self._emit_activity("WAITING FOR RIOT CLIENT", "OPEN RIOT CLIENT")

    # ── anti-AFK movement ──
    def _movement_allowed(self):
        return self._effective_state == "INGAME" and self._core_live_ok

    def _kb_press(self, key):
        if self._keyboard is None:
            raise RuntimeError("the 'keyboard' package is not available")
        self._keyboard.press(key)

    def _kb_release(self, key):
        if self._keyboard is None:
            raise RuntimeError("the 'keyboard' package is not available")
        self._keyboard.release(key)

    def _note_movement_error(self, exc):
        if self._movement_error_detail is None:
            self._movement_error_detail = "ANTI-AFK INPUT ERROR"
            self._log_status(f"Anti-AFK keyboard input failed: {exc!r}")
        if self._effective_state == "INGAME" and self._core_live_ok:
            self._emit_activity("IN-GAME", self._movement_error_detail)

    def _release_held_key(self):
        key = self._held_key
        self._held_key = None
        self._held_release_at = 0.0
        if key is None:
            return
        try:
            self._kb_release(key)
        except Exception as exc:
            self._note_movement_error(exc)

    def _game_focused(self):
        try:
            return bool(self._focus_checker())
        except Exception:
            return True

    def _movement_tick(self, now):
        live = self._movement_allowed()
        self._focus_paused = live and not self._game_focused()
        allowed = live and not self._focus_paused
        if live:
            self._emit_activity("IN-GAME", self._ingame_detail())

        if self._held_key is not None:
            if not allowed or now >= self._held_release_at:
                self._release_held_key()
                self._next_move_at = now + MOVE_PAUSE_SECONDS
            return
        if not allowed or now < self._next_move_at:
            return

        index = self._rng.randrange(len(MOVE_ACTIONS))
        action, key = MOVE_ACTIONS[index]
        try:
            self._kb_press(key)
        except Exception as exc:
            self._note_movement_error(exc)
            self._next_move_at = now + MOVE_HOLD_SECONDS
            return

        self._held_key = key
        self._held_release_at = now + MOVE_HOLD_SECONDS
        action_index = self._action_count
        self._action_count += 1
        self._action_log(action, str(action_index))
        self._emit_js("on_action()")


# ── Module-level compatibility wrappers ──────────────────────────────────────
_default_bot = None


def _get_default_bot():
    global _default_bot
    if _default_bot is None:
        _default_bot = ValoGuardBot()
    return _default_bot


def set_window(window):
    _get_default_bot().set_window(window)


def run():
    _get_default_bot().run()


def stop():
    if _default_bot is not None:
        _default_bot.stop()


if __name__ == "__main__":
    _get_default_bot().run()
