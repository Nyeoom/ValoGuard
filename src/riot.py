"""Minimal Riot Client / VALORANT local API client.

Uses only the Python standard library. Local Riot Client endpoints run over
HTTPS on 127.0.0.1 with a self-signed certificate and lockfile credentials.
Remote GLZ/PD requests need Riot's standard auth + client headers (notably the
ShooterGame User-Agent, which Cloudflare requires).
"""

from __future__ import annotations

import base64
import binascii
import http.client
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

# Item type used by Riot's store entitlement endpoint for agents.
AGENT_ITEM_TYPE = "01bb38e1-da47-4e6a-9b3d-945fe4655707"

# Base64 encoded client platform JSON used by the Riot Client.
CLIENT_PLATFORM = (
    "ew0KCSJwbGF0Zm9ybVR5cGUiOiAiUEMiLA0KCSJwbGF0Zm9ybU9TIjogIldpbmRvd3MiLA0K"
    "CSJwbGF0Zm9ybU9TVmVyc2lvbiI6ICIxMC4wLjE5MDQyLjEuMjU2LjY0Yml0IiwNCgkicGxh"
    "dGZvcm1DaGlwc2V0IjogIlVua25vd24iDQp9"
)

VALORANT_API_VERSION_URL = "https://valorant-api.com/v1/version"
VALORANT_API_AGENTS_URL = "https://valorant-api.com/v1/agents?isPlayableCharacter=true"
VALORANT_API_SEASONS_URL = "https://valorant-api.com/v1/seasons"

# Competitive tiers from Riot's MMR payload: 0/1/2 mean unranked/unused,
# 3 = Iron 1, 4 = Iron 2, ... 26 = Immortal 3 and 27 = Radiant.
COMPETITIVE_TIER_MIN = 3
COMPETITIVE_TIER_MAX = 27
COMPETITIVE_SEASON_CACHE_SECONDS = 600.0
_RANK_DIVISIONS = (
    "Iron",
    "Bronze",
    "Silver",
    "Gold",
    "Platinum",
    "Diamond",
    "Ascendant",
    "Immortal",
)


def _build_competitive_tier_names() -> dict[int, str]:
    names = {}
    for division_index, division in enumerate(_RANK_DIVISIONS):
        for division_number in range(1, 4):
            tier = COMPETITIVE_TIER_MIN + division_index * 3 + division_number - 1
            names[tier] = f"{division} {division_number}"
    names[COMPETITIVE_TIER_MAX] = "Radiant"
    return names


COMPETITIVE_TIER_NAMES = _build_competitive_tier_names()


def competitive_tier_name(tier) -> str:
    """Return a display name such as ``Gold 1`` for a competitive tier."""
    if isinstance(tier, bool) or not isinstance(tier, int):
        return "Unranked"
    return COMPETITIVE_TIER_NAMES.get(tier, "Unranked")


def list_competitive_tiers() -> list[dict]:
    """Return the ranked competitive tiers in ascending order."""
    return [
        {"tier": tier, "name": COMPETITIVE_TIER_NAMES[tier]}
        for tier in sorted(COMPETITIVE_TIER_NAMES)
    ]

VALID_REGIONS = ("na", "eu", "latam", "br", "ap", "kr", "pbe")
REGION_SHARD_OVERRIDES = {"latam": "na", "br": "na"}
SHARD_REGION_OVERRIDES = {"pbe": "na"}
QUEUE_STATES = frozenset(
    {"MATCHMAKING", "STARTING_MATCHMAKING", "MATCHMADE_GAME_STARTING"}
)
OWNED_AGENTS_CACHE_SECONDS = 120.0
LOG_TAIL_BYTES = 512 * 1024

