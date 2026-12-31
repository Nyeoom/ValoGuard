# ValoGuard.py - Anti-AFK tool for VALORANT
# MIT License - Copyright (c) 2026 Qode
# See LICENSE file for full license text

from __future__ import annotations

import json
import math
import os
import random
import re
import sys
import threading
import time
from dataclasses import dataclass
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
    competitive_tier_name,
)
from settings import (
    MOVEMENT_RATE_DEFAULT,
    MOVEMENT_RATE_MAX,
    MOVEMENT_RATE_MIN,
    STOP_AT_RANK_TIER_DEFAULT,
    STOP_AT_RANK_TIER_MAX,
    STOP_AT_RANK_TIER_MIN,
    SettingsStore,
)


def default_log_dir():
    """Return a writable per-user log directory.

    Frozen builds are often launched with ``C:\\Windows\\System32`` as their
    working directory, so a relative ``log`` folder is not writable or is
    scattered between install locations.
    """
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if base:
        return os.path.join(base, "ValoGuard", "logs")
    return os.path.join(os.path.expanduser("~"), ".config", "valoguard", "logs")


def default_game_log_path():
    """Return the default VALORANT ShooterGame.log path, if available."""
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return None
    return os.path.join(local, "VALORANT", "Saved", "Logs", "ShooterGame.log")


LOG_DIR = default_log_dir()
LOG_FILE = os.path.join(LOG_DIR, "log.txt")
RUN_SECONDS = 4800  # 80 minutes
MOVE_HOLD_SECONDS = 2.0
MOVE_PAUSE_SECONDS = 6.0
MOVE_PAUSE_JITTER_STEPS = 4  # pause = 6..10 seconds at 100% movement rate
MOVE_ERROR_RETRY_SECONDS = 2.0
MOVE_FOCUS_RETRY_SECONDS = 2.0
MOVE_SHOT_INTERVAL_SECONDS = 0.12
MOVE_TAP_HOLD_SECONDS = 0.08
# Relative mouse counts used to turn the camera before each movement burst so
# the character never keeps walking into the same wall or spawn barrier. The
# bands mix small adjustments with wider turns to cover more of the room.
MOVE_TURN_BANDS = (
    (250, 700),
    (600, 1400),
    (1200, 2600),
)
LISTENER_LOOP_DELAY = 0.2

STATE_POLL_INTERVAL = 1.0
OFFLINE_RETRY_SECONDS = 3.0

CORE_NOT_FOUND_CONFIRM = 2
PREGAME_MAX_LOCK_ATTEMPTS = 20
LOCK_CANDIDATES_PER_POLL = 3

POSTGAME_REQUEUE_RETRY_SECONDS = 6.0
REQUEUE_RETRY_DELAYS = (2.0, 5.0, 10.0, 15.0)
# HTTP statuses that can clear up on their own right after a match/post-game
# transition and are therefore retried (with backoff) instead of skipped.
REQUEUE_RETRYABLE_STATUSES = frozenset({403, 408, 409, 423, 425, 429})
REQUEUE_MAX_ATTEMPTS = len(REQUEUE_RETRY_DELAYS)
AUTO_QUEUEING_GRACE_SECONDS = 15.0
RANK_RETRY_SECONDS = 6.0
RANK_MAX_FAILURES = 3

GAME_PROCESS_NAME = "valorant-win64-shipping.exe"
GAME_WINDOW_TITLE = "VALORANT"

# Round-5 surrender: 0-based log round index '3' ends round 4 (round 5 starts)
# and index '11' ends round 12 (the second half starts at round 13).
SURRENDER_FIRST_ROUND = 5
SURRENDER_SECOND_HALF_ROUND = 13
SURRENDER_SEND_DELAY_SECONDS = 3.0
SURRENDER_COMMAND = "/ff"
SURRENDER_VOTE_KEY = "f5"

ROUND_ENDED_RE = re.compile(r"OnRoundEnded for round '(\d+)'")
VOTE_REQUEST_RE = re.compile(r"Requesting new vote ([A-Za-z0-9_]+)")
VOTE_BINDINGS_RE = re.compile(r"Setting vote input bindings enabled to ([01])")

@dataclass(frozen=True)
class MoveAction:
    """One anti-AFK burst: keys held for the burst plus optional jump/shots."""

    name: str
    keys: tuple[str, ...]
    tap: str | None = None
    shots: int = 0

    @property
    def direction(self):
        held = set(self.keys)
        if "w" in held:
            return "forward"
        if "s" in held:
            return "backwards"
        if "a" in held:
            return "left"
        return "right"


