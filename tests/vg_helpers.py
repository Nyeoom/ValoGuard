"""Shared fakes and helpers for ValoGuard bot tests."""

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from riot import (  # noqa: E402
    Agent,
    Party,
    PlayerMmr,
    PregameInfo,
    Presence,
    RiotRequestError,
)
from settings import SettingsStore  # noqa: E402
from valoguard import ValoGuardBot  # noqa: E402

PUUID = "256d1d36-2846-534c-a5ca-9e6ac1b23285"
PARTY_ID = "3291577f-68e4-472f-aa8f-a03065ae8698"
MATCH_ID = "8acd9f08-b651-41d3-bcad-449c3edf0c18"
SEASON_ID = "d816f426-48ea-f052-117f-9697a155b319"

CHAMBER = "22697a3d-45bf-8dd7-4fec-84a9e28c69d7"
RAZE = "f94c3b30-42be-e959-889c-5aa313dba261"
HUSH = "ddd5a15c-4fbe-42fa-3789-11a55ca5ee04"
JETT = "add6443a-41bd-e414-f6ad-e58d267f4e95"
SAGE = "569fdd95-4d10-43ab-ca70-79becc718b46"

AGENT_CHAMBER = Agent(CHAMBER, "Chamber")
AGENT_RAZE = Agent(RAZE, "Raze")
AGENT_HUSH = Agent(HUSH, "Hush")
AGENT_JETT = Agent(JETT, "Jett")
DEFAULT_OWNED = [AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH]


def make_party(
    state="DEFAULT",
    queue_id="swiftplay",
    is_owner=True,
    ready=True,
    member_count=1,
    eligible=("unrated", "swiftplay", "competitive"),
    party_id=PARTY_ID,
):
    return Party(
        id=party_id,
        state=state,
        queue_id=queue_id,
        is_owner=is_owner,
        members_ready=ready,
        member_count=member_count,
        eligible_queues=tuple(eligible),
    )


def presence(loop_state, queue_id="swiftplay", party_state="DEFAULT"):
    return Presence(
        loop_state=loop_state,
        queue_id=queue_id,
        party_id=PARTY_ID,
        party_state=party_state,
        is_party_owner=True,
        party_size=1,
    )


def menus_presence(queue_id="swiftplay", party_state="DEFAULT"):
    return presence("MENUS", queue_id=queue_id, party_state=party_state)


def ingame_presence(queue_id="swiftplay", party_state="DEFAULT"):
    return presence("INGAME", queue_id=queue_id, party_state=party_state)


def pregame_presence(queue_id="swiftplay", party_state="DEFAULT"):
    return presence("PREGAME", queue_id=queue_id, party_state=party_state)


def pregame_info(
    agent_id=None, self_state="unselected", taken=(), match_id=MATCH_ID
):
    return PregameInfo(
        match_id=match_id,
        self_agent_id=agent_id.lower() if agent_id else None,
        self_state=self_state,
        taken_agent_ids=frozenset(a.lower() for a in taken),
    )


def make_mmr(tier=15, ranked_rating=42, season_id=SEASON_ID, known=True):
    return PlayerMmr(
        tier=tier,
        ranked_rating=ranked_rating,
        season_id=season_id,
        known=known,
    )


class FakeClient:
    """Scriptable stand-in for riot.RiotClient.

    Every method returns its default unless ``*_script`` has an entry. A script
    entry that is an exception instance is raised instead of returned.
    """

    def __init__(self, owned_agents=None):
        self.presence = menus_presence()
        self.presence_script = []
        self.presence_error = None

        self.core_match_id = None
        self.core_error = None
        self.core_script = []

        self.pregame = None
        self.pregame_error = None
        self.pregame_script = []

        self.owned = list(DEFAULT_OWNED if owned_agents is None else owned_agents)
        self.owned_error = None
        self.owned_script = []

        self.party = make_party()
        self.party_error = None
        self.party_script = []

        self.join_error = None
        self.join_script = []
        self.set_queue_error = None
        self.set_queue_script = []

        self.select_error = None
        self.select_script = []
        self.lock_error = None
        self.lock_script = []

        self.mmr = make_mmr(tier=0, ranked_rating=0, season_id=SEASON_ID)
        self.mmr_error = None
        self.mmr_script = []

        self.calls = []

    @staticmethod
    def _next(script, default):
        item = script.pop(0) if script else default
        if isinstance(item, Exception):
            raise item
        return item

    def get_presence(self):
        self.calls.append(("get_presence",))
        default = self.presence_error if self.presence_error else self.presence
        return self._next(self.presence_script, default)

    def get_coregame_match_id(self):
        self.calls.append(("get_coregame_match_id",))
        default = self.core_error if self.core_error else self.core_match_id
        return self._next(self.core_script, default)

    def get_pregame_match(self):
        self.calls.append(("get_pregame_match",))
        default = self.pregame_error if self.pregame_error else self.pregame
        return self._next(self.pregame_script, default)

    def get_owned_agents(self, force=False):
        self.calls.append(("get_owned_agents", force))
        default = self.owned_error if self.owned_error else self.owned
        return self._next(self.owned_script, default)

    def agent_name(self, agent_id):
        self.calls.append(("agent_name", agent_id))
        for agent in list(DEFAULT_OWNED) + [
            a for a in self.owned if isinstance(a, Agent)
        ]:
            if agent.id.lower() == str(agent_id or "").lower():
                return agent.name
        return "Agent unknown"

    def get_party(self):
        self.calls.append(("get_party",))
        default = self.party_error if self.party_error else self.party
        return self._next(self.party_script, default)

    def set_party_queue(self, party_id, queue_id):
        self.calls.append(("set_party_queue", party_id, queue_id))
        default = self.set_queue_error if self.set_queue_error else None
        return self._next(self.set_queue_script, default) or self.party

    def join_queue(self, party_id):
        self.calls.append(("join_queue", party_id))
        default = self.join_error if self.join_error else None
        return self._next(self.join_script, default) or self.party

    def select_agent(self, match_id, agent_id):
        self.calls.append(("select_agent", match_id, agent_id))
        default = self.select_error if self.select_error else None
        return self._next(self.select_script, default)

    def lock_agent(self, match_id, agent_id):
        self.calls.append(("lock_agent", match_id, agent_id))
        default = self.lock_error if self.lock_error else None
        return self._next(self.lock_script, default)

    def get_mmr(self, current_season_id=None):
        self.calls.append(("get_mmr", current_season_id))
        default = self.mmr_error if self.mmr_error else self.mmr
        return self._next(self.mmr_script, default)

    def call_names(self):
        return [call[0] for call in self.calls]

    def calls_named(self, name):
        return [call for call in self.calls if call[0] == name]