# Fallback catalog for agent UUID -> display name. Unknown/new agents still work
# (their UUID is what gets sent to Riot) and are named from valorant-api.com on a
# best-effort basis.
AGENT_NAMES = {
    "41fb69c1-4189-7b37-f117-bcaf1e96f1bf": "Astra",
    "5f8d3a7f-467b-97f3-062c-13acf203c006": "Breach",
    "9f0d8ba9-4140-b941-57d3-a7ad57c6b417": "Brimstone",
    "22697a3d-45bf-8dd7-4fec-84a9e28c69d7": "Chamber",
    "1dbf2edd-4729-0984-3115-daa5eed44993": "Clove",
    "117ed9e3-49f3-6512-3ccf-0cada7e3823b": "Cypher",
    "cc8b64c8-4b25-4ff9-6e7f-37b4da43d235": "Deadlock",
    "dade69b4-4f5a-8528-247b-219e5a1facd6": "Fade",
    "e370fa57-4757-3604-3648-499e1f642d3f": "Gekko",
    "95b78ed7-4637-86d9-7e41-71ba8c293152": "Harbor",
    "ddd5a15c-4fbe-42fa-3789-11a55ca5ee04": "Hush",
    "0e38b510-41a8-5780-5e8f-568b2a4f2d6c": "Iso",
    "add6443a-41bd-e414-f6ad-e58d267f4e95": "Jett",
    "601dbbe7-43ce-be57-2a40-4abd24953621": "KAY/O",
    "1e58de9c-4950-5125-93e9-a0aee9f98746": "Killjoy",
    "7c8a4701-4de6-9355-b254-e09bc2a34b72": "Miks",
    "bb2a4828-46eb-8cd1-e765-15848195d751": "Neon",
    "8e253930-4c05-31dd-1b6c-968525494517": "Omen",
    "eb93336a-449b-9c1b-0a54-a891f7921d69": "Phoenix",
    "f94c3b30-42be-e959-889c-5aa313dba261": "Raze",
    "a3bfb853-43b2-7238-a4f1-ad90e9e46bcc": "Reyna",
    "569fdd95-4d10-43ab-ca70-79becc718b46": "Sage",
    "6f2a04ca-43e0-be17-7f36-b3908627744d": "Skye",
    "320b2a48-4d9b-a075-30f1-1f93a9b638fa": "Sova",
    "b444168c-4e35-8076-db47-ef9bf368f384": "Tejo",
    "92eeef5d-43b5-1d4a-8d03-b3927a09034b": "Veto",
    "707eab51-4836-f488-046a-cda6bf494859": "Viper",
    "efba5359-4016-a1e5-7626-b1ae76895940": "Vyse",
    "df1cb487-4902-002e-5c17-d28e83e78588": "Waylay",
    "7f94d92c-4234-0a36-9646-3a87eb8b5c89": "Yoru",
}
_AGENT_NAMES_LOWER = {key.lower(): value for key, value in AGENT_NAMES.items()}


def list_known_agents() -> list[dict[str, str]]:
    """Return the built-in playable agent catalog sorted alphabetically by name."""
    return [
        {"id": agent_id, "name": name}
        for agent_id, name in sorted(
            _AGENT_NAMES_LOWER.items(), key=lambda item: item[1].lower()
        )
    ]


class RiotError(Exception):
    """Base class for Riot integration errors."""


class RiotUnavailable(RiotError):
    """The local Riot Client is missing, closed, or failed to authenticate."""


class TransportError(Exception):
    """Network-level failure inside the HTTP transport."""


class RiotRequestError(RiotError):
    """A Riot API call returned a non-success response or invalid data."""

    def __init__(self, message, status=None, code=None, transient=False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.transient = transient


@dataclass(frozen=True)
class Lockfile:
    name: str
    pid: int
    port: int
    password: str
    protocol: str


@dataclass
class Presence:
    loop_state: str
    queue_id: str | None = None
    party_id: str | None = None
    party_state: str | None = None
    is_party_owner: bool | None = None
    party_size: int | None = None
    party_owner_loop_state: str | None = None
    match_map: str | None = None


@dataclass(frozen=True)
class Agent:
    id: str
    name: str


@dataclass
class Party:
    id: str
    state: str
    queue_id: str | None
    is_owner: bool
    members_ready: bool
    member_count: int
    eligible_queues: tuple[str, ...] = ()


@dataclass
class PregameInfo:
    match_id: str
    self_agent_id: str | None
    self_state: str
    taken_agent_ids: frozenset[str]


@dataclass(frozen=True)
class PlayerMmr:
    """Competitive rank snapshot for the current act.

    ``known=False`` means the payload did not let us identify the current
    act's entry (for example the seasons lookup failed and there is no latest
    competitive update). Callers must treat that as "unknown", not "unranked".
    """

    tier: int = 0
    ranked_rating: int = 0
    season_id: str | None = None
    known: bool = True

    @property
    def is_ranked(self) -> bool:
        return self.known and self.tier >= COMPETITIVE_TIER_MIN

    @property
    def tier_name(self) -> str:
        if not self.known:
            return "Unknown"
        if not self.is_ranked:
            return "Unranked"
        return competitive_tier_name(self.tier)

    @property
    def label(self) -> str:
        if not self.known:
            return "Unknown"
        if not self.is_ranked:
            return "Unranked"
        return f"{self.tier_name} ({self.ranked_rating} RR)"


@dataclass
class HttpResponse:
    status: int
    text: str


class HttpTransport:
    """Thin urllib wrapper with an opener for local (self-signed) requests."""

    def __init__(self):
        ctx = ssl.create_default_context()
        self._verified_opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ctx)
        )

        local_ctx = ssl.create_default_context()
        local_ctx.check_hostname = False
        local_ctx.verify_mode = ssl.CERT_NONE
        self._local_opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=local_ctx),
        )

    def request(self, method, url, headers=None, body=None, timeout=6.0, verify=True):
        request_headers = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(
            url, data=data, headers=request_headers, method=method
        )
        opener = self._verified_opener if verify else self._local_opener
        try:
            with opener.open(request, timeout=timeout) as response:
                return HttpResponse(
                    response.status, response.read().decode("utf-8", "replace")
                )
        except urllib.error.HTTPError as exc:
            try:
                text = exc.read().decode("utf-8", "replace")
            except Exception:
                text = ""
            finally:
                exc.close()
            return HttpResponse(exc.code, text)
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            http.client.HTTPException,
        ) as exc:
            raise TransportError(str(exc)) from exc