# Every burst moves (so it never wastes time jumping in place), and the deck
# mixes strafes, diagonals, jumps and shooting so the character keeps changing
# direction instead of walking into the same wall.
MOVE_ACTIONS = (
    MoveAction("FORWARD", ("w",)),
    MoveAction("FORWARD + LEFT", ("w", "a")),
    MoveAction("FORWARD + RIGHT", ("w", "d")),
    MoveAction("BACKWARDS", ("s",)),
    MoveAction("BACKWARDS + LEFT", ("s", "a")),
    MoveAction("BACKWARDS + RIGHT", ("s", "d")),
    MoveAction("STRAFE LEFT", ("a",)),
    MoveAction("STRAFE RIGHT", ("d",)),
    MoveAction("JUMP FORWARD", ("w",), tap="space"),
    MoveAction("JUMP BACKWARDS", ("s",), tap="space"),
    MoveAction("JUMP LEFT", ("a",), tap="space"),
    MoveAction("JUMP RIGHT", ("d",), tap="space"),
    MoveAction("SHOOT FORWARD", ("w",), shots=3),
    MoveAction("SHOOT BACKWARDS", ("s",), shots=2),
    MoveAction("SHOOT LEFT", ("a",), shots=3),
    MoveAction("SHOOT RIGHT", ("d",), shots=3),
    MoveAction("JUMP SHOT FORWARD", ("w",), tap="space", shots=2),
    MoveAction("JUMP SHOT LEFT", ("a",), tap="space", shots=2),
    MoveAction("JUMP SHOT RIGHT", ("d",), tap="space", shots=2),
    MoveAction("JUMP SHOT BACKWARDS", ("s",), tap="space", shots=2),
    MoveAction("JUMP STRAFE LEFT", ("a",), tap="space"),
    MoveAction("JUMP BACKWARDS + LEFT", ("s", "a"), tap="space"),
    MoveAction("SHOOT FORWARD + LEFT", ("w", "a"), shots=3),
    MoveAction("JUMP STRAFE RIGHT", ("d",), tap="space"),
    MoveAction("SHOOT FORWARD + RIGHT", ("w", "d"), shots=3),
    MoveAction("JUMP BACKWARDS + RIGHT", ("s", "d"), tap="space"),
    MoveAction("RELOAD STRAFE LEFT", ("a",), tap="r"),
    MoveAction("SHOOT BACKWARDS + LEFT", ("s", "a"), shots=2),
    MoveAction("RELOAD BACKWARDS", ("s",), tap="r"),
    MoveAction("CROUCH WALK FORWARD", ("ctrl", "w")),
    MoveAction("SHOOT BACKWARDS + RIGHT", ("s", "d"), shots=2),
    MoveAction("CROUCH WALK BACKWARDS", ("ctrl", "s")),
)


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
def perform_movement(keys):
    if isinstance(keys, str):
        keys = (keys,)
    held = []
    try:
        for key in keys:
            keyboard.press(key)
            held.append(key)
        time.sleep(MOVE_HOLD_SECONDS)
    finally:
        for key in reversed(held):
            keyboard.release(key)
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
        action = MOVE_ACTIONS[index]
    except IndexError:
        return "ERROR: Index out of range"
    perform_movement(action.keys)
    return action.name


# ── Window focus delivery ────────────────────────────────────────────────────
class GameWindowFocus:
    """Activate the VALORANT window so OS-level key/mouse events reach it.

    Synthetic input is delivered to whichever window is in the foreground.
    Anti-AFK and surrender input must still reach VALORANT while the user is
    looking at another app, so the game window is focused before the input and
    the previously focused window is restored afterwards.
    """

    _FOCUS_WAIT_SECONDS = 0.25

    def __init__(
        self,
        process_name=GAME_PROCESS_NAME,
        window_title=GAME_WINDOW_TITLE,
    ):
        self._process_name = (process_name or "").lower()
        self._window_title = (window_title or "").upper()
        self._api = None
        self._hwnd = None
        self._enum_proc_type = None

    def _load(self):
        if self._api is not None:
            return self._api or None
        self._api = False
        if os.name != "nt":
            return None
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.IsWindow.argtypes = [wintypes.HWND]
            user32.IsWindow.restype = wintypes.BOOL
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.IsIconic.argtypes = [wintypes.HWND]
            user32.IsIconic.restype = wintypes.BOOL
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            user32.BringWindowToTop.argtypes = [wintypes.HWND]
            user32.BringWindowToTop.restype = wintypes.BOOL
            user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
            user32.GetWindowTextLengthW.restype = ctypes.c_int
            user32.GetWindowTextW.argtypes = [
                wintypes.HWND,
                wintypes.LPWSTR,
                ctypes.c_int,
            ]
            user32.GetWindowTextW.restype = ctypes.c_int
            user32.GetWindowThreadProcessId.argtypes = [
                wintypes.HWND,
                ctypes.POINTER(wintypes.DWORD),
            ]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.AttachThreadInput.argtypes = [
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.BOOL,
            ]
            user32.AttachThreadInput.restype = wintypes.BOOL
            self._enum_proc_type = ctypes.WINFUNCTYPE(
                wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
            )
            user32.EnumWindows.argtypes = [self._enum_proc_type, wintypes.LPARAM]
            user32.EnumWindows.restype = wintypes.BOOL
            kernel32.GetCurrentThreadId.restype = wintypes.DWORD
            kernel32.OpenProcess.argtypes = [
                wintypes.DWORD,
                wintypes.BOOL,
                wintypes.DWORD,
            ]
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
        except Exception:
            return None
        self._api = (user32, kernel32, wintypes, ctypes)
        return self._api

    def _window_process_name(self, pid):
        user32, kernel32, wintypes, ctypes = self._api
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return ""
        try:
            buffer = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buffer))
            if not kernel32.QueryFullProcessImageNameW(
                handle, 0, buffer, ctypes.byref(size)
            ):
                return ""
            return os.path.basename(buffer.value).lower()
        finally:
            kernel32.CloseHandle(handle)

    def _find_window(self):
        user32, _kernel32, wintypes, ctypes = self._api
        matches = []

        def callback(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value:
                return True
            if self._window_process_name(pid.value) != self._process_name:
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            title = ""
            if length > 0:
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                title = buffer.value
            priority = 0 if title.upper() == self._window_title else 1
            matches.append((priority, int(hwnd)))
            return True

        callback_ref = self._enum_proc_type(callback)
        user32.EnumWindows(callback_ref, 0)
        if not matches:
            return None
        matches.sort(key=lambda item: item[0])
        return matches[0][1]

    def find_game_window(self):
        api = self._load()
        if not api:
            return None
        user32 = api[0]
        try:
            if self._hwnd and user32.IsWindow(self._hwnd):
                return self._hwnd
            self._hwnd = self._find_window()
            return self._hwnd
        except Exception:
            return None

    def foreground_window(self):
        api = self._load()
        if not api:
            return None
        try:
            return int(api[0].GetForegroundWindow() or 0) or None
        except Exception:
            return None

    def _foreground_is(self, hwnd):
        user32 = self._api[0]
        return int(user32.GetForegroundWindow() or 0) == int(hwnd)

    def _wait_for_foreground(self, hwnd):
        deadline = time.monotonic() + self._FOCUS_WAIT_SECONDS
        while True:
            if self._foreground_is(hwnd):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.015)

    def _activate_window(self, hwnd):
        """Try to make ``hwnd`` foreground, bypassing the foreground lock."""
        user32, kernel32, _wintypes, _ctypes = self._api
        if self._foreground_is(hwnd):
            return True
        user32.SetForegroundWindow(hwnd)
        if self._foreground_is(hwnd):
            return True

        # Windows can refuse SetForegroundWindow from a background process.
        # Attaching to the current foreground thread lifts that restriction.
        previous = user32.GetForegroundWindow()
        current_tid = kernel32.GetCurrentThreadId()
        target_tid = user32.GetWindowThreadProcessId(hwnd, None)
        previous_tid = (
            user32.GetWindowThreadProcessId(previous, None) if previous else 0
        )
        attached = []
        for tid in (previous_tid, target_tid):
            if tid and tid != current_tid and tid not in attached:
                if user32.AttachThreadInput(current_tid, tid, True):
                    attached.append(tid)
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            for tid in attached:
                user32.AttachThreadInput(current_tid, tid, False)
        return self._foreground_is(hwnd)

    def focus_window(self, hwnd):
        api = self._load()
        if not api:
            return False
        user32 = api[0]
        try:
            if not user32.IsWindow(hwnd):
                return False
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            if self._foreground_is(hwnd):
                return True
            if self._activate_window(hwnd):
                return True
            return self._wait_for_foreground(hwnd)
        except Exception:
            return False

    def restore_window(self, hwnd):
        api = self._load()
        if not api or not hwnd:
            return False
        user32 = api[0]
        try:
            if not user32.IsWindow(hwnd) or self._foreground_is(hwnd):
                return False
            if user32.IsIconic(hwnd):
                return False
            if self._activate_window(hwnd):
                return True
            return self._wait_for_foreground(hwnd)
        except Exception:
            return False