class FakeKeyboard:
    def __init__(self):
        self.events = []
        self.down = []
        self.press_error = None
        self.release_error = None

    def press(self, key):
        if self.press_error is not None:
            raise self.press_error
        self.events.append(("press", key))
        self.down.append(key)

    def release(self, key):
        if self.release_error is not None:
            raise self.release_error
        self.events.append(("release", key))
        if key in self.down:
            self.down.remove(key)

    def press_and_release(self, key):
        if self.press_error is not None:
            raise self.press_error
        self.events.append(("press_and_release", key))

    def write(self, text):
        self.events.append(("write", text))

    @property
    def pressed(self):
        return [key for kind, key in self.events if kind == "press"]

    @property
    def released(self):
        return [key for kind, key in self.events if kind == "release"]

    @property
    def taps(self):
        return [key for kind, key in self.events if kind == "press_and_release"]

    @property
    def writes(self):
        return [text for kind, text in self.events if kind == "write"]

    @property
    def chat_messages(self):
        """Messages typed between a pair of Enter taps (chat commands)."""
        messages = []
        pending = []
        for kind, value in self.events:
            if kind == "write":
                pending.append(value)
            elif kind == "press_and_release" and value == "enter":
                if pending:
                    messages.append("".join(pending))
                    pending = []
        return messages


class FakeMouse:
    """Stand-in for valoguard.MouseController."""

    def __init__(self):
        self.moves = []
        self.clicks = []
        self.error = None

    def move_relative(self, dx, dy):
        if self.error is not None:
            raise self.error
        self.moves.append((dx, dy))
        return True

    def click(self, button="left"):
        if self.error is not None:
            raise self.error
        self.clicks.append(button)
        return True


class FakeFocus:
    """Stand-in for valoguard.GameWindowFocus with a simulated foreground."""

    def __init__(self, game_window=101, foreground=101):
        self.game_window = game_window
        self.foreground = foreground
        self.focus_fails = False
        self.calls = []

    def find_game_window(self):
        self.calls.append(("find_game_window",))
        return self.game_window

    def foreground_window(self):
        self.calls.append(("foreground_window",))
        return self.foreground

    def focus_window(self, hwnd):
        self.calls.append(("focus_window", hwnd))
        if self.focus_fails:
            return False
        self.foreground = hwnd
        return True

    def restore_window(self, hwnd):
        self.calls.append(("restore_window", hwnd))
        if hwnd is not None:
            self.foreground = hwnd
        return True

    def switches(self):
        return [
            call
            for call in self.calls
            if call[0] in ("focus_window", "restore_window")
        ]


class FakeWindow:
    def __init__(self):
        self.scripts = []
        self.error = None

    def evaluate_js(self, script):
        if self.error is not None:
            raise self.error
        self.scripts.append(script)

    def activities(self):
        out = []
        for script in self.scripts:
            match = re.fullmatch(r"on_bot_activity\((.*), (.*)\)", script)
            if match:
                out.append((json.loads(match.group(1)), json.loads(match.group(2))))
        return out

    def last_activity(self):
        activities = self.activities()
        return activities[-1] if activities else None


class Clock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds
        return self.now


class FixedRng:
    """Deterministic RNG: randrange returns index % n, shuffle is a no-op."""

    def __init__(self, index=0, shuffle=None):
        self.index = index
        self.shuffle_hook = shuffle
        self.randrange_calls = []
        self.shuffle_calls = 0

    def randrange(self, n):
        self.randrange_calls.append(n)
        return self.index % n

    def shuffle(self, items):
        self.shuffle_calls += 1
        if self.shuffle_hook is not None:
            self.shuffle_hook(items)