def _snippet(text: str, limit: int = 160) -> str:
    compact = " ".join((text or "").split())
    return compact[:limit] + ("..." if len(compact) > limit else "")


def _str_or_none(value):
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return None


def parse_lockfile(raw: str) -> Lockfile:
    # name:pid:port:password:protocol - split from the right so a password
    # containing colons still parses correctly.
    head, sep, protocol = (raw or "").strip().rpartition(":")
    parts = head.split(":", 3)
    if not sep or len(parts) != 4:
        raise ValueError("expected name:pid:port:password:protocol")
    name, pid_raw, port_raw, password = parts
    try:
        pid = int(pid_raw)
        port = int(port_raw)
    except ValueError as exc:
        raise ValueError("PID and port must be integers") from exc
    if not name or not password or not (0 < port <= 65535) or pid < 0:
        raise ValueError("invalid lockfile fields")
    protocol = protocol.lower()
    if protocol not in ("https", "http"):
        raise ValueError("unsupported protocol")
    return Lockfile(name=name, pid=pid, port=port, password=password, protocol=protocol)


def read_lockfile(path=None) -> Lockfile:
    if path is not None:
        candidates = [Path(path)]
    else:
        local_app_data = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        root = Path(local_app_data) / "Riot Games" / "Riot Client"
        candidates = [root / "Config" / "lockfile", root / "lockfile"]

    last_error = None
    for candidate in candidates:
        try:
            raw = candidate.read_text(encoding="utf-8")
        except OSError as exc:
            last_error = exc
            continue
        try:
            return parse_lockfile(raw)
        except ValueError as exc:
            last_error = exc
    raise RiotUnavailable(
        "Riot Client lockfile not found. Start Riot Client and try again."
        + (f" ({last_error})" if last_error else "")
    )


def normalize_region(value) -> str | None:
    raw = str(value or "").strip().lower()
    if not raw:
        return None
    if raw in VALID_REGIONS:
        return raw
    code = raw.rstrip("0123456789")
    aliases = {
        "na": "na",
        "eu": "eu",
        "euw": "eu",
        "eune": "eu",
        "tr": "eu",
        "ru": "eu",
        "ap": "ap",
        "oc": "ap",
        "jp": "ap",
        "kr": "kr",
        "br": "br",
        "latam": "latam",
        "lan": "latam",
        "las": "latam",
        "la": "latam",
        "pbe": "pbe",
    }
    return aliases.get(code)


def region_and_shard(region_value) -> tuple[str, str]:
    region = normalize_region(region_value)
    if not region:
        raise RiotUnavailable(
            f"Unsupported Riot region '{region_value}'. Launch VALORANT from Riot Client and retry."
        )
    shard = REGION_SHARD_OVERRIDES.get(region, region)
    if shard in SHARD_REGION_OVERRIDES:
        region = SHARD_REGION_OVERRIDES[shard]
    return region, shard


def parse_deployment(external_sessions) -> str | None:
    if not isinstance(external_sessions, dict):
        return None
    for session in external_sessions.values():
        if not isinstance(session, dict):
            continue
        if str(session.get("productId") or "").lower() != "valorant":
            continue
        launch = session.get("launchConfiguration")
        if not isinstance(launch, dict):
            continue
        for arg in launch.get("arguments") or []:
            if isinstance(arg, str) and arg.startswith("-ares-deployment="):
                value = arg.split("=", 1)[1].strip()
                if value:
                    return value
    return None


def _decode_b64_json(value) -> dict | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        raw = base64.b64decode(value, validate=True)
        parsed = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def parse_presence(payload, puuid: str) -> Presence:
    presences = payload.get("presences") if isinstance(payload, dict) else None
    if not isinstance(presences, list):
        raise RiotRequestError(
            "Riot Client returned an invalid presence response.", transient=True
        )

    entry = None
    for item in presences:
        if not isinstance(item, dict):
            continue
        if item.get("puuid") != puuid:
            continue
        if str(item.get("product") or "").lower() == "valorant":
            entry = item
            break
    if entry is None:
        return Presence(loop_state="OFFLINE")

    private = _decode_b64_json(entry.get("private"))
    if private is None:
        # When the private blob is briefly unavailable, the public packedData
        # still carries a coarse player state. Never treat it as a live match.
        packed = _decode_b64_json(entry.get("packedData")) or {}
        player = packed.get("player") if isinstance(packed.get("player"), dict) else {}
        fallback_state = str(player.get("state") or "").strip().upper()
        return Presence(loop_state=fallback_state or "OFFLINE")

    match_data = (
        private.get("matchPresenceData")
        if isinstance(private.get("matchPresenceData"), dict)
        else {}
    )
    party_data = (
        private.get("partyPresenceData")
        if isinstance(private.get("partyPresenceData"), dict)
        else {}
    )

    loop_state = str(match_data.get("sessionLoopState") or "").strip().upper()
    if not loop_state:
        loop_state = str((_decode_b64_json(entry.get("packedData")) or {}).get("player", {}).get("state") or "").strip().upper()
    party_size = party_data.get("partySize")
    if not isinstance(party_size, int):
        party_size = None
    is_owner = party_data.get("isPartyOwner")
    if not isinstance(is_owner, bool):
        is_owner = None
    party_state = _str_or_none(party_data.get("partyState"))

    return Presence(
        loop_state=loop_state or "OFFLINE",
        queue_id=_str_or_none(match_data.get("queueId")),
        party_id=_str_or_none(party_data.get("partyId")),
        party_state=party_state.upper() if party_state else None,
        is_party_owner=is_owner,
        party_size=party_size,
        party_owner_loop_state=_upper_or_none(party_data.get("partyOwnerSessionLoopState")),
        match_map=_str_or_none(match_data.get("matchMap")),
    )