class MouseController:
    """Send relative mouse motion and clicks to the foreground window."""

    _MOUSEEVENTF_MOVE = 0x0001
    _MOUSEEVENTF_LEFTDOWN = 0x0002
    _MOUSEEVENTF_LEFTUP = 0x0004
    _MOUSEEVENTF_RIGHTDOWN = 0x0008
    _MOUSEEVENTF_RIGHTUP = 0x0010
    _BUTTON_FLAGS = {
        "left": (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP),
        "right": (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP),
    }

    def __init__(self):
        self._loaded = False
        self._mouse_event = None

    def _load(self):
        if self._loaded:
            return self._mouse_event
        self._loaded = True
        if os.name != "nt":
            return None
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.mouse_event.argtypes = [
                wintypes.DWORD,
                wintypes.LONG,
                wintypes.LONG,
                wintypes.DWORD,
                ctypes.c_void_p,
            ]
            user32.mouse_event.restype = None
            self._mouse_event = user32.mouse_event
        except Exception:
            self._mouse_event = None
        return self._mouse_event

    def move_relative(self, dx, dy):
        mouse_event = self._load()
        if mouse_event is None:
            return False
        try:
            mouse_event(self._MOUSEEVENTF_MOVE, int(dx), int(dy), 0, None)
            return True
        except Exception:
            return False

    def click(self, button="left"):
        mouse_event = self._load()
        if mouse_event is None:
            return False
        flags = self._BUTTON_FLAGS.get(button)
        if flags is None:
            return False
        try:
            mouse_event(flags[0], 0, 0, 0, None)
            mouse_event(flags[1], 0, 0, 0, None)
            return True
        except Exception:
            return False


_UNSET = object()