class BotHarness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="valoguard-bot-")
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.log_dir = self.tmp_path / "log"
        self.settings_path = self.tmp_path / "settings.json"
        self.store = SettingsStore(self.settings_path)
        self.client = FakeClient()
        self.keyboard = FakeKeyboard()
        self.window = FakeWindow()
        self.clock = Clock()
        self.rng = FixedRng()
        self.focus_helper = FakeFocus()
        self.mouse = FakeMouse()
        self.bot = self.make_bot()

    def make_bot(self, **overrides):
        params = dict(
            settings=self.store,
            client_factory=lambda: self.client,
            keyboard_module=self.keyboard,
            window=self.window,
            log_dir=str(self.log_dir),
            clock=self.clock,
            sleeper=lambda seconds: None,
            rng=self.rng,
            focus_helper=self.focus_helper,
            game_log_path=None,
            mouse=self.mouse,
        )
        params.update(overrides)
        return ValoGuardBot(**params)

    def prepare(self, bot=None):
        bot = bot or self.bot
        bot._prepare_run()
        return bot

    def poll(self, advance=1.0, bot=None):
        bot = bot or self.bot
        self.clock.advance(advance)
        bot._poll_state(self.clock.now)

    def tick(self, advance=1.0, bot=None):
        bot = bot or self.bot
        self.clock.advance(advance)
        bot._tick(self.clock.now)

    def spawn(
        self,
        owned_agents=None,
        auto_requeue=False,
        auto_lock_agent=True,
        lock_random_agent=True,
        auto_surrender=False,
        preferred_agent_id=None,
        stop_at_rank=False,
        stop_at_rank_tier=None,
        settings=None,
        client=None,
        **overrides,
    ):
        """Create an isolated bot + client with its own store, log and window."""
        self._spawn_count = getattr(self, "_spawn_count", 0) + 1
        n = self._spawn_count
        if settings is None:
            settings = SettingsStore(self.tmp_path / f"settings-{n}.json")
            updates = {}
            if auto_requeue:
                updates["auto_requeue"] = True
            if not auto_lock_agent:
                updates["auto_lock_agent"] = False
            if auto_surrender:
                updates["auto_surrender"] = True
            if not lock_random_agent:
                updates["lock_random_agent"] = False
            if preferred_agent_id is not None:
                updates["preferred_agent_id"] = preferred_agent_id
                # Mirrors the UI: picking a specific target turns random off.
                updates["lock_random_agent"] = False
            if stop_at_rank:
                updates["stop_at_rank"] = True
            if stop_at_rank_tier is not None:
                updates["stop_at_rank_tier"] = stop_at_rank_tier
            if updates:
                settings.update(updates)
        if client is None:
            client = FakeClient(owned_agents=owned_agents)
        log_dir = Path(overrides.pop("log_dir", self.tmp_path / f"log-{n}"))
        window = overrides.pop("window", FakeWindow())
        keyboard = overrides.pop("keyboard", FakeKeyboard())
        rng = overrides.pop("rng", FixedRng())
        focus_helper = overrides.pop("focus_helper", FakeFocus())
        mouse = overrides.pop("mouse", FakeMouse())
        if "game_log_path" in overrides:
            game_log_path = overrides.pop("game_log_path")
            if game_log_path is not None:
                game_log_path = Path(game_log_path)
        else:
            game_log_path = self.tmp_path / f"shooter-{n}.log"
            game_log_path.write_text("", encoding="utf-8")
        params = dict(
            settings=settings,
            client_factory=lambda: client,
            keyboard_module=keyboard,
            window=window,
            log_dir=str(log_dir),
            clock=overrides.pop("clock", self.clock),
            sleeper=overrides.pop("sleeper", lambda seconds: None),
            rng=rng,
            focus_helper=focus_helper,
            game_log_path=(
                str(game_log_path) if game_log_path is not None else None
            ),
            mouse=mouse,
        )
        params.update(overrides)
        bot = ValoGuardBot(**params)
        bot._prepare_run()
        return SimpleNamespace(
            bot=bot,
            client=client,
            store=settings,
            window=window,
            keyboard=keyboard,
            log_dir=log_dir,
            rng=rng,
            focus_helper=focus_helper,
            game_log_path=game_log_path,
            mouse=mouse,
        )

    def append_game_log(self, target, *lines):
        """Append lines to a bot's ShooterGame.log stand-in."""
        path = getattr(target, "game_log_path", target)
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            for line in lines:
                handle.write(line + "\n")

    def log_text(self, log_dir=None):
        path = Path(log_dir or self.log_dir) / "log.txt"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def log_lines_matching(self, needle, log_dir=None):
        return [
            line for line in self.log_text(log_dir).splitlines() if needle in line
        ]

    @staticmethod
    def activity_count(window, activity):
        return len([a for a in window.activities() if a == activity])