def _upper_or_none(value):
    text = _str_or_none(value)
    return text.upper() if text else None


def parse_party(data, puuid: str) -> Party:
    if not isinstance(data, dict):
        raise RiotRequestError("Riot API returned an invalid party response.", transient=True)
    party_id = _str_or_none(data.get("ID"))
    if not party_id:
        raise RiotRequestError("Riot API party response did not include an ID.", transient=True)
    members = [m for m in (data.get("Members") or []) if isinstance(m, dict)]
    me = next((m for m in members if m.get("Subject") == puuid), None)
    if me is None:
        raise RiotRequestError(
            "Riot API party response did not include the local player.", transient=True
        )
    eligible = tuple(
        q for q in (data.get("EligibleQueues") or []) if isinstance(q, str) and q
    )
    matchmaking = data.get("MatchmakingData")
    queue_id = (
        _str_or_none(matchmaking.get("QueueID"))
        if isinstance(matchmaking, dict)
        else None
    )
    return Party(
        id=party_id,
        state=str(data.get("State") or "").strip().upper(),
        queue_id=queue_id,
        is_owner=bool(me.get("IsOwner")),
        members_ready=all(bool(m.get("IsReady")) for m in members),
        member_count=len(members),
        eligible_queues=eligible,
    )


def parse_pregame(data, puuid: str, fallback_match_id: str | None = None) -> PregameInfo:
    if not isinstance(data, dict):
        raise RiotRequestError("Riot API returned an invalid pre-game response.", transient=True)
    match_id = _str_or_none(data.get("ID")) or _str_or_none(fallback_match_id)
    if not match_id:
        raise RiotRequestError("Riot API pre-game response did not include a match ID.", transient=True)

    ally = data.get("AllyTeam") if isinstance(data.get("AllyTeam"), dict) else {}
    players = [p for p in (ally.get("Players") or []) if isinstance(p, dict)]
    if not players:
        ally_team_id = ally.get("TeamID")
        for team in data.get("Teams") or []:
            if isinstance(team, dict) and team.get("TeamID") == ally_team_id:
                players = [p for p in (team.get("Players") or []) if isinstance(p, dict)]
                break

    me = next((p for p in players if p.get("Subject") == puuid), None)
    self_agent_id = _str_or_none(me.get("CharacterID")) if me else None
    self_state = (
        str(me.get("CharacterSelectionState") or "").strip().lower() if me else ""
    )
    taken = set()
    for player in players:
        if player is me or player.get("Subject") == puuid:
            continue
        state = str(player.get("CharacterSelectionState") or "").strip().lower()
        agent_id = _str_or_none(player.get("CharacterID"))
        if agent_id and state in ("selected", "locked"):
            taken.add(agent_id.lower())

    return PregameInfo(
        match_id=match_id,
        self_agent_id=self_agent_id.lower() if self_agent_id else None,
        self_state=self_state,
        taken_agent_ids=frozenset(taken),
    )