# ── Bot ──────────────────────────────────────────────────────────────────────
class ValoGuardBot:
    """Anti-AFK, auto-requeue, round-5 surrender and agent-locking state machine.

    Movement is only sent while a live match is confirmed (presence ``INGAME``
    plus Riot's core-game endpoint; transient core-game API errors keep the
    live state once confirmed). Each anti-AFK burst turns the camera by a
    varied random amount, holds a movement combo for ``MOVE_HOLD_SECONDS``
    (sometimes with a jump and/or a short burst of shots), then pauses for a
    jittered 6-10 seconds at the default 100% movement rate. Actions are drawn
    from a shuffled deck with anti-repeat rules over the last action and
    recent travel direction so the character keeps varying its movement.
    When VALORANT is in the background it stays focused for the entire burst
    (pressing and releasing a key while unfocused does not move the
    character), and the previously focused window is restored when the keys
    are released. This keeps movement real enough to satisfy AFK detection
    without blocking the user's other apps.
    """

    def __init__(
        self,
        settings=None,
        client_factory=None,
        keyboard_module=_UNSET,
        window=None,
        log_dir=None,
        clock=None,
        sleeper=None,
        rng=None,
        focus_helper=_UNSET,
        game_log_path=_UNSET,
        mouse=_UNSET,
    ):
        self.settings = settings if settings is not None else SettingsStore()
        self._client_factory = client_factory or RiotClient
        self._keyboard = (
            keyboard if keyboard_module is _UNSET else keyboard_module
        )
        self._window = window
        self._log_dir = log_dir if log_dir is not None else LOG_DIR
        self._clock = clock or time.monotonic
        self._sleeper = sleeper or time.sleep
        self._rng = rng or random.Random()
        self._focus_helper = (
            GameWindowFocus() if focus_helper is _UNSET else focus_helper
        )
        self._mouse = MouseController() if mouse is _UNSET else mouse
        self._game_log_path = (
            default_game_log_path() if game_log_path is _UNSET else game_log_path
        )

        self.running = False
        self._client = None
        self._thread = None
        self._thread_lock = threading.Lock()
        self._input_lock = threading.RLock()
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
        self._release_held_keys()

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
            self._release_held_keys()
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
            self._release_held_keys()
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
        self._activation_auto_queue = True
        self._auto_queueing_until = 0.0
        self._last_queue_id = None
        self._rank_checked_for_match = False
        self._rank_check_failures = 0
        self._rank_notice = None
        self._stopped_at_rank = False
        self._last_rank_tier = None
        self._last_rank_name = None

        self._core_seen = False
        self._core_not_found = 0
        self._core_live_ok = False
        self._core_probe_retrying = False

        self._pregame_done_match_id = None
        self._pregame_locked_name = None
        self._pregame_failed = False
        self._pregame_attempts = 0
        self._pregame_waiting_for_agent = False

        self._held_keys = []
        self._focus_token = None
        self._held_release_at = 0.0
        self._next_move_at = 0.0
        self._pause_started_at = 0.0
        self._pause_raw_seconds = 0.0
        self._pause_rate = float(MOVEMENT_RATE_DEFAULT)
        self._action_count = 0
        self._movement_error_detail = None
        self._focus_warning_logged = False
        self._reset_movement_pattern()

        self._game_log_identity = None
        self._game_log_offset = 0
        self._game_log_partial = ""
        self._reset_surrender_state()

        self._last_activity = None
        self._offline_log_key = None
        self._unexpected_error_logged = None
        self._next_poll_at = 0.0

    def _reset_surrender_state(self):
        """Reset per-match surrender tracking (log offset is kept)."""
        self._surrender_round_index = None
        self._surrender_match_ended = False
        self._surrender_round5_requested = False
        self._surrender_next_half_requested = False
        self._surrender_command_due_at = None
        self._surrender_vote_offer = False
        self._surrender_vote_active = False

    def _prepare_run(self):
        self._reset_runtime_state()
        self._client = self._client_factory()
        self._init_game_log_watch()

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
        self._surrender_tick(now)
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

        self._reconsider_rank_stop(now, settings)
        self._maybe_start_activation_queue(now, settings, presence)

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
        self._rank_checked_for_match = False
        self._rank_check_failures = 0
        self._rank_notice = None
        self._stopped_at_rank = False
        self._last_rank_tier = None
        self._last_rank_name = None
        self._reset_surrender_state()
        self._reset_core_tracking()
        self._reset_movement_pattern()

    def _reset_movement_pattern(self):
        self._action_deck = []
        self._last_action = None
        self._recent_directions = []
        self._recent_turn_signs = []

    def _reset_core_tracking(self):
        self._core_seen = False
        self._core_not_found = 0
        self._core_live_ok = False
        self._core_probe_retrying = False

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
            elif self._lock_random_agent(settings):
                lock_text = "auto-lock: random"
            elif settings.get("preferred_agent_id"):
                target_name = self._client.agent_name(settings["preferred_agent_id"])
                lock_text = f"auto-lock: {target_name}"
            else:
                lock_text = "auto-lock: random"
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

        self._attempt_pregame_lock(
            info,
            preferred_agent_id=(
                None
                if self._lock_random_agent(settings)
                else settings.get("preferred_agent_id")
            ),
        )

    @staticmethod
    def _lock_random_agent(settings):
        """Return True when agent lock should ignore any saved target."""
        if not settings.get("preferred_agent_id"):
            return True
        return bool(settings.get("lock_random_agent", True))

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
        if self._core_probe_retrying:
            return "ANTI-AFK ACTIVE - API RETRYING"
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
            self._core_probe_retrying = False
            self._pending_requeue = False
            self._last_queue_id = presence.queue_id or self._last_queue_id
            self._had_match = True
            if not self._match_start_logged:
                self._match_start_logged = True
                self._log_status("Match started - anti-AFK active")
            self._emit_activity("IN-GAME", self._ingame_detail())
            return

        if probe_error is None and not core_match_id:
            self._core_probe_retrying = False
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

        # Core-game probe failed (network/API error).
        if previous == "INGAME" and self._core_live_ok:
            # Presence still reports an active match. Do not stop anti-AFK for
            # a transient Riot API failure: a long API outage while the game
            # is running would otherwise turn directly into an AFK penalty.
            self._core_probe_retrying = True
            self._effective_state = "INGAME"
            self._emit_activity("IN-GAME", self._ingame_detail())
            return

        # Not confirmed live (loading, post-game, or already paused while a
        # 404 is being confirmed): keep keys off until the API recovers.
        self._core_live_ok = False
        self._core_probe_retrying = False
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
            self._rank_notice = None
            self._stopped_at_rank = False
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
        self._rank_checked_for_match = False
        self._rank_check_failures = 0
        self._rank_notice = None
        self._stopped_at_rank = False
        self._last_rank_tier = None
        self._last_rank_name = None
        queue_hint = self._last_queue_id or "unknown queue"
        if settings["auto_requeue"]:
            self._pending_requeue = True
            stop_enabled, target_tier = self._stop_at_rank_config(settings)
            if stop_enabled:
                self._log_status(
                    f"Match ended - auto-requeue enabled ({queue_hint}); "
                    f"stop at {competitive_tier_name(target_tier)} or below"
                )
            else:
                self._log_status(
                    f"Match ended - auto-requeue enabled ({queue_hint})"
                )
        else:
            self._log_status("Match ended - auto-requeue disabled; staying in lobby")

    def _emit_passive_activity(self, settings, presence=None, now=None):
        label = "POST-GAME" if self._effective_state == "POSTGAME" else "LOBBY"
        if presence is not None and now is not None and self._is_queueing(presence, now):
            self._emit_activity(
                "IN QUEUE", self._queue_label(presence.queue_id or self._last_queue_id)
            )
            return
        if self._rank_notice:
            detail = self._rank_notice
        elif self._pending_requeue:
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
    @staticmethod
    def _stop_at_rank_config(settings):
        """Return ``(enabled, target_tier)`` with the tier clamped to range."""
        enabled = bool(settings.get("stop_at_rank", False))
        raw = settings.get("stop_at_rank_tier", STOP_AT_RANK_TIER_DEFAULT)
        if isinstance(raw, bool) or not isinstance(raw, int):
            raw = STOP_AT_RANK_TIER_DEFAULT
        target = min(STOP_AT_RANK_TIER_MAX, max(STOP_AT_RANK_TIER_MIN, raw))
        return enabled, target

    def _maybe_start_activation_queue(self, now, settings, presence=None):
        """Start queueing from the lobby when ACTIVATE is clicked.

        Auto-requeue normally waits for a match to end. When the setting is
        already on at activation, joining immediately from the lobby should
        also work (respecting the same rank stop, party and retry rules).
        """
        if not self._activation_auto_queue:
            return
        if not settings["auto_requeue"]:
            self._activation_auto_queue = False
            return
        state = self._effective_state
        if state in ("PREGAME", "INGAME", "QUEUEING"):
            self._activation_auto_queue = False
            return
        if state not in ("MENUS", "POSTGAME"):
            # Keep the request while offline/starting so opening VALORANT
            # after clicking ACTIVATE still starts the queue.
            return
        self._activation_auto_queue = False
        if self._pending_requeue:
            return
        queue_id = getattr(presence, "queue_id", None)
        if queue_id:
            self._last_queue_id = queue_id
        self._pending_requeue = True
        self._requeue_attempts = 0
        self._next_requeue_at = now
        self._requeue_notice = None
        self._log_status("Auto-requeue enabled on activation - starting queue")

    def _stop_requeue_for_rank(self, rank_name, target_tier, settings, now):
        target_name = competitive_tier_name(target_tier)
        self._pending_requeue = False
        self._requeue_attempts = 0
        self._rank_notice = None
        self._stopped_at_rank = True
        self._requeue_notice = f"STOPPED AT {rank_name.upper()}"
        self._log_status(
            f"Auto-requeue stopped: rank {rank_name} is at or below "
            f"target {target_name}"
        )
        self._action_log("STOP AT RANK", f"{rank_name} <= {target_name}")
        self._emit_passive_activity(settings, now=now)

    def _reconsider_rank_stop(self, now, settings):
        """React to live setting changes while auto-requeue is rank-stopped.

        Lowering the target below the current rank (or disabling the stop)
        resumes auto-requeueing without waiting for another match. Disabling
        auto-requeue clears the stop notice; re-enabling it later evaluates
        the rank again at the next match end.
        """
        if not self._stopped_at_rank:
            return
        if self._effective_state not in ("MENUS", "POSTGAME"):
            return
        if not settings["auto_requeue"]:
            self._stopped_at_rank = False
            self._requeue_notice = None
            self._rank_notice = None
            self._emit_passive_activity(settings, now=now)
            return
        enabled, target_tier = self._stop_at_rank_config(settings)
        tier = self._last_rank_tier
        still_stopped = (
            enabled
            and isinstance(tier, int)
            and not isinstance(tier, bool)
            and 3 <= tier <= target_tier
        )
        if still_stopped:
            return
        self._stopped_at_rank = False
        self._pending_requeue = True
        self._requeue_attempts = 0
        self._next_requeue_at = now
        self._requeue_notice = None
        self._rank_notice = None
        self._log_status("Rank stop no longer applies - auto-requeue resumed")
        self._action_log("AUTO-REQUEUE", "rank stop lifted")
        self._emit_passive_activity(settings, now=now)

    def _handle_rank_check_failure(self, message, now, settings):
        self._rank_check_failures += 1
        if self._rank_check_failures == 1:
            self._log_status(f"Rank check failed, requeue paused: {message}")
        if self._rank_check_failures >= RANK_MAX_FAILURES:
            self._log_status(
                f"Rank check unavailable ({self._rank_check_failures} attempts) "
                "- queueing without rank check"
            )
            self._rank_notice = None
            self._next_requeue_at = now
            return True
        self._next_requeue_at = now + RANK_RETRY_SECONDS
        self._rank_notice = "RANK CHECK FAILED - RETRYING"
        self._emit_passive_activity(settings, now=now)
        return False

    def _rank_allows_requeue(self, now, settings):
        """Apply the stop-at-rank gate before joining a queue.

        Returns True when auto-requeue may proceed. When the current act's
        competitive tier is at or below the configured target, the pending
        requeue is cancelled and a STOPPED AT <RANK> notice is shown instead.
        """
        enabled, target_tier = self._stop_at_rank_config(settings)
        if not enabled:
            self._rank_notice = None
            return True

        if self._rank_checked_for_match:
            tier = self._last_rank_tier
            if (
                isinstance(tier, int)
                and not isinstance(tier, bool)
                and tier >= 3
                and tier <= target_tier
            ):
                self._stop_requeue_for_rank(
                    self._last_rank_name or competitive_tier_name(tier),
                    target_tier,
                    settings,
                    now,
                )
                return False
            return True

        try:
            mmr = self._client.get_mmr()
        except RiotError as exc:
            return self._handle_rank_check_failure(str(exc), now, settings)
        except Exception as exc:
            return self._handle_rank_check_failure(
                f"Unexpected error: {exc!r}", now, settings
            )

        if mmr is None or not getattr(mmr, "known", False):
            return self._handle_rank_check_failure(
                "Competitive rank could not be determined for the current act.",
                now,
                settings,
            )

        self._rank_checked_for_match = True
        self._rank_check_failures = 0
        self._rank_notice = None
        self._last_rank_tier = mmr.tier if mmr.is_ranked else 0
        self._last_rank_name = mmr.tier_name
        target_name = competitive_tier_name(target_tier)
        if mmr.is_ranked:
            self._log_status(
                f"Competitive rank: {mmr.label} "
                f"(stop target: {target_name} or below)"
            )
            if mmr.tier <= target_tier:
                self._stop_requeue_for_rank(
                    mmr.tier_name, target_tier, settings, now
                )
                return False
        else:
            self._log_status(
                f"Competitive rank: Unranked "
                f"(stop target: {target_name} or below)"
            )
        return True

    def _process_requeue(self, now, settings):
        if not self._pending_requeue:
            return
        if not settings["auto_requeue"]:
            self._pending_requeue = False
            self._requeue_attempts = 0
            self._rank_notice = None
            self._log_status("Auto-requeue disabled - staying in lobby")
            self._emit_passive_activity(settings, now=now)
            return
        if self._effective_state not in ("MENUS", "POSTGAME"):
            if self._effective_state in ("PREGAME", "INGAME", "QUEUEING"):
                self._pending_requeue = False
                self._rank_notice = None
            return
        if now < self._next_requeue_at:
            if not self._rank_notice:
                return
            enabled, _target = self._stop_at_rank_config(settings)
            if enabled:
                return
            # Stop-at-rank was turned off while a failed rank lookup was
            # backing off; resume the requeue immediately.
            self._rank_notice = None
            self._next_requeue_at = now
        if not self._rank_allows_requeue(now, settings):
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
                exc.transient
                or self._effective_state == "POSTGAME"
                or exc.status in REQUEUE_RETRYABLE_STATUSES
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
        self._rank_notice = None
        self._stopped_at_rank = False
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
            if permanent:
                # A definitive answer (no party, not party leader, queue not
                # available, ...) will not change while sitting on post-game.
                self._log_status(f"Auto-requeue skipped/failed: {message}")
                self._pending_requeue = False
                self._requeue_attempts = 0
                self._requeue_notice = short or "REQUEUE FAILED - SEE LOG"
                self._emit_passive_activity(settings, now=now)
                return
            if self._requeue_attempts == 1:
                self._log_status(
                    f"Auto-requeue attempt on post-game screen failed: {message}"
                )
            # The post-game screen can stay up for as long as the player wants
            # (or until the party API accepts a queue join again). Keep the
            # requeue armed and retry until the lobby is reached or the
            # setting is turned off.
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

    # ── round-5 surrender (ShooterGame.log watcher) ──
    def _init_game_log_watch(self):
        """Start tailing ShooterGame.log at its current end.

        Existing content belongs to earlier games or matches and must not
        trigger a surrender request in the next match.
        """
        self._game_log_identity = None
        self._game_log_offset = 0
        self._game_log_partial = ""
        path = self._game_log_path
        if not path:
            return
        try:
            stat = os.stat(path)
        except OSError:
            return
        self._game_log_identity = self._log_file_identity(stat)
        self._game_log_offset = stat.st_size

    @staticmethod
    def _log_file_identity(stat):
        return (stat.st_dev, stat.st_ino, stat.st_ctime_ns)

    def _read_game_log_lines(self):
        """Return complete new ShooterGame.log lines since the last call."""
        path = self._game_log_path
        if not path:
            return []
        try:
            stat = os.stat(path)
        except OSError:
            return []
        identity = self._log_file_identity(stat)
        if self._game_log_identity is None:
            # The game created its log after the bot started; all of it is new.
            self._game_log_identity = identity
            self._game_log_offset = 0
            self._game_log_partial = ""
            self._reset_surrender_state()
        elif (
            identity != self._game_log_identity
            or stat.st_size < self._game_log_offset
        ):
            # The log rotated or was truncated (new game session).
            self._game_log_identity = identity
            self._game_log_offset = 0
            self._game_log_partial = ""
            self._reset_surrender_state()
        if stat.st_size <= self._game_log_offset:
            return []
        try:
            with open(path, "rb") as handle:
                handle.seek(self._game_log_offset)
                chunk = handle.read(stat.st_size - self._game_log_offset)
        except OSError:
            return []
        if not chunk:
            return []
        self._game_log_offset += len(chunk)
        text = self._game_log_partial + chunk.decode("utf-8", errors="replace")
        lines = text.split("\n")
        self._game_log_partial = lines.pop()
        return [line.rstrip("\r") for line in lines if line.strip()]

    def _surrender_tick(self, now):
        for line in self._read_game_log_lines():
            try:
                self._handle_game_log_line(line, now)
            except Exception as exc:
                self._log_unexpected_error(exc)
        due = self._surrender_command_due_at
        if due is None or now < due:
            return
        self._surrender_command_due_at = None
        settings = self.settings.snapshot()
        if (
            not settings.get("auto_surrender")
            or not self._movement_allowed()
            or self._surrender_match_ended
        ):
            return
        self._request_surrender(now)

    def _handle_game_log_line(self, line, now):
        if "Match Ended: Completion State:" in line:
            self._surrender_match_ended = True
            self._surrender_command_due_at = None
            self._surrender_vote_offer = False
            self._surrender_vote_active = False
            state = line.rsplit("Match Ended: Completion State:", 1)[1].strip()
            self._log_status(f"VALORANT match ended in game log ({state})")
            return

        match = ROUND_ENDED_RE.search(line)
        if match:
            self._handle_round_ended(int(match.group(1)), now)
            return

        match = VOTE_REQUEST_RE.search(line)
        if match:
            vote_type = match.group(1)
            if vote_type.lower().startswith("surrender"):
                self._surrender_vote_offer = True
            else:
                # Another vote prompt (for example overtime CONTINUE) is not
                # a surrender vote and must never trigger an automatic F5.
                self._surrender_vote_offer = False
            return

        match = VOTE_BINDINGS_RE.search(line)
        if match:
            if match.group(1) == "1":
                offered = self._surrender_vote_offer
                self._surrender_vote_offer = False
                self._surrender_vote_active = offered
                if offered:
                    self._auto_vote_surrender(now)
            else:
                self._surrender_vote_offer = False
                self._surrender_vote_active = False

    def _handle_round_ended(self, index, now):
        if index == 0:
            # Round 1 ending is the authoritative start of every new match in
            # the log; clear any state left over from the previous match.
            self._reset_surrender_state()
            self._surrender_round_index = 0
            return
        if self._surrender_match_ended:
            return
        last = self._surrender_round_index
        if last is not None and index <= last:
            return  # stale or duplicate line from an earlier round
        self._surrender_round_index = index
        if not self._movement_allowed():
            return
        settings = self.settings.snapshot()
        if not settings.get("auto_surrender"):
            return
        if index == SURRENDER_FIRST_ROUND - 2:
            # '3' means round 4 ended, so round 5 is starting.
            if not self._surrender_round5_requested:
                self._surrender_round5_requested = True
                self._surrender_command_due_at = now + SURRENDER_SEND_DELAY_SECONDS
        elif index == SURRENDER_SECOND_HALF_ROUND - 2:
            # '11' means round 12 ended, so the second half (round 13) starts.
            if (
                self._surrender_round5_requested
                and not self._surrender_next_half_requested
            ):
                self._surrender_next_half_requested = True
                self._surrender_command_due_at = now + SURRENDER_SEND_DELAY_SECONDS

    def _request_surrender(self, now):
        self._yield_movement_input(now)
        try:
            sent = self._send_team_chat(SURRENDER_COMMAND)
        except Exception as exc:
            self._log_status(f"Surrender request failed: {exc!r}")
            return False
        if sent:
            self._log_status(f"Surrender request sent to team chat ({SURRENDER_COMMAND})")
            self._action_log("SURRENDER REQUEST", SURRENDER_COMMAND)
        else:
            self._log_status("Surrender request skipped - could not focus VALORANT")
        return sent

    def _auto_vote_surrender(self, now):
        settings = self.settings.snapshot()
        if not settings.get("auto_surrender"):
            return False
        if not self._movement_allowed() or self._surrender_match_ended:
            return False
        self._yield_movement_input(now)
        try:
            pressed = self._press_and_release(SURRENDER_VOTE_KEY)
        except Exception as exc:
            self._log_status(f"Surrender vote failed: {exc!r}")
            return False
        if pressed:
            self._log_status("Surrender vote prompt detected - pressed F5 (yes)")
            self._action_log("SURRENDER VOTE", "F5")
        else:
            self._log_status("Surrender vote skipped - could not focus VALORANT")
        return pressed

    # ── anti-AFK movement ──
    def _movement_allowed(self):
        return self._effective_state == "INGAME" and self._core_live_ok

    # ── input delivery (focuses VALORANT only while input is being sent) ──
    def _require_keyboard(self):
        if self._keyboard is None:
            raise RuntimeError("the 'keyboard' package is not available")
        return self._keyboard

    def _focus_game_window(self):
        """Focus VALORANT for synthetic input.

        Returns ``(token, proceed, game_found)``. The token is handed to
        :meth:`_restore_focus_window` afterwards. ``proceed`` is False only when
        a VALORANT window exists but could not be focused; input is then skipped
        so keystrokes never land in an unrelated application. ``game_found``
        tells callers whether relative mouse motion is safe to send.
        """
        helper = self._focus_helper
        if helper is None:
            return None, True, False
        try:
            game_hwnd = helper.find_game_window()
        except Exception:
            game_hwnd = None
        if not game_hwnd:
            # No game window to switch to (non-Windows or the window could not
            # be located). Deliver input directly, as earlier versions did.
            return None, True, False
        try:
            previous = helper.foreground_window()
            if previous is not None and int(previous) == int(game_hwnd):
                self._focus_warning_logged = False
                return None, True, True
            if not helper.focus_window(game_hwnd):
                return None, False, True
        except Exception:
            return None, True, False
        self._focus_warning_logged = False
        return ("restore", previous), True, True

    def _restore_focus_window(self, token):
        if token is None:
            return
        helper = self._focus_helper
        if helper is None:
            return
        try:
            helper.restore_window(token[1])
        except Exception:
            pass

    def _press_and_release(self, key):
        with self._input_lock:
            keyboard_module = self._require_keyboard()
            token, proceed, _game_found = self._focus_game_window()
            if not proceed:
                return False
            try:
                keyboard_module.press_and_release(key)
            finally:
                self._restore_focus_window(token)
            return True

    def _send_team_chat(self, message):
        with self._input_lock:
            keyboard_module = self._require_keyboard()
            token, proceed, _game_found = self._focus_game_window()
            if not proceed:
                return False
            try:
                keyboard_module.press_and_release("enter")
                self._sleeper(0.2)
                keyboard_module.write(message)
                keyboard_module.press_and_release("enter")
            finally:
                self._restore_focus_window(token)
            return True

    def _note_movement_error(self, exc):
        if self._movement_error_detail is None:
            self._movement_error_detail = "ANTI-AFK INPUT ERROR"
            self._log_status(f"Anti-AFK keyboard input failed: {exc!r}")
        if self._movement_allowed():
            self._emit_activity("IN-GAME", self._movement_error_detail)

    def _movement_rate(self):
        """Return the user's movement rate (percent), clamped to the valid range."""
        try:
            value = self.settings.snapshot().get(
                "movement_rate", MOVEMENT_RATE_DEFAULT
            )
        except Exception:
            value = MOVEMENT_RATE_DEFAULT
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            value = MOVEMENT_RATE_DEFAULT
        return min(
            float(MOVEMENT_RATE_MAX),
            max(float(MOVEMENT_RATE_MIN), float(value)),
        )

    def _schedule_pause(self, now, raw_seconds):
        rate = self._movement_rate()
        self._pause_started_at = now
        self._pause_raw_seconds = raw_seconds
        self._pause_rate = rate
        self._next_move_at = now + raw_seconds * 100.0 / rate

    def _apply_live_movement_rate(self):
        """Rescale the current pause if the movement-rate slider changed."""
        if self._pause_raw_seconds <= 0:
            return
        rate = self._movement_rate()
        if rate != self._pause_rate:
            self._pause_rate = rate
            self._next_move_at = (
                self._pause_started_at + self._pause_raw_seconds * 100.0 / rate
            )

    def _next_pause_raw(self):
        return MOVE_PAUSE_SECONDS + self._rng.randrange(
            MOVE_PAUSE_JITTER_STEPS + 1
        )

    def _turn_camera(self):
        """Turn by a varied random horizontal angle before a movement burst."""
        mouse = self._mouse
        if mouse is None:
            return
        if (
            len(self._recent_turn_signs) >= 2
            and self._recent_turn_signs[-1] == self._recent_turn_signs[-2]
        ):
            # Never spin the same way three bursts in a row.
            sign = -self._recent_turn_signs[-1]
        else:
            sign = 1 if self._rng.randrange(2) else -1
        self._recent_turn_signs = (self._recent_turn_signs + [sign])[-2:]
        low, high = MOVE_TURN_BANDS[
            self._rng.randrange(len(MOVE_TURN_BANDS))
        ]
        dx = sign * (low + self._rng.randrange(high - low + 1))
        try:
            mouse.move_relative(dx, 0)
        except Exception:
            pass

    def _click_mouse(self):
        mouse = self._mouse
        if mouse is None:
            return
        try:
            mouse.click("left")
        except Exception:
            pass

    def _is_repetitive_action(self, action):
        if self._last_action is not None and action.keys == self._last_action.keys:
            return True
        return (
            len(self._recent_directions) >= 2
            and self._recent_directions[-1] == action.direction
            and self._recent_directions[-2] == action.direction
        )

    def _refill_action_deck(self):
        deck = list(MOVE_ACTIONS)
        self._rng.shuffle(deck)
        self._action_deck = deck

    def _choose_action(self):
        """Draw the next action from a shuffled deck without repeats."""
        if not self._action_deck:
            self._refill_action_deck()
        chosen_index = None
        for index, action in enumerate(self._action_deck):
            if not self._is_repetitive_action(action):
                chosen_index = index
                break
        if chosen_index is None:
            # Every remaining deck card is temporarily blocked by the
            # anti-repeat rules; draw from the full deck so the rules still
            # hold and the blocked cards stay queued for later.
            candidates = [
                action
                for action in MOVE_ACTIONS
                if not self._is_repetitive_action(action)
            ]
            if candidates:
                action = candidates[
                    self._rng.randrange(len(candidates))
                ]
            else:  # pragma: no cover - impossible with the current deck
                action = self._action_deck.pop(0)
        else:
            action = self._action_deck.pop(chosen_index)
        self._last_action = action
        self._recent_directions = (
            self._recent_directions + [action.direction]
        )[-2:]
        return action

    def _begin_move_burst(self, now):
        """Start one anti-AFK burst and keep VALORANT focused while keys are held."""
        self._pause_raw_seconds = 0.0
        keyboard_module = self._require_keyboard()
        token, proceed, game_found = self._focus_game_window()
        if not proceed:
            if not self._focus_warning_logged:
                self._focus_warning_logged = True
                self._log_status(
                    "Anti-AFK paused: could not focus the VALORANT window"
                )
            self._next_move_at = now + MOVE_FOCUS_RETRY_SECONDS
            return False

        action = self._choose_action()
        pressed = []
        self._focus_token = token
        try:
            if game_found:
                self._turn_camera()
            for key in action.keys:
                keyboard_module.press(key)
                pressed.append(key)
            if action.tap:
                keyboard_module.press(action.tap)
                try:
                    self._sleeper(MOVE_TAP_HOLD_SECONDS)
                finally:
                    keyboard_module.release(action.tap)
            for shot in range(action.shots):
                if shot:
                    self._sleeper(MOVE_SHOT_INTERVAL_SECONDS)
                self._click_mouse()
        except Exception:
            # Roll back any partially pressed keys and restore focus.
            for key in reversed(pressed):
                try:
                    keyboard_module.release(key)
                except Exception:
                    pass
            self._focus_token = None
            self._restore_focus_window(token)
            raise

        self._held_keys = pressed
        self._held_release_at = now + MOVE_HOLD_SECONDS
        if self._movement_error_detail is not None:
            self._movement_error_detail = None
        action_index = self._action_count
        self._action_count += 1
        self._action_log(action.name, str(action_index))
        self._emit_js("on_action()")
        return True

    def _release_held_keys(self):
        with self._input_lock:
            keys = list(reversed(self._held_keys))
            self._held_keys = []
            self._held_release_at = 0.0
            token = self._focus_token
            self._focus_token = None
            keyboard_module = self._keyboard
            first_error = None
            try:
                if keys and keyboard_module is None:
                    first_error = RuntimeError(
                        "the 'keyboard' package is not available"
                    )
                else:
                    for key in keys:
                        try:
                            keyboard_module.release(key)
                        except Exception as exc:
                            if first_error is None:
                                first_error = exc
            finally:
                self._restore_focus_window(token)
            if first_error is not None:
                self._note_movement_error(first_error)

    def _yield_movement_input(self, now):
        """Release any anti-AFK keys before sending chat/F5 input.

        Holding W while typing ``/ff`` would make the game see movement keys
        held during chat entry; releasing them first keeps chat input clean and
        gives the game a short pause before the next burst.
        """
        with self._input_lock:
            if not self._held_keys:
                return
            self._release_held_keys()
            self._schedule_pause(now, MOVE_PAUSE_SECONDS)

    def _movement_tick(self, now):
        live = self._movement_allowed()
        if live:
            self._emit_activity("IN-GAME", self._ingame_detail())

        with self._input_lock:
            if self._held_keys:
                if not live or now >= self._held_release_at:
                    interrupted = not live
                    self._release_held_keys()
                    if interrupted:
                        self._schedule_pause(now, MOVE_PAUSE_SECONDS)
                    else:
                        self._schedule_pause(now, self._next_pause_raw())
                return
            self._apply_live_movement_rate()
            if not live or now < self._next_move_at:
                return

            try:
                started = self._begin_move_burst(now)
            except Exception as exc:
                self._note_movement_error(exc)
                self._next_move_at = now + MOVE_ERROR_RETRY_SECONDS
                return
            if not started:
                return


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