def _int_or_default(value, default=0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def parse_mmr(payload, current_season_id=None) -> PlayerMmr:
    """Parse Riot's player MMR payload into the current act's competitive rank.

    Riot stores one seasonal entry per act under
    ``QueueSkills.competitive.SeasonalInfoBySeasonID``. When the current act ID
    is known we only use that entry (missing means unranked in the new act).
    Without it we fall back to ``LatestCompetitiveUpdate``; if seasonal entries
    exist but there is no way to tell which act is current, the result is marked
    unknown so callers can pause instead of guessing.
    """
    if not isinstance(payload, dict):
        raise RiotRequestError(
            "Riot API returned an invalid MMR response.", transient=True
        )

    queue_skills = payload.get("QueueSkills")
    competitive = (
        queue_skills.get("competitive") if isinstance(queue_skills, dict) else None
    )
    seasonal = (
        competitive.get("SeasonalInfoBySeasonID")
        if isinstance(competitive, dict)
        else None
    )
    seasonal = seasonal if isinstance(seasonal, dict) else {}
    latest = payload.get("LatestCompetitiveUpdate")
    latest = latest if isinstance(latest, dict) else None
    latest_season = _str_or_none(latest.get("SeasonID")) if latest else None

    season_id = _str_or_none(current_season_id)
    if season_id is None:
        season_id = latest_season

    if season_id is None:
        if seasonal:
            return PlayerMmr(known=False)
        return PlayerMmr(known=True)

    entry = seasonal.get(season_id)
    if isinstance(entry, dict):
        tier = max(0, _int_or_default(entry.get("CompetitiveTier"), 0))
        rating = max(0, _int_or_default(entry.get("RankedRating"), 0))
        return PlayerMmr(
            tier=tier,
            ranked_rating=rating,
            season_id=season_id,
            known=True,
        )

    # No seasonal entry for the current act. Use the latest competitive
    # update only when it belongs to this same act.
    if latest is not None and latest_season == season_id:
        tier = max(0, _int_or_default(latest.get("TierAfterUpdate"), 0))
        rating = max(0, _int_or_default(latest.get("RankedRatingAfterUpdate"), 0))
        return PlayerMmr(
            tier=tier,
            ranked_rating=rating,
            season_id=season_id,
            known=True,
        )

    return PlayerMmr(season_id=season_id, known=True)


def _parse_iso_datetime(value):
    text = _str_or_none(value)
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_active_competitive_season(payload, now=None) -> str | None:
    """Return the UUID of the competitive Act active at ``now`` (UTC)."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return None
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    active = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        season_type = str(entry.get("type") or "")
        if "::Act" not in season_type and not season_type.lower().endswith("act"):
            continue
        season_id = _str_or_none(entry.get("uuid"))
        start = _parse_iso_datetime(entry.get("startTime"))
        end = _parse_iso_datetime(entry.get("endTime"))
        if not season_id or start is None or end is None:
            continue
        if start <= now < end:
            active.append((start, season_id))
    if not active:
        return None
    active.sort(key=lambda item: item[0])
    return active[-1][1]


def agent_user_agent(client_version: str) -> str:
    match = re.search(r"(\d+)", client_version or "")
    major = match.group(1) if match else "13"
    return f"ShooterGame/{major} Windows/10.0.19043.1.256.64bit"


def _parse_error_body(text: str) -> tuple[str | None, str]:
    if not text:
        return None, ""
    try:
        parsed = json.loads(text)
    except ValueError:
        return None, _snippet(text)
    if isinstance(parsed, dict):
        code = parsed.get("errorCode") or parsed.get("code")
        message = parsed.get("message") or parsed.get("error") or parsed.get("httpStatus")
        if code is not None:
            code = str(code)
        return code, _snippet(str(message or ""))
    return None, _snippet(text)


class RiotClient:
    """Handles Riot Client lockfile auth, presence, party, pre-game and store APIs."""

    def __init__(
        self,
        lockfile_path=None,
        transport=None,
        version_provider=None,
        timeout=6.0,
    ):
        self._lockfile_path = lockfile_path
        self._transport = transport or HttpTransport()
        self._version_provider = version_provider
        self._timeout = timeout
        self._lockfile: Lockfile | None = None
        self._local_header: str | None = None
        self._puuid: str | None = None
        self._access_token: str | None = None
        self._entitlement_token: str | None = None
        self._glz_ready = False
        self._region: str | None = None
        self._shard: str | None = None
        self._client_version: str | None = None
        self._agent_names = dict(_AGENT_NAMES_LOWER)
        self._owned_agents_cache: list[Agent] | None = None
        self._owned_agents_cache_at = 0.0
        self._agent_catalog_attempted = False
        self._competitive_season_id: str | None = None
        self._competitive_season_cache_at = 0.0

    @property
    def region(self) -> str | None:
        return self._region

    def _invalidate_local(self):
        self._lockfile = None
        self._local_header = None
        self._puuid = None
        self._access_token = None
        self._entitlement_token = None
        self._glz_ready = False
        self._region = None
        self._shard = None
        self._owned_agents_cache = None
        self._owned_agents_cache_at = 0.0
        self._competitive_season_id = None
        self._competitive_season_cache_at = 0.0

    def _get_lockfile(self, force=False) -> Lockfile:
        if force or self._lockfile is None:
            lockfile = read_lockfile(self._lockfile_path)
            self._lockfile = lockfile
            credentials = base64.b64encode(
                ("riot:" + lockfile.password).encode("utf-8")
            ).decode("ascii")
            self._local_header = "Basic " + credentials
        return self._lockfile

    def _local_get(self, path: str) -> dict:
        last_error = None
        for attempt in range(2):
            lockfile = self._get_lockfile(force=attempt > 0)
            url = f"{lockfile.protocol}://127.0.0.1:{lockfile.port}{path}"
            try:
                response = self._transport.request(
                    "GET",
                    url,
                    headers={
                        "Authorization": self._local_header,
                        "Accept": "application/json",
                    },
                    timeout=self._timeout,
                    verify=False,
                )
            except TransportError as exc:
                last_error = exc
                self._invalidate_local()
                continue
            if response.status == 200:
                return self._decode_json(response, "Riot Client local API")
            if response.status in (401, 403) and attempt == 0:
                last_error = f"HTTP {response.status}"
                self._invalidate_local()
                continue
            raise RiotUnavailable(
                f"Riot Client local API returned HTTP {response.status}: "
                f"{_snippet(response.text)}"
            )
        raise RiotUnavailable(
            "Could not reach Riot Client on 127.0.0.1. Make sure Riot Client is running."
        )

    def _decode_json(self, response: HttpResponse, source: str):
        if not response.text.strip():
            return {}
        try:
            return json.loads(response.text)
        except ValueError as exc:
            raise RiotRequestError(
                f"{source} returned invalid JSON (HTTP {response.status}).",
                status=response.status,
                transient=True,
            ) from exc

    def _ensure_identity(self) -> str:
        if self._puuid:
            return self._puuid
        session = self._local_get("/chat/v1/session")
        puuid = _str_or_none(session.get("puuid")) if isinstance(session, dict) else None
        if not puuid:
            raise RiotUnavailable("Riot Client session did not include a player id.")
        self._puuid = puuid
        return puuid

    def get_presence(self) -> Presence:
        puuid = self._ensure_identity()
        payload = self._local_get("/chat/v4/presences")
        return parse_presence(payload, puuid)

    def _detect_region(self) -> tuple[str, str]:
        deployment = None
        try:
            sessions = self._local_get("/product-session/v1/external-sessions")
            deployment = parse_deployment(sessions)
        except RiotError:
            # Older Riot Clients may not expose external-sessions; fall back to
            # the region-locale endpoint below.
            deployment = None
        region = normalize_region(deployment) if deployment else None
        if not region:
            region_locale = self._local_get("/riotclient/region-locale")
            if isinstance(region_locale, dict):
                region = normalize_region(
                    region_locale.get("region")
                ) or normalize_region(region_locale.get("webRegion"))
        if not region:
            raise RiotUnavailable(
                "Could not determine your Riot region. Launch VALORANT from Riot Client and retry."
            )
        return region_and_shard(region)

    def _version_from_log(self) -> str | None:
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            return None
        log_path = (
            Path(local_app_data) / "VALORANT" / "Saved" / "Logs" / "ShooterGame.log"
        )
        try:
            size = log_path.stat().st_size
            with log_path.open("rb") as handle:
                if size > LOG_TAIL_BYTES:
                    handle.seek(size - LOG_TAIL_BYTES)
                tail = handle.read().decode("utf-8", "ignore")
        except OSError:
            return None
        matches = re.findall(r"CI server version:\s*(\S+)", tail)
        return matches[-1].strip() if matches else None

    def _version_from_web(self) -> str | None:
        try:
            response = self._transport.request(
                "GET",
                VALORANT_API_VERSION_URL,
                headers={"Accept": "application/json", "User-Agent": "ValoGuard/3"},
                timeout=min(self._timeout, 5.0),
                verify=True,
            )
        except TransportError:
            return None
        if response.status != 200:
            return None
        try:
            payload = json.loads(response.text)
        except ValueError:
            return None
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return None
        direct = _str_or_none(data.get("riotClientVersion"))
        if direct:
            return direct
        branch = _str_or_none(data.get("branch"))
        build = _str_or_none(data.get("buildVersion"))
        version_parts = str(data.get("version") or "").split(".")
        if branch and build and len(version_parts) > 3 and version_parts[3]:
            return f"{branch}-shipping-{build}-{version_parts[3]}"
        return None

    def _resolve_client_version(self) -> str:
        if self._client_version:
            return self._client_version
        version = None
        if self._version_provider is not None:
            version = _str_or_none(self._version_provider())
            if not version:
                raise RiotUnavailable("Client version provider returned no version.")
        else:
            version = self._version_from_log() or self._version_from_web()
        if not version:
            raise RiotUnavailable(
                "Could not determine the VALORANT client version. "
                "Start VALORANT once and check your connection."
            )
        self._client_version = version
        return version

    def _fetch_token_payload(self) -> tuple[str, str, str]:
        payload = self._local_get("/entitlements/v1/token")
        if not isinstance(payload, dict):
            raise RiotUnavailable("Riot Client returned an invalid token response.")
        access = _str_or_none(payload.get("accessToken"))
        entitlement = _str_or_none(payload.get("token"))
        subject = _str_or_none(payload.get("subject"))
        if not (access and entitlement and subject):
            raise RiotUnavailable("Riot Client did not return usable session tokens.")
        return access, entitlement, subject

    def _ensure_glz(self):
        if (
            self._glz_ready
            and self._access_token
            and self._entitlement_token
            and self._puuid
            and self._region
            and self._client_version
        ):
            return
        access, entitlement, subject = self._fetch_token_payload()
        region, shard = self._detect_region()
        version = self._resolve_client_version()
        self._access_token = access
        self._entitlement_token = entitlement
        self._puuid = subject
        self._region = region
        self._shard = shard
        self._client_version = version
        self._glz_ready = True

    def _refresh_glz_auth(self):
        access, entitlement, subject = self._fetch_token_payload()
        if self._puuid and subject != self._puuid:
            self._owned_agents_cache = None
            self._owned_agents_cache_at = 0.0
        self._access_token = access
        self._entitlement_token = entitlement
        self._puuid = subject
        try:
            region, shard = self._detect_region()
        except RiotUnavailable:
            pass
        else:
            self._region = region
            self._shard = shard
        self._glz_ready = True

    def _refresh_version(self):
        previous = self._client_version
        self._client_version = None
        try:
            self._resolve_client_version()
        except RiotError:
            self._client_version = previous
            raise

    def _api_headers(self) -> dict:
        version = self._client_version or ""
        return {
            "Authorization": "Bearer " + (self._access_token or ""),
            "X-Riot-Entitlements-JWT": self._entitlement_token or "",
            "X-Riot-ClientPlatform": CLIENT_PLATFORM,
            "X-Riot-ClientVersion": version,
            "User-Agent": agent_user_agent(version),
            "Accept": "application/json",
        }

    def _base_url(self, kind: str) -> str:
        if kind == "glz":
            return f"https://glz-{self._region}-1.{self._shard}.a.pvp.net"
        if kind == "pd":
            return f"https://pd.{self._shard}.a.pvp.net"
        if kind == "shared":
            return f"https://shared.{self._shard}.a.pvp.net"
        raise ValueError(f"unknown Riot API kind: {kind}")

    def _api_request(
        self,
        kind: str,
        method: str,
        path: str,
        body=None,
        not_found_ok=False,
        tolerate_invalid_json=False,
    ):
        self._ensure_glz()
        refreshed_auth = False
        refreshed_version = False
        while True:
            url = self._base_url(kind) + path
            try:
                response = self._transport.request(
                    method,
                    url,
                    headers=self._api_headers(),
                    body=body,
                    timeout=self._timeout,
                    verify=True,
                )
            except TransportError as exc:
                raise RiotRequestError(
                    f"Could not reach Riot servers ({method} {path}): {exc}",
                    transient=True,
                ) from exc

            if response.status == 404 and not_found_ok:
                return None
            if 200 <= response.status < 300:
                try:
                    return self._decode_json(
                        response, f"Riot API ({method} {path})"
                    )
                except RiotRequestError:
                    # Some mutation endpoints return a 2xx with a non-JSON
                    # body (for example an empty proxy page). The request
                    # itself succeeded, so callers may opt out of parsing.
                    if tolerate_invalid_json:
                        return None
                    raise

            code, message = _parse_error_body(response.text)

            if response.status in (401, 403) and not refreshed_auth:
                refreshed_auth = True
                self._refresh_glz_auth()
                continue

            # The MMR endpoint can reject a cached RSO access token with a
            # 400 BAD_CLAIMS response instead of the usual 401/403. Refresh
            # once from the local Riot Client, then retry with its current
            # session credentials.
            if (
                response.status == 400
                and (code or "").upper() == "BAD_CLAIMS"
                and "RSO Access Token" in (message or "")
                and not refreshed_auth
            ):
                refreshed_auth = True
                self._refresh_glz_auth()
                continue

            # A VALORANT patch can invalidate the cached client version while
            # ValoGuard keeps running. Re-resolve it once and retry.
            version_related = "VERSION" in (code or "").upper() or "version" in (
                message or ""
            ).lower()
            if (
                not refreshed_version
                and version_related
                and response.status in (400, 403)
            ):
                refreshed_version = True
                try:
                    self._refresh_version()
                except RiotError:
                    pass
                else:
                    continue

            transient = response.status in (408, 425, 429) or response.status >= 500
            parts = [f"HTTP {response.status}"]
            if code:
                parts.append(f"[{code}]")
            if message:
                parts.append(message)
            raise RiotRequestError(
                f"Riot API error on {method} {path}: {' '.join(parts)}",
                status=response.status,
                code=code,
                transient=transient,
            )

    def get_party(self) -> Party | None:
        self._ensure_glz()
        player = self._api_request(
            "glz", "GET", f"/parties/v1/players/{self._puuid}", not_found_ok=True
        )
        if not isinstance(player, dict):
            return None
        party_id = _str_or_none(player.get("CurrentPartyID"))
        if not party_id:
            return None
        data = self._api_request(
            "glz", "GET", f"/parties/v1/parties/{party_id}", not_found_ok=True
        )
        if data is None:
            return None
        return parse_party(data, self._puuid)

    def _parse_party_mutation(self, data, party_id: str) -> Party | None:
        """Parse a party mutation response, tolerating empty/partial 2xx bodies.

        Party_ChangeQueue and Party_EnterMatchmakingQueue are documented to
        return a party, but live responses can be empty or omit fields. The
        mutation itself already succeeded, so an unparseable body is not an
        error; callers that need current party state should re-read it with
        get_party().
        """
        if not isinstance(data, dict):
            return None
        try:
            return parse_party(data, self._puuid)
        except RiotRequestError:
            return None

    def set_party_queue(self, party_id: str, queue_id: str) -> Party | None:
        data = self._api_request(
            "glz",
            "POST",
            f"/parties/v1/parties/{party_id}/queue",
            body={"queueID": queue_id},
            tolerate_invalid_json=True,
        )
        return self._parse_party_mutation(data, party_id)

    def join_queue(self, party_id: str) -> Party | None:
        data = self._api_request(
            "glz",
            "POST",
            f"/parties/v1/parties/{party_id}/matchmaking/join",
            body={},
            tolerate_invalid_json=True,
        )
        return self._parse_party_mutation(data, party_id)

    def get_coregame_match_id(self) -> str | None:
        self._ensure_glz()
        data = self._api_request(
            "glz", "GET", f"/core-game/v1/players/{self._puuid}", not_found_ok=True
        )
        if not isinstance(data, dict):
            return None
        return _str_or_none(data.get("MatchID"))

    def get_pregame_match(self) -> PregameInfo | None:
        self._ensure_glz()
        player = self._api_request(
            "glz", "GET", f"/pregame/v1/players/{self._puuid}", not_found_ok=True
        )
        if not isinstance(player, dict):
            return None
        match_id = _str_or_none(player.get("MatchID"))
        if not match_id:
            return None
        data = self._api_request(
            "glz",
            "GET",
            f"/pregame/v1/matches/{match_id}",
            not_found_ok=True,
        )
        if data is None:
            return None
        return parse_pregame(data, self._puuid, fallback_match_id=match_id)

    def select_agent(self, match_id: str, agent_id: str):
        return self._api_request(
            "glz",
            "POST",
            f"/pregame/v1/matches/{match_id}/select/{agent_id}",
            body={},
        )

    def lock_agent(self, match_id: str, agent_id: str):
        return self._api_request(
            "glz",
            "POST",
            f"/pregame/v1/matches/{match_id}/lock/{agent_id}",
            body={},
        )

    def _load_agent_catalog_once(self):
        if self._agent_catalog_attempted:
            return
        self._agent_catalog_attempted = True
        try:
            response = self._transport.request(
                "GET",
                VALORANT_API_AGENTS_URL,
                headers={"Accept": "application/json", "User-Agent": "ValoGuard/3"},
                timeout=min(self._timeout, 4.0),
                verify=True,
            )
            if response.status != 200:
                return
            payload = json.loads(response.text)
        except (TransportError, ValueError):
            return
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            return
        for agent in data:
            if not isinstance(agent, dict):
                continue
            agent_id = _str_or_none(agent.get("uuid"))
            name = _str_or_none(agent.get("displayName"))
            if agent_id and name:
                self._agent_names[agent_id.lower()] = name

    def agent_name(self, agent_id: str) -> str:
        key = (agent_id or "").lower()
        return self._agent_names.get(key) or f"Agent {key[:8] or 'unknown'}"

    def get_owned_agents(self, force=False) -> list[Agent]:
        self._ensure_glz()
        now = time.monotonic()
        if (
            not force
            and self._owned_agents_cache is not None
            and (now - self._owned_agents_cache_at) < OWNED_AGENTS_CACHE_SECONDS
        ):
            return list(self._owned_agents_cache)

        data = self._api_request(
            "pd", "GET", f"/store/v1/entitlements/{self._puuid}/{AGENT_ITEM_TYPE}"
        )
        entitlements = data.get("Entitlements") if isinstance(data, dict) else None
        if not isinstance(entitlements, list):
            raise RiotRequestError(
                "Riot API returned an invalid agent entitlement response.", transient=True
            )

        owned_ids = []
        for entry in entitlements:
            if not isinstance(entry, dict):
                continue
            item_id = _str_or_none(entry.get("ItemID") or entry.get("ItemId"))
            if item_id:
                item_id = item_id.lower()
                if item_id not in owned_ids:
                    owned_ids.append(item_id)

        if owned_ids and any(item_id not in self._agent_names for item_id in owned_ids):
            self._load_agent_catalog_once()

        agents = [Agent(id=item_id, name=self.agent_name(item_id)) for item_id in owned_ids]
        if agents:
            self._owned_agents_cache = agents
            self._owned_agents_cache_at = now
        return list(agents)

    def get_current_competitive_season(self, force=False) -> str | None:
        """Return the active competitive Act UUID from valorant-api.com.

        Best-effort: returns ``None`` on network/parse failures so callers can
        fall back to the latest competitive update. Successful lookups are
        cached briefly because an Act lasts weeks.
        """
        now = time.monotonic()
        if (
            not force
            and self._competitive_season_id
            and (now - self._competitive_season_cache_at)
            < COMPETITIVE_SEASON_CACHE_SECONDS
        ):
            return self._competitive_season_id
        try:
            response = self._transport.request(
                "GET",
                VALORANT_API_SEASONS_URL,
                headers={"Accept": "application/json", "User-Agent": "ValoGuard/3"},
                timeout=min(self._timeout, 5.0),
                verify=True,
            )
        except TransportError:
            return None
        if response.status != 200:
            return None
        try:
            payload = json.loads(response.text)
        except ValueError:
            return None
        season_id = parse_active_competitive_season(payload)
        if season_id:
            self._competitive_season_id = season_id
            self._competitive_season_cache_at = now
        return season_id

    def get_mmr(self, current_season_id=None) -> PlayerMmr:
        """Fetch the player's current competitive rank (read-only PD call)."""
        self._ensure_glz()
        if current_season_id is None:
            try:
                current_season_id = self.get_current_competitive_season()
            except Exception:
                current_season_id = None
        data = self._api_request("pd", "GET", f"/mmr/v1/players/{self._puuid}")
        return parse_mmr(data, current_season_id=current_season_id)
