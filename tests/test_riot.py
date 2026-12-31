"""Tests for the stdlib-only Riot/VALORANT API client."""

import base64
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import riot  # noqa: E402
from riot import (  # noqa: E402
    AGENT_ITEM_TYPE,
    CLIENT_PLATFORM,
    COMPETITIVE_TIER_MAX,
    COMPETITIVE_TIER_MIN,
    COMPETITIVE_TIER_NAMES,
    Agent,
    HttpResponse,
    Lockfile,
    PlayerMmr,
    RiotClient,
    RiotError,
    RiotRequestError,
    RiotUnavailable,
    TransportError,
    agent_user_agent,
    competitive_tier_name,
    list_competitive_tiers,
    normalize_region,
    parse_active_competitive_season,
    parse_deployment,
    parse_lockfile,
    parse_mmr,
    parse_party,
    parse_pregame,
    parse_presence,
    read_lockfile,
    region_and_shard,
)

PUUID = "256d1d36-2846-534c-a5ca-9e6ac1b23285"
PARTY_ID = "3291577f-68e4-472f-aa8f-a03065ae8698"
MATCH_ID = "8acd9f08-b651-41d3-bcad-449c3edf0c18"
CHAMBER = "22697a3d-45bf-8dd7-4fec-84a9e28c69d7"
RAZE = "f94c3b30-42be-e959-889c-5aa313dba261"
HUSH = "ddd5a15c-4fbe-42fa-3789-11a55ca5ee04"
JETT = "add6443a-41bd-e414-f6ad-e58d267f4e95"
UNKNOWN_AGENT = "11111111-2222-3333-4444-555555555555"
VERSION = "release-13.11-shipping-8-6022148"
SEASON_ID = "d816f426-48ea-f052-117f-9697a155b319"
OLD_SEASON_ID = "8102cd81-43a0-d0d7-bd59-47b8fe9bed1b"


def b64(obj) -> str:
    if not isinstance(obj, str):
        obj = json.dumps(obj)
    return base64.b64encode(obj.encode("utf-8")).decode("ascii")


def presence_payload(private=None, packed=None, puuid=PUUID, product="valorant"):
    entry = {
        "puuid": puuid,
        "product": product,
        "state": "mobile",
        "packedData": packed if packed is not None else b64({"player": {"state": "menus"}}),
    }
    if private is not None:
        entry["private"] = b64(private) if not isinstance(private, str) else private
    return {"presences": [entry]}


def party_payload(
    state="DEFAULT",
    is_owner=True,
    ready=True,
    queue="swiftplay",
    eligible=("unrated", "swiftplay"),
    members=None,
):
    if members is None:
        members = [
            {"Subject": PUUID, "IsOwner": is_owner, "IsReady": ready},
        ]
    return {
        "ID": PARTY_ID,
        "State": state,
        "Members": members,
        "MatchmakingData": {"QueueID": queue},
        "EligibleQueues": list(eligible),
    }


def pregame_payload(players=None, match_id=MATCH_ID, ally_team_id="ally"):
    if players is None:
        players = [
            {
                "Subject": PUUID,
                "CharacterID": "",
                "CharacterSelectionState": "unselected",
            }
        ]
    return {
        "ID": match_id,
        "AllyTeam": {"TeamID": ally_team_id, "Players": players},
    }


def mmr_payload(
    season_id=SEASON_ID,
    tier=15,
    rr=42,
    latest=None,
    include_entry=True,
    season_info=None,
):
    seasonal = {}
    if season_info is not None:
        seasonal = season_info
    elif include_entry:
        seasonal[season_id] = {
            "SeasonID": season_id,
            "NumberOfWins": 10,
            "NumberOfGames": 20,
            "Rank": tier,
            "CompetitiveTier": tier,
            "RankedRating": rr,
        }
    payload = {
        "Version": 1,
        "Subject": PUUID,
        "QueueSkills": {"competitive": {"SeasonalInfoBySeasonID": seasonal}},
    }
    if latest is not None:
        payload["LatestCompetitiveUpdate"] = latest
    return payload


def latest_payload(season_id=SEASON_ID, tier=15, rr=42):
    return {
        "MatchID": MATCH_ID,
        "SeasonID": season_id,
        "TierAfterUpdate": tier,
        "RankedRatingAfterUpdate": rr,
        "AFKPenalty": 0,
    }


def seasons_payload():
    return {
        "status": 200,
        "data": [
            {
                "uuid": "episode-parent",
                "displayName": "EPISODE",
                "type": "EAresSeasonType::Episode",
                "startTime": "2026-01-01T00:00:00Z",
                "endTime": "2027-01-01T00:00:00Z",
            },
            {
                "uuid": OLD_SEASON_ID,
                "displayName": "ACT V",
                "type": "EAresSeasonType::Act",
                "startTime": "2026-08-19T00:00:00Z",
                "endTime": "2026-10-14T00:00:00Z",
            },
            {
                "uuid": SEASON_ID,
                "displayName": "ACT VI",
                "type": "EAresSeasonType::Act",
                "startTime": "2026-10-14T00:00:00Z",
                "endTime": "2027-01-06T00:00:00Z",
            },
        ],
    }


class FakeTransport:
    def __init__(self, router=None):
        self.requests = []
        self.router = router

    def request(self, method, url, headers=None, body=None, timeout=6.0, verify=True):
        entry = {
            "method": method,
            "url": url,
            "headers": dict(headers or {}),
            "body": body,
            "verify": verify,
        }
        self.requests.append(entry)
        if self.router is None:
            raise AssertionError(f"unexpected request {method} {url}")
        result = self.router(method, url, entry)
        if result is None:
            raise AssertionError(f"unhandled request {method} {url}")
        if isinstance(result, Exception):
            raise result
        return result


def ok(data):
    return HttpResponse(200, json.dumps(data))


def err(status, code="ERR", message="boom"):
    return HttpResponse(status, json.dumps({"httpStatus": status, "errorCode": code, "message": message}))


def decode_body(entry):
    return json.loads(json.dumps(entry["body"]))


class ParseHelperTests(unittest.TestCase):
    def test_lockfile_parsing(self):
        lock = parse_lockfile("Riot Client:1234:54321:secret:https")
        self.assertEqual(
            lock, Lockfile("Riot Client", 1234, 54321, "secret", "https")
        )

    def test_lockfile_parsing_preserves_colons_in_password(self):
        lock = parse_lockfile("Riot Client:1:2:abc:def:https")
        self.assertEqual(lock.password, "abc:def")

    def test_lockfile_rejects_malformed(self):
        for raw in ("", "a:b:c", "Riot:notint:123:pw:https", "Riot:1:0:pw:https",
                    "Riot:1:99999:pw:https", "Riot:1:10::https", "Riot:1:10:pw:ftp",
                    "Riot:-1:10:pw:https"):
            with self.assertRaises(ValueError, msg=raw):
                parse_lockfile(raw)

    def test_read_lockfile_explicit_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lockfile"
            path.write_text("Riot Client:42:54321:pw:https", encoding="utf-8")
            lock = read_lockfile(path)
            self.assertEqual(lock.port, 54321)
            self.assertEqual(lock.pid, 42)

    def test_read_lockfile_missing_raises_unavailable(self):
        with self.assertRaises(RiotUnavailable):
            read_lockfile(Path(tempfile.gettempdir()) / "definitely-missing-lockfile-xyz")

    def test_region_normalization(self):
        self.assertEqual(normalize_region("na"), "na")
        self.assertEqual(normalize_region("NA1"), "na")
        self.assertEqual(normalize_region("EUW1"), "eu")
        self.assertEqual(normalize_region("EUNE"), "eu")
        self.assertEqual(normalize_region("BR1"), "br")
        self.assertEqual(normalize_region("LA1"), "latam")
        self.assertEqual(normalize_region("NA"), "na")
        self.assertEqual(normalize_region("OC1"), "ap")
        self.assertEqual(normalize_region("JP1"), "ap")
        self.assertEqual(normalize_region("KR"), "kr")
        self.assertEqual(normalize_region("pbe"), "pbe")
        self.assertIsNone(normalize_region(""))
        self.assertIsNone(normalize_region(None))
        self.assertIsNone(normalize_region("mars1"))

    def test_region_and_shard_overrides(self):
        self.assertEqual(region_and_shard("na"), ("na", "na"))
        self.assertEqual(region_and_shard("eu"), ("eu", "eu"))
        self.assertEqual(region_and_shard("latam"), ("latam", "na"))
        self.assertEqual(region_and_shard("br"), ("br", "na"))
        self.assertEqual(region_and_shard("kr"), ("kr", "kr"))
        self.assertEqual(region_and_shard("pbe"), ("na", "pbe"))
        with self.assertRaises(RiotUnavailable):
            region_and_shard("unknown")

    def test_parse_deployment(self):
        sessions = {
            "abc": {
                "productId": "valorant",
                "launchConfiguration": {
                    "arguments": [
                        "-ares-deployment=na",
                        "-config-endpoint=https://shared.na.a.pvp.net",
                    ]
                },
            },
            "def": {"productId": "league_of_legends", "launchConfiguration": {"arguments": ["-ares-deployment=eu"]}},
        }
        self.assertEqual(parse_deployment(sessions), "na")
        self.assertIsNone(parse_deployment({}))
        self.assertIsNone(parse_deployment([]))
        self.assertIsNone(parse_deployment(None))
        self.assertIsNone(
            parse_deployment(
                {"x": {"productId": "valorant", "launchConfiguration": {"arguments": ["--other"]}}}
            )
        )

    def test_agent_user_agent(self):
        self.assertEqual(
            agent_user_agent("release-13.11-shipping-8-6022148"),
            "ShooterGame/13 Windows/10.0.19043.1.256.64bit",
        )
        self.assertEqual(
            agent_user_agent("release-9.0-shipping-1-1"),
            "ShooterGame/9 Windows/10.0.19043.1.256.64bit",
        )
        self.assertEqual(
            agent_user_agent(""),
            "ShooterGame/13 Windows/10.0.19043.1.256.64bit",
        )


class ParsePresenceTests(unittest.TestCase):
    def test_full_private_presence(self):
        private = {
            "matchPresenceData": {
                "sessionLoopState": "PREGAME",
                "queueId": "swiftplay",
                "matchMap": "/Game/Maps/Ascent/Ascent",
            },
            "partyPresenceData": {
                "partyId": PARTY_ID,
                "partyState": "matchmaking",
                "isPartyOwner": True,
                "partySize": 2,
                "partyOwnerSessionLoopState": "PREGAME",
            },
        }
        presence = parse_presence(presence_payload(private=private), PUUID)
        self.assertEqual(presence.loop_state, "PREGAME")
        self.assertEqual(presence.queue_id, "swiftplay")
        self.assertEqual(presence.match_map, "/Game/Maps/Ascent/Ascent")
        self.assertEqual(presence.party_id, PARTY_ID)
        self.assertEqual(presence.party_state, "MATCHMAKING")
        self.assertIs(presence.is_party_owner, True)
        self.assertEqual(presence.party_size, 2)
        self.assertEqual(presence.party_owner_loop_state, "PREGAME")

    def test_missing_private_uses_packed_state(self):
        payload = presence_payload(
            private=None, packed=b64({"player": {"state": "menus"}})
        )
        presence = parse_presence(payload, PUUID)
        self.assertEqual(presence.loop_state, "MENUS")
        self.assertIsNone(presence.queue_id)
        self.assertIsNone(presence.party_state)

    def test_invalid_private_base64_falls_back(self):
        payload = presence_payload(private="!!!not-base64!!!")
        presence = parse_presence(payload, PUUID)
        self.assertEqual(presence.loop_state, "MENUS")

    def test_empty_private_loop_state_falls_back_to_packed(self):
        private = {"matchPresenceData": {"sessionLoopState": ""}}
        presence = parse_presence(
            presence_payload(private=private, packed=b64({"player": {"state": "ingame"}})),
            PUUID,
        )
        self.assertEqual(presence.loop_state, "INGAME")

    def test_no_matching_presence_is_offline(self):
        payload = {"presences": [{"puuid": "someone-else", "product": "valorant"}]}
        self.assertEqual(parse_presence(payload, PUUID).loop_state, "OFFLINE")

    def test_other_product_ignored(self):
        payload = presence_payload(private={"matchPresenceData": {"sessionLoopState": "INGAME"}}, product="league_of_legends")
        self.assertEqual(parse_presence(payload, PUUID).loop_state, "OFFLINE")

    def test_invalid_payload_raises_transient_error(self):
        for payload in (None, {}, {"presences": "nope"}):
            with self.assertRaises(RiotRequestError) as ctx:
                parse_presence(payload, PUUID)
            self.assertTrue(ctx.exception.transient)

    def test_non_dict_private_falls_back(self):
        presence = parse_presence(presence_payload(private=b64([1, 2, 3])), PUUID)
        self.assertEqual(presence.loop_state, "MENUS")

    def test_invalid_types_in_private_are_ignored(self):
        private = {
            "matchPresenceData": {"sessionLoopState": "ingame", "queueId": "  "},
            "partyPresenceData": {"partySize": "3", "isPartyOwner": "yes", "partyState": ""},
        }
        presence = parse_presence(presence_payload(private=private), PUUID)
        self.assertEqual(presence.loop_state, "INGAME")
        self.assertIsNone(presence.queue_id)
        self.assertIsNone(presence.party_size)
        self.assertIsNone(presence.is_party_owner)
        self.assertIsNone(presence.party_state)


class ParsePartyTests(unittest.TestCase):
    def test_parse_party_owner(self):
        party = parse_party(party_payload(), PUUID)
        self.assertEqual(party.id, PARTY_ID)
        self.assertEqual(party.state, "DEFAULT")
        self.assertEqual(party.queue_id, "swiftplay")
        self.assertTrue(party.is_owner)
        self.assertTrue(party.members_ready)
        self.assertEqual(party.member_count, 1)
        self.assertEqual(party.eligible_queues, ("unrated", "swiftplay"))

    def test_parse_party_multi_member_not_ready(self):
        members = [
            {"Subject": PUUID, "IsOwner": False, "IsReady": True},
            {"Subject": "other", "IsOwner": True, "IsReady": False},
        ]
        party = parse_party(party_payload(members=members), PUUID)
        self.assertFalse(party.is_owner)
        self.assertFalse(party.members_ready)
        self.assertEqual(party.member_count, 2)

    def test_parse_party_missing_self_is_transient_error(self):
        members = [{"Subject": "other", "IsOwner": True, "IsReady": True}]
        with self.assertRaises(RiotRequestError) as ctx:
            parse_party(party_payload(members=members), PUUID)
        self.assertTrue(ctx.exception.transient)

    def test_parse_party_invalid_payload(self):
        for bad in (None, [], {"State": "DEFAULT"}):
            with self.assertRaises(RiotRequestError):
                parse_party(bad, PUUID)

    def test_parse_party_missing_matchmaking_data(self):
        data = party_payload()
        data.pop("MatchmakingData")
        party = parse_party(data, PUUID)
        self.assertIsNone(party.queue_id)
        self.assertEqual(party.eligible_queues, ("unrated", "swiftplay"))

    def test_parse_party_missing_matchmaking_and_eligible(self):
        data = party_payload()
        data.pop("MatchmakingData")
        data.pop("EligibleQueues")
        party = parse_party(data, PUUID)
        self.assertIsNone(party.queue_id)
        self.assertEqual(party.eligible_queues, ())


class ParsePregameTests(unittest.TestCase):
    def test_taken_excludes_self_and_unselected(self):
        players = [
            {"Subject": PUUID, "CharacterID": RAZE, "CharacterSelectionState": "selected"},
            {"Subject": "a", "CharacterID": CHAMBER, "CharacterSelectionState": "locked"},
            {"Subject": "b", "CharacterID": HUSH, "CharacterSelectionState": "selected"},
            {"Subject": "c", "CharacterID": JETT, "CharacterSelectionState": "unselected"},
            {"Subject": "d", "CharacterID": "", "CharacterSelectionState": "locked"},
        ]
        info = parse_pregame(pregame_payload(players=players), PUUID)
        self.assertEqual(info.match_id, MATCH_ID)
        self.assertEqual(info.self_agent_id, RAZE)
        self.assertEqual(info.self_state, "selected")
        self.assertEqual(info.taken_agent_ids, frozenset({CHAMBER, HUSH}))
        self.assertNotIn(RAZE, info.taken_agent_ids)
        self.assertNotIn(JETT, info.taken_agent_ids)

    def test_self_locked(self):
        players = [
            {"Subject": PUUID, "CharacterID": CHAMBER, "CharacterSelectionState": "locked"}
        ]
        info = parse_pregame(pregame_payload(players=players), PUUID)
        self.assertEqual(info.self_state, "locked")
        self.assertEqual(info.self_agent_id, CHAMBER)

    def test_teams_fallback_when_ally_players_missing(self):
        data = {
            "ID": MATCH_ID,
            "AllyTeam": {"TeamID": "ally"},
            "Teams": [
                {"TeamID": "enemy", "Players": [{"Subject": "x", "CharacterID": CHAMBER, "CharacterSelectionState": "locked"}]},
                {"TeamID": "ally", "Players": [{"Subject": PUUID, "CharacterID": "", "CharacterSelectionState": "unselected"}]},
            ],
        }
        info = parse_pregame(data, PUUID)
        self.assertEqual(info.self_state, "unselected")
        self.assertEqual(info.taken_agent_ids, frozenset())

    def test_fallback_match_id(self):
        info = parse_pregame({"AllyTeam": {"Players": []}}, PUUID, fallback_match_id="abc")
        self.assertEqual(info.match_id, "abc")
        self.assertEqual(info.self_state, "")
        self.assertEqual(info.taken_agent_ids, frozenset())

    def test_missing_match_id_raises(self):
        with self.assertRaises(RiotRequestError):
            parse_pregame({"AllyTeam": {"Players": []}}, PUUID)

    def test_invalid_payload_raises(self):
        with self.assertRaises(RiotRequestError):
            parse_pregame(None, PUUID)


class ParseMmrAndSeasonTests(unittest.TestCase):
    def test_competitive_tier_names(self):
        self.assertEqual(COMPETITIVE_TIER_MIN, 3)
        self.assertEqual(COMPETITIVE_TIER_MAX, 27)
        self.assertEqual(len(COMPETITIVE_TIER_NAMES), 25)
        self.assertEqual(competitive_tier_name(3), "Iron 1")
        self.assertEqual(competitive_tier_name(5), "Iron 3")
        self.assertEqual(competitive_tier_name(6), "Bronze 1")
        self.assertEqual(competitive_tier_name(12), "Gold 1")
        self.assertEqual(competitive_tier_name(15), "Platinum 1")
        self.assertEqual(competitive_tier_name(21), "Ascendant 1")
        self.assertEqual(competitive_tier_name(26), "Immortal 3")
        self.assertEqual(competitive_tier_name(27), "Radiant")
        for unranked in (0, 1, 2, 28, -1, None, "15", True):
            self.assertEqual(competitive_tier_name(unranked), "Unranked")
        tiers = list_competitive_tiers()
        self.assertEqual([item["tier"] for item in tiers], list(range(3, 28)))
        self.assertEqual(tiers[0]["name"], "Iron 1")
        self.assertEqual(tiers[-1]["name"], "Radiant")

    def test_parse_mmr_current_season_entry(self):
        mmr = parse_mmr(mmr_payload(tier=15, rr=42), current_season_id=SEASON_ID)
        self.assertEqual(mmr.tier, 15)
        self.assertEqual(mmr.ranked_rating, 42)
        self.assertEqual(mmr.season_id, SEASON_ID)
        self.assertTrue(mmr.known)
        self.assertTrue(mmr.is_ranked)
        self.assertEqual(mmr.tier_name, "Platinum 1")
        self.assertEqual(mmr.label, "Platinum 1 (42 RR)")

    def test_parse_mmr_unranked_current_season(self):
        payload = mmr_payload()
        payload["QueueSkills"]["competitive"]["SeasonalInfoBySeasonID"][SEASON_ID][
            "CompetitiveTier"
        ] = 0
        mmr = parse_mmr(payload, current_season_id=SEASON_ID)
        self.assertTrue(mmr.known)
        self.assertFalse(mmr.is_ranked)
        self.assertEqual(mmr.tier_name, "Unranked")
        self.assertEqual(mmr.label, "Unranked")

    def test_new_act_without_entry_is_unranked_even_with_old_latest(self):
        old_latest = latest_payload(season_id=OLD_SEASON_ID, tier=15, rr=42)
        payload = mmr_payload(
            season_id=OLD_SEASON_ID,
            tier=15,
            rr=42,
            latest=old_latest,
        )
        mmr = parse_mmr(payload, current_season_id=SEASON_ID)
        self.assertTrue(mmr.known)
        self.assertFalse(mmr.is_ranked)
        self.assertEqual(mmr.tier, 0)
        self.assertEqual(mmr.season_id, SEASON_ID)

    def test_latest_update_used_when_entry_missing_for_same_season(self):
        payload = mmr_payload(
            include_entry=False,
            latest=latest_payload(season_id=SEASON_ID, tier=12, rr=7),
        )
        mmr = parse_mmr(payload, current_season_id=SEASON_ID)
        self.assertTrue(mmr.known)
        self.assertTrue(mmr.is_ranked)
        self.assertEqual(mmr.tier, 12)
        self.assertEqual(mmr.ranked_rating, 7)
        self.assertEqual(mmr.tier_name, "Gold 1")

    def test_latest_update_fallback_without_season_lookup(self):
        payload = mmr_payload(
            include_entry=False,
            latest=latest_payload(season_id=OLD_SEASON_ID, tier=21, rr=55),
        )
        mmr = parse_mmr(payload, current_season_id=None)
        self.assertTrue(mmr.known)
        self.assertEqual(mmr.season_id, OLD_SEASON_ID)
        self.assertEqual(mmr.tier, 21)
        self.assertEqual(mmr.ranked_rating, 55)
        self.assertEqual(mmr.tier_name, "Ascendant 1")

    def test_seasonal_entries_without_season_id_are_unknown(self):
        payload = mmr_payload(tier=15, rr=42)
        mmr = parse_mmr(payload, current_season_id=None)
        self.assertFalse(mmr.known)
        self.assertEqual(mmr.tier_name, "Unknown")
        self.assertEqual(mmr.label, "Unknown")
        self.assertFalse(mmr.is_ranked)

    def test_empty_mmr_is_known_unranked(self):
        mmr = parse_mmr({}, current_season_id=None)
        self.assertTrue(mmr.known)
        self.assertFalse(mmr.is_ranked)
        self.assertEqual(mmr.tier, 0)

    def test_invalid_values_are_sanitized(self):
        payload = {
            "QueueSkills": {
                "competitive": {
                    "SeasonalInfoBySeasonID": {
                        SEASON_ID: {"CompetitiveTier": "15", "RankedRating": -5}
                    }
                }
            }
        }
        mmr = parse_mmr(payload, current_season_id=SEASON_ID)
        self.assertEqual(mmr.tier, 0)
        self.assertEqual(mmr.ranked_rating, 0)
        payload["QueueSkills"]["competitive"]["SeasonalInfoBySeasonID"][SEASON_ID] = {
            "CompetitiveTier": 12,
            "RankedRating": 7,
        }
        mmr = parse_mmr(payload, current_season_id=SEASON_ID)
        self.assertEqual(mmr.tier, 12)
        self.assertEqual(mmr.ranked_rating, 7)

    def test_parse_mmr_invalid_payload_is_transient_error(self):
        for bad in (None, [], "nope", 5):
            with self.assertRaises(RiotRequestError) as ctx:
                parse_mmr(bad)
            self.assertTrue(ctx.exception.transient)

    def test_parse_active_competitive_season(self):
        payload = seasons_payload()
        inside = datetime(2026, 12, 30, tzinfo=timezone.utc)
        self.assertEqual(parse_active_competitive_season(payload, now=inside), SEASON_ID)
        before_old = datetime(2026, 8, 19, tzinfo=timezone.utc)
        self.assertEqual(
            parse_active_competitive_season(payload, now=before_old), OLD_SEASON_ID
        )
        gap = datetime(2026, 10, 14, tzinfo=timezone.utc)
        self.assertEqual(parse_active_competitive_season(payload, now=gap), SEASON_ID)
        after = datetime(2027, 2, 1, tzinfo=timezone.utc)
        self.assertIsNone(parse_active_competitive_season(payload, now=after))
        # Naive datetimes are treated as UTC.
        self.assertEqual(
            parse_active_competitive_season(
                payload, now=datetime(2026, 12, 30, 12, 0)
            ),
            SEASON_ID,
        )

    def test_parse_active_competitive_season_ignores_invalid_entries(self):
        payload = {
            "data": [
                "nope",
                {"uuid": "x", "type": "EAresSeasonType::Act"},
                {
                    "uuid": "bad-time",
                    "type": "EAresSeasonType::Act",
                    "startTime": "nope",
                    "endTime": "2027-01-01T00:00:00Z",
                },
                {
                    "uuid": "episode",
                    "type": "EAresSeasonType::Episode",
                    "startTime": "2026-01-01T00:00:00Z",
                    "endTime": "2027-01-01T00:00:00Z",
                },
                {
                    "uuid": "good",
                    "type": "EAresSeasonType::Act",
                    "startTime": "2026-01-01T00:00:00Z",
                    "endTime": "2027-01-01T00:00:00Z",
                },
            ]
        }
        self.assertEqual(
            parse_active_competitive_season(
                payload, now=datetime(2026, 6, 1, tzinfo=timezone.utc)
            ),
            "good",
        )
        for bad in (None, [], {}, {"data": "nope"}):
            self.assertIsNone(parse_active_competitive_season(bad))


class RiotClientTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="valoguard-riot-")
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.lockfile = self.tmp_path / "lockfile"
        self.lockfile.write_text("Riot Client:99:54321:lock-secret:https", encoding="utf-8")
        self.local_auth = "Basic " + base64.b64encode(b"riot:lock-secret").decode("ascii")
        self.routes = {}
        self.transport = FakeTransport(self._route)
        self.version_calls = 0
        self.version_value = VERSION
        self.sessions = {
            "s1": {
                "productId": "valorant",
                "launchConfiguration": {
                    "arguments": ["-ares-deployment=na", "-config-endpoint=https://shared.na.a.pvp.net"]
                },
            }
        }
        self.presence = presence_payload(
            private={
                "matchPresenceData": {"sessionLoopState": "INGAME", "queueId": "swiftplay"},
                "partyPresenceData": {"partyId": PARTY_ID, "partyState": "DEFAULT", "isPartyOwner": True, "partySize": 1},
            }
        )
        self.party = party_payload(is_owner=True, queue="swiftplay")
        self.pregame = pregame_payload(
            players=[
                {"Subject": PUUID, "CharacterID": "", "CharacterSelectionState": "unselected"},
                {"Subject": "tm", "CharacterID": CHAMBER, "CharacterSelectionState": "locked"},
            ]
        )
        self.entitlements = [CHAMBER, RAZE, HUSH]
        self.agents_catalog = None
        self.mmr = mmr_payload(tier=15, rr=42)
        self.seasons = seasons_payload()
        self.token_sequence = []
        self.token_calls = 0
        self.override = {}

    def _version_provider(self):
        self.version_calls += 1
        if isinstance(self.version_value, Exception):
            raise self.version_value
        return self.version_value

    def _route(self, method, url, entry):
        if (method, url) in self.override:
            result = self.override[(method, url)]
            return result(method, url, entry) if callable(result) else result
        local = "https://127.0.0.1:54321"
        if url.startswith(local):
            self.assertEqual(entry["headers"].get("Authorization"), self.local_auth)
            self.assertFalse(entry["verify"])
            path = url[len(local):]
            if path == "/chat/v1/session":
                return ok({"puuid": PUUID, "region": "br1"})
            if path == "/chat/v4/presences":
                return ok(self.presence)
            if path == "/entitlements/v1/token":
                self.token_calls += 1
                if self.token_sequence:
                    access, entitlement = self.token_sequence.pop(0)
                else:
                    access, entitlement = "access-token", "ent-token"
                return ok({"accessToken": access, "token": entitlement, "subject": PUUID})
            if path == "/product-session/v1/external-sessions":
                return ok(self.sessions)
            if path == "/riotclient/region-locale":
                return ok({"region": "NA1", "webRegion": "na"})
            return err(404, "NOT_FOUND")
        glz = "https://glz-na-1.na.a.pvp.net"
        pd = "https://pd.na.a.pvp.net"
        if url.startswith(glz):
            h = entry["headers"]
            self.assertEqual(h.get("X-Riot-ClientPlatform"), CLIENT_PLATFORM)
            self.assertEqual(h.get("User-Agent"), agent_user_agent(VERSION))
            path = url[len(glz):]
            if path == f"/parties/v1/players/{PUUID}":
                return ok({"CurrentPartyID": PARTY_ID})
            if path == f"/parties/v1/parties/{PARTY_ID}":
                return ok(self.party)
            if path == f"/parties/v1/parties/{PARTY_ID}/queue":
                return ok(self.party)
            if path == f"/parties/v1/parties/{PARTY_ID}/matchmaking/join":
                return ok(self.party)
            if path == f"/core-game/v1/players/{PUUID}":
                return ok({"MatchID": MATCH_ID})
            if path == f"/pregame/v1/players/{PUUID}":
                return ok({"MatchID": MATCH_ID})
            if path == f"/pregame/v1/matches/{MATCH_ID}":
                return ok(self.pregame)
            if path.startswith(f"/pregame/v1/matches/{MATCH_ID}/select/"):
                return ok({"ID": MATCH_ID})
            if path.startswith(f"/pregame/v1/matches/{MATCH_ID}/lock/"):
                return ok({"ID": MATCH_ID})
            return err(404, "RESOURCE_NOT_FOUND", "resource not found")
        if url.startswith(pd):
            path = url[len(pd):]
            if path == f"/store/v1/entitlements/{PUUID}/{AGENT_ITEM_TYPE}":
                return ok({"Entitlements": [{"TypeID": AGENT_ITEM_TYPE, "ItemID": i} for i in self.entitlements]})
            if path == f"/mmr/v1/players/{PUUID}":
                return ok(self.mmr)
            return err(404, "RESOURCE_NOT_FOUND")
        if url == riot.VALORANT_API_VERSION_URL:
            return ok({"data": {"branch": "release-13.11", "buildVersion": "8", "version": "13.11.00.6022148", "riotClientVersion": VERSION}})
        if url == riot.VALORANT_API_AGENTS_URL:
            return ok({"data": self.agents_catalog or []})
        if url == riot.VALORANT_API_SEASONS_URL:
            return ok(self.seasons)
        return None

    def make_client(self, **kwargs):
        params = dict(
            lockfile_path=self.lockfile,
            transport=self.transport,
            version_provider=self._version_provider,
        )
        params.update(kwargs)
        return RiotClient(**params)

    def glz_requests(self):
        return [r for r in self.transport.requests if "pvp.net" in r["url"] and "glz-" in r["url"]]

    # ── local endpoints ──
    def test_get_presence_local(self):
        client = self.make_client()
        presence = client.get_presence()
        self.assertEqual(presence.loop_state, "INGAME")
        self.assertEqual(presence.queue_id, "swiftplay")
        urls = [r["url"] for r in self.transport.requests]
        self.assertEqual(
            urls,
            [
                "https://127.0.0.1:54321/chat/v1/session",
                "https://127.0.0.1:54321/chat/v4/presences",
            ],
        )

    def test_local_auth_failure_rereads_lockfile(self):
        client = self.make_client()
        calls = {"n": 0}

        def first_unauthorized(method, url, entry):
            calls["n"] += 1
            if calls["n"] == 1:
                return err(401, "UNAUTHORIZED")
            return ok({"puuid": PUUID})

        self.override[("GET", "https://127.0.0.1:54321/chat/v1/session")] = first_unauthorized
        self.assertEqual(client._ensure_identity(), PUUID)
        self.assertEqual(calls["n"], 2)

    def test_local_transport_failure_raises_unavailable(self):
        client = self.make_client()
        self.override[("GET", "https://127.0.0.1:54321/chat/v1/session")] = TransportError("refused")
        with self.assertRaises(RiotUnavailable):
            client.get_presence()

    def test_local_server_error_raises_unavailable(self):
        client = self.make_client()
        self.override[("GET", "https://127.0.0.1:54321/chat/v1/session")] = err(500, "BOOM")
        with self.assertRaises(RiotUnavailable):
            client.get_presence()

    def test_missing_lockfile_raises_unavailable(self):
        client = self.make_client(lockfile_path=self.tmp_path / "missing")
        with self.assertRaises(RiotUnavailable):
            client.get_presence()

    # ── region + version discovery ──
    def test_region_from_external_sessions(self):
        client = self.make_client()
        self.assertEqual(client._detect_region(), ("na", "na"))
        urls = [r["url"] for r in self.transport.requests]
        self.assertEqual(urls, ["https://127.0.0.1:54321/product-session/v1/external-sessions"])

    def test_region_falls_back_to_region_locale(self):
        client = self.make_client()
        self.override[("GET", "https://127.0.0.1:54321/product-session/v1/external-sessions")] = err(404, "NOT_FOUND")
        self.assertEqual(client._detect_region(), ("na", "na"))
        urls = [r["url"] for r in self.transport.requests]
        self.assertEqual(
            urls,
            [
                "https://127.0.0.1:54321/product-session/v1/external-sessions",
                "https://127.0.0.1:54321/riotclient/region-locale",
            ],
        )

    def test_region_unsupported_raises(self):
        client = self.make_client()
        self.sessions = {"s1": {"productId": "valorant", "launchConfiguration": {"arguments": ["-ares-deployment=mars"]}}}
        self.override[
            ("GET", "https://127.0.0.1:54321/riotclient/region-locale")
        ] = ok({"region": "MARS1", "webRegion": "mars"})
        with self.assertRaises(RiotUnavailable):
            client._detect_region()

    def test_version_from_shooter_game_log(self):
        log_dir = self.tmp_path / "VALORANT" / "Saved" / "Logs"
        log_dir.mkdir(parents=True)
        (log_dir / "ShooterGame.log").write_text(
            "junk\nLogInit: Display: CI server version: release-13.10-shipping-8-1\n"
            "LogInit: Display: CI server version: " + VERSION + "\n",
            encoding="utf-8",
        )
        client = self.make_client(version_provider=None)
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp_path)}):
            self.assertEqual(client._version_from_log(), VERSION)
            self.assertEqual(client._resolve_client_version(), VERSION)

    def test_version_from_web_direct_and_computed(self):
        client = self.make_client(version_provider=None)
        self.override[("GET", riot.VALORANT_API_VERSION_URL)] = ok({"data": {"riotClientVersion": VERSION}})
        self.assertEqual(client._version_from_web(), VERSION)

        self.override[("GET", riot.VALORANT_API_VERSION_URL)] = ok(
            {"data": {"branch": "release-13.11", "buildVersion": "8", "version": "13.11.00.6022148"}}
        )
        self.assertEqual(client._version_from_web(), VERSION)

    def test_version_from_web_failure_returns_none(self):
        client = self.make_client(version_provider=None)
        self.override[("GET", riot.VALORANT_API_VERSION_URL)] = TransportError("offline")
        self.assertIsNone(client._version_from_web())
        self.override[("GET", riot.VALORANT_API_VERSION_URL)] = HttpResponse(200, "not json")
        self.assertIsNone(client._version_from_web())

    def test_missing_version_raises_unavailable(self):
        self.version_value = ""
        client = self.make_client()
        with self.assertRaises(RiotUnavailable):
            client.get_party()

    # ── GLZ / PD endpoints ──
    def test_glz_headers_and_party_flow(self):
        client = self.make_client()
        party = client.get_party()
        self.assertEqual(party.id, PARTY_ID)
        self.assertTrue(party.is_owner)
        requests = self.glz_requests()
        self.assertEqual(len(requests), 2)
        headers = requests[0]["headers"]
        self.assertEqual(headers["Authorization"], "Bearer access-token")
        self.assertEqual(headers["X-Riot-Entitlements-JWT"], "ent-token")
        self.assertEqual(headers["X-Riot-ClientVersion"], VERSION)
        self.assertEqual(headers["X-Riot-ClientPlatform"], CLIENT_PLATFORM)
        self.assertEqual(headers["User-Agent"], "ShooterGame/13 Windows/10.0.19043.1.256.64bit")
        self.assertTrue(requests[0]["verify"])

    def test_http_transport_adds_json_content_type_for_bodies(self):
        captured = {}

        class FakeResponse:
            status = 200

            def read(self):
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class FakeOpener:
            def open(self, request, timeout=None):
                captured["request"] = request
                captured["timeout"] = timeout
                return FakeResponse()

        transport = riot.HttpTransport()
        transport._verified_opener = FakeOpener()
        response = transport.request("POST", "https://example.invalid/x", headers={"A": "b"}, body={"k": 1}, timeout=1.5)
        self.assertEqual(response.status, 200)
        request = captured["request"]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.data, b'{"k": 1}')
        self.assertEqual(captured["timeout"], 1.5)

    def test_party_missing_returns_none(self):
        client = self.make_client()
        self.override[("GET", f"https://glz-na-1.na.a.pvp.net/parties/v1/players/{PUUID}")] = err(404, "RESOURCE_NOT_FOUND")
        self.assertIsNone(client.get_party())

    def test_coregame_match_id(self):
        client = self.make_client()
        self.assertEqual(client.get_coregame_match_id(), MATCH_ID)
        self.override[("GET", f"https://glz-na-1.na.a.pvp.net/core-game/v1/players/{PUUID}")] = err(404, "RESOURCE_NOT_FOUND")
        self.assertIsNone(client.get_coregame_match_id())

    def test_pregame_flow(self):
        client = self.make_client()
        info = client.get_pregame_match()
        self.assertEqual(info.match_id, MATCH_ID)
        self.assertEqual(info.taken_agent_ids, frozenset({CHAMBER}))
        client.select_agent(MATCH_ID, RAZE)
        client.lock_agent(MATCH_ID, RAZE)
        posts = [r for r in self.glz_requests() if r["method"] == "POST"]
        self.assertEqual(
            [r["url"].rsplit("/", 2)[-2:] for r in posts],
            [["select", RAZE], ["lock", RAZE]],
        )
        for post in posts:
            self.assertEqual(post["body"], {})

    def test_pregame_not_in_phase_returns_none(self):
        client = self.make_client()
        self.override[("GET", f"https://glz-na-1.na.a.pvp.net/pregame/v1/players/{PUUID}")] = err(404, "RESOURCE_NOT_FOUND")
        self.assertIsNone(client.get_pregame_match())

    def test_pregame_match_disappears_returns_none(self):
        client = self.make_client()
        self.override[("GET", f"https://glz-na-1.na.a.pvp.net/pregame/v1/matches/{MATCH_ID}")] = err(404, "RESOURCE_NOT_FOUND")
        self.assertIsNone(client.get_pregame_match())

    def test_set_queue_and_join_queue(self):
        client = self.make_client()
        self.client = client
        client.get_party()  # prime identity/region
        party = client.set_party_queue(PARTY_ID, "unrated")
        self.assertEqual(party.id, PARTY_ID)
        client.join_queue(PARTY_ID)
        posts = [r for r in self.glz_requests() if r["method"] == "POST"]
        self.assertEqual(posts[0]["url"], f"https://glz-na-1.na.a.pvp.net/parties/v1/parties/{PARTY_ID}/queue")
        self.assertEqual(posts[0]["body"], {"queueID": "unrated"})
        self.assertEqual(posts[1]["url"], f"https://glz-na-1.na.a.pvp.net/parties/v1/parties/{PARTY_ID}/matchmaking/join")
        self.assertEqual(posts[1]["body"], {})

    def test_queue_mutations_tolerate_empty_and_partial_success_bodies(self):
        client = self.make_client()
        self.client = client
        client.get_party()  # prime identity/region
        queue_url = f"https://glz-na-1.na.a.pvp.net/parties/v1/parties/{PARTY_ID}/queue"
        join_url = f"https://glz-na-1.na.a.pvp.net/parties/v1/parties/{PARTY_ID}/matchmaking/join"

        for body in (
            "",  # completely empty 200 body
            "{}",  # JSON object without party fields
            json.dumps({"ID": PARTY_ID, "State": "MATCHMAKING", "Members": []}),
            json.dumps([PARTY_ID]),  # unexpected JSON type
            "not json",
        ):
            with self.subTest(body=body):
                self.override[("POST", queue_url)] = HttpResponse(200, body)
                self.override[("POST", join_url)] = HttpResponse(200, body)
                # A successful mutation with an unparseable/partial body must
                # not raise; callers only need to know the request succeeded.
                self.assertIsNone(client.set_party_queue(PARTY_ID, "unrated"))
                self.assertIsNone(client.join_queue(PARTY_ID))

    def test_queue_mutation_partial_success_body_does_not_break_requeue_flow(self):
        client = self.make_client()
        self.client = client
        client.get_party()
        queue_url = f"https://glz-na-1.na.a.pvp.net/parties/v1/parties/{PARTY_ID}/queue"
        join_url = f"https://glz-na-1.na.a.pvp.net/parties/v1/parties/{PARTY_ID}/matchmaking/join"
        self.override[("POST", queue_url)] = HttpResponse(200, "")
        self.override[("POST", join_url)] = HttpResponse(200, "{}")

        self.assertIsNone(client.set_party_queue(PARTY_ID, "unrated"))
        self.assertIsNone(client.join_queue(PARTY_ID))

        # Real transport/server errors still raise.
        self.override[("POST", join_url)] = err(403, "FORBIDDEN", "not allowed")
        with self.assertRaises(RiotRequestError) as ctx:
            client.join_queue(PARTY_ID)
        self.assertEqual(ctx.exception.status, 403)

    def test_owned_agents_uses_entitlements_and_cache(self):
        client = self.make_client()
        agents = client.get_owned_agents()
        self.assertEqual(
            agents,
            [
                Agent(CHAMBER, "Chamber"),
                Agent(RAZE, "Raze"),
                Agent(HUSH, "Hush"),
            ],
        )
        pd_requests = [r for r in self.transport.requests if "pd.na.a.pvp.net" in r["url"]]
        self.assertEqual(len(pd_requests), 1)
        self.assertEqual(
            pd_requests[0]["url"],
            f"https://pd.na.a.pvp.net/store/v1/entitlements/{PUUID}/{AGENT_ITEM_TYPE}",
        )
        # Cached on the second call.
        self.assertEqual(client.get_owned_agents(), agents)
        pd_requests = [r for r in self.transport.requests if "pd.na.a.pvp.net" in r["url"]]
        self.assertEqual(len(pd_requests), 1)
        # force=True refetches.
        client.get_owned_agents(force=True)
        pd_requests = [r for r in self.transport.requests if "pd.na.a.pvp.net" in r["url"]]
        self.assertEqual(len(pd_requests), 2)

    def test_owned_agents_catalog_lookup_for_unknown_agent(self):
        self.entitlements = [CHAMBER, UNKNOWN_AGENT]
        self.agents_catalog = [
            {"uuid": UNKNOWN_AGENT, "displayName": "Mystery"},
            {"uuid": CHAMBER, "displayName": "Chamber"},
            {"uuid": "", "displayName": "Broken"},
            "not a dict",
        ]
        client = self.make_client()
        agents = client.get_owned_agents()
        self.assertEqual(
            agents,
            [Agent(CHAMBER, "Chamber"), Agent(UNKNOWN_AGENT, "Mystery")],
        )
        catalog_requests = [r for r in self.transport.requests if r["url"] == riot.VALORANT_API_AGENTS_URL]
        self.assertEqual(len(catalog_requests), 1)

    def test_owned_agents_unknown_without_catalog_falls_back_to_short_name(self):
        self.entitlements = [UNKNOWN_AGENT]
        client = self.make_client()
        self.override[("GET", riot.VALORANT_API_AGENTS_URL)] = TransportError("offline")
        agents = client.get_owned_agents()
        self.assertEqual(agents, [Agent(UNKNOWN_AGENT, "Agent 11111111")])
        self.assertEqual(client.agent_name(UNKNOWN_AGENT), "Agent 11111111")
        self.assertEqual(client.agent_name(None), "Agent unknown")

    def test_owned_agents_invalid_response_is_transient_error(self):
        client = self.make_client()
        self.override[("GET", f"https://pd.na.a.pvp.net/store/v1/entitlements/{PUUID}/{AGENT_ITEM_TYPE}")] = ok({"Entitlements": "nope"})
        with self.assertRaises(RiotRequestError) as ctx:
            client.get_owned_agents()
        self.assertTrue(ctx.exception.transient)

    def test_owned_agents_empty_list_is_not_cached(self):
        self.entitlements = []
        client = self.make_client()
        self.assertEqual(client.get_owned_agents(), [])
        self.entitlements = [CHAMBER]
        self.assertEqual(client.get_owned_agents(), [Agent(CHAMBER, "Chamber")])

    # ── competitive rank / MMR ──
    def test_get_mmr_uses_current_season_and_pd_endpoint(self):
        client = self.make_client()
        with mock.patch.object(
            riot, "parse_active_competitive_season", return_value=SEASON_ID
        ):
            mmr = client.get_mmr()
        self.assertEqual(mmr.tier, 15)
        self.assertEqual(mmr.ranked_rating, 42)
        self.assertEqual(mmr.tier_name, "Platinum 1")
        self.assertEqual(mmr.season_id, SEASON_ID)
        pd_requests = [
            r for r in self.transport.requests if "pd.na.a.pvp.net" in r["url"]
        ]
        self.assertEqual(
            pd_requests[0]["url"],
            f"https://pd.na.a.pvp.net/mmr/v1/players/{PUUID}",
        )
        self.assertEqual(pd_requests[0]["method"], "GET")
        self.assertTrue(pd_requests[0]["verify"])
        seasons_requests = [
            r
            for r in self.transport.requests
            if r["url"] == riot.VALORANT_API_SEASONS_URL
        ]
        self.assertEqual(len(seasons_requests), 1)
        self.assertEqual(seasons_requests[0]["method"], "GET")

    def test_current_season_is_cached(self):
        client = self.make_client()
        with mock.patch.object(
            riot, "parse_active_competitive_season", return_value=SEASON_ID
        ) as parser:
            self.assertEqual(
                client.get_current_competitive_season(), SEASON_ID
            )
            self.assertEqual(
                client.get_current_competitive_season(), SEASON_ID
            )
        self.assertEqual(parser.call_count, 1)
        seasons_requests = [
            r
            for r in self.transport.requests
            if r["url"] == riot.VALORANT_API_SEASONS_URL
        ]
        self.assertEqual(len(seasons_requests), 1)
        # force=True refetches.
        with mock.patch.object(
            riot, "parse_active_competitive_season", return_value=OLD_SEASON_ID
        ):
            self.assertEqual(
                client.get_current_competitive_season(force=True), OLD_SEASON_ID
            )

    def test_get_mmr_falls_back_to_latest_update_when_seasons_fail(self):
        self.mmr = mmr_payload(
            season_id=OLD_SEASON_ID,
            tier=12,
            rr=20,
            latest=latest_payload(season_id=OLD_SEASON_ID, tier=12, rr=20),
        )
        for failure in (
            HttpResponse(500, "{}"),
            TransportError("offline"),
            HttpResponse(200, "not json"),
        ):
            with self.subTest(failure=failure):
                client = self.make_client()
                self.override[
                    ("GET", riot.VALORANT_API_SEASONS_URL)
                ] = failure
                mmr = client.get_mmr()
                self.assertEqual(mmr.tier, 12)
                self.assertEqual(mmr.tier_name, "Gold 1")
                self.assertEqual(mmr.season_id, OLD_SEASON_ID)

    def test_get_mmr_falls_back_without_seasons_fetch_when_forced_none(self):
        client = self.make_client()
        self.mmr = mmr_payload(
            season_id=OLD_SEASON_ID,
            tier=9,
            rr=0,
            include_entry=False,
            latest=latest_payload(season_id=OLD_SEASON_ID, tier=9, rr=0),
        )
        mmr = client.get_mmr(current_season_id="")

        # Empty string is treated as "no season id" so the latest update is
        # used instead of fetching valorant-api.com.
        self.assertEqual(mmr.tier, 9)
        seasons_requests = [
            r
            for r in self.transport.requests
            if r["url"] == riot.VALORANT_API_SEASONS_URL
        ]
        self.assertEqual(seasons_requests, [])

    def test_get_mmr_errors_propagate(self):
        client = self.make_client()
        with mock.patch.object(
            riot, "parse_active_competitive_season", return_value=SEASON_ID
        ):
            self.override[
                ("GET", f"https://pd.na.a.pvp.net/mmr/v1/players/{PUUID}")
            ] = err(503, "UNAVAILABLE", "try later")
            with self.assertRaises(RiotRequestError) as ctx:
                client.get_mmr()
            self.assertTrue(ctx.exception.transient)
            self.assertEqual(ctx.exception.status, 503)

            self.override[
                ("GET", f"https://pd.na.a.pvp.net/mmr/v1/players/{PUUID}")
            ] = HttpResponse(200, "[]")
            with self.assertRaises(RiotRequestError) as ctx:
                client.get_mmr()
            self.assertTrue(ctx.exception.transient)

    # ── auth / version / error handling ──
    def test_401_refreshes_token_and_retries(self):
        client = self.make_client()
        self.token_sequence = [("access-old", "ent-old"), ("access-new", "ent-new")]
        client.get_presence()  # local only; prime identity
        url = f"https://glz-na-1.na.a.pvp.net/parties/v1/players/{PUUID}"
        calls = {"n": 0}

        def first_unauthorized(method, url_, entry):
            calls["n"] += 1
            if calls["n"] == 1:
                self.assertEqual(entry["headers"]["Authorization"], "Bearer access-old")
                return err(401, "UNAUTHORIZED")
            self.assertEqual(entry["headers"]["Authorization"], "Bearer access-new")
            self.assertEqual(entry["headers"]["X-Riot-Entitlements-JWT"], "ent-new")
            return ok({"CurrentPartyID": PARTY_ID})

        self.override[("GET", url)] = first_unauthorized
        party = client.get_party()
        self.assertEqual(party.id, PARTY_ID)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(self.token_calls, 2)

    def test_bad_claims_refreshes_rso_token_and_retries(self):
        client = self.make_client()
        self.token_sequence = [("access-old", "ent-old"), ("access-new", "ent-new")]
        client.get_presence()  # local only; prime identity
        url = f"https://pd.na.a.pvp.net/mmr/v1/players/{PUUID}"
        calls = {"n": 0}

        def bad_claims_once(method, url_, entry):
            calls["n"] += 1
            if calls["n"] == 1:
                self.assertEqual(entry["headers"]["Authorization"], "Bearer access-old")
                return err(
                    400,
                    "BAD_CLAIMS",
                    "Failure validating/decoding RSO Access Token",
                )
            self.assertEqual(entry["headers"]["Authorization"], "Bearer access-new")
            self.assertEqual(entry["headers"]["X-Riot-Entitlements-JWT"], "ent-new")
            return ok({})

        self.override[("GET", url)] = bad_claims_once
        mmr = client.get_mmr(current_season_id="act-id")
        self.assertTrue(mmr.known)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(self.token_calls, 2)

    def test_version_error_refreshes_version_and_retries(self):
        client = self.make_client()
        self.version_calls = 0
        self.version_value = VERSION
        url = f"https://glz-na-1.na.a.pvp.net/parties/v1/players/{PUUID}"
        calls = {"n": 0}

        def bad_version_once(method, url_, entry):
            calls["n"] += 1
            if calls["n"] == 1:
                self.assertEqual(entry["headers"]["X-Riot-ClientVersion"], VERSION)
                # Simulate valorant-api.com publishing a new version after the patch.
                self.version_value = "release-13.12-shipping-9-7000000"
                return err(400, "BAD_CLIENT_VERSION", "Client version is out of date")
            self.assertEqual(entry["headers"]["X-Riot-ClientVersion"], "release-13.12-shipping-9-7000000")
            return ok({"CurrentPartyID": PARTY_ID})

        self.override[("GET", url)] = bad_version_once
        self.assertEqual(client.get_party().id, PARTY_ID)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(self.version_calls, 2)
        glz = self.glz_requests()
        # The failed players call used the stale version; the retry and the
        # following party lookup both use the refreshed version.
        self.assertEqual(
            [r["headers"]["X-Riot-ClientVersion"] for r in glz],
            [
                VERSION,
                "release-13.12-shipping-9-7000000",
                "release-13.12-shipping-9-7000000",
            ],
        )
        self.assertEqual(
            glz[1]["headers"]["User-Agent"],
            agent_user_agent("release-13.12-shipping-9-7000000"),
        )

    def test_version_refresh_failure_keeps_original_error(self):
        client = self.make_client()
        self.version_value = VERSION
        url = f"https://glz-na-1.na.a.pvp.net/parties/v1/players/{PUUID}"

        def bad_version_and_provider_breaks(method, url_, entry):
            self.version_value = RiotUnavailable("Riot Client closed")
            return err(400, "BAD_CLIENT_VERSION", "Client version is out of date")

        self.override[("GET", url)] = bad_version_and_provider_breaks
        with self.assertRaises(RiotRequestError) as ctx:
            client.get_party()
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, "BAD_CLIENT_VERSION")
        self.assertEqual(client._client_version, VERSION)

    def test_403_twice_raises_request_error(self):
        client = self.make_client()
        url = f"https://glz-na-1.na.a.pvp.net/parties/v1/players/{PUUID}"
        count = {"n": 0}

        def forbidden(method, url_, entry):
            count["n"] += 1
            return err(403, "FORBIDDEN", "no access")

        self.override[("GET", url)] = forbidden
        with self.assertRaises(RiotRequestError) as ctx:
            client.get_party()
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(count["n"], 2)

    def test_500_is_transient_error(self):
        client = self.make_client()
        url = f"https://glz-na-1.na.a.pvp.net/core-game/v1/players/{PUUID}"
        self.override[("GET", url)] = err(503, "UNAVAILABLE", "try later")
        with self.assertRaises(RiotRequestError) as ctx:
            client.get_coregame_match_id()
        self.assertTrue(ctx.exception.transient)
        self.assertEqual(ctx.exception.status, 503)
        self.assertIn("UNAVAILABLE", str(ctx.exception))

    def test_429_is_transient_error(self):
        client = self.make_client()
        url = f"https://glz-na-1.na.a.pvp.net/core-game/v1/players/{PUUID}"
        self.override[("GET", url)] = err(429, "RATE_LIMITED", "slow down")
        with self.assertRaises(RiotRequestError) as ctx:
            client.get_coregame_match_id()
        self.assertTrue(ctx.exception.transient)

    def test_400_is_non_transient_error(self):
        client = self.make_client()
        url = f"https://glz-na-1.na.a.pvp.net/core-game/v1/players/{PUUID}"
        self.override[("GET", url)] = err(400, "BAD_REQUEST", "nope")
        with self.assertRaises(RiotRequestError) as ctx:
            client.get_coregame_match_id()
        self.assertFalse(ctx.exception.transient)

    def test_remote_transport_failure_is_transient(self):
        client = self.make_client()
        url = f"https://glz-na-1.na.a.pvp.net/core-game/v1/players/{PUUID}"
        self.override[("GET", url)] = TransportError("timed out")
        with self.assertRaises(RiotRequestError) as ctx:
            client.get_coregame_match_id()
        self.assertTrue(ctx.exception.transient)

    def test_plain_text_error_body_is_surfaced(self):
        client = self.make_client()
        url = f"https://glz-na-1.na.a.pvp.net/core-game/v1/players/{PUUID}"
        self.override[("GET", url)] = HttpResponse(400, "<html>bad gateway</html>")
        with self.assertRaises(RiotRequestError) as ctx:
            client.get_coregame_match_id()
        self.assertIn("bad gateway", str(ctx.exception))
        self.assertIsNone(ctx.exception.code)

    def test_invalid_json_success_body_is_transient(self):
        client = self.make_client()
        url = f"https://glz-na-1.na.a.pvp.net/core-game/v1/players/{PUUID}"
        self.override[("GET", url)] = HttpResponse(200, "not-json")
        with self.assertRaises(RiotRequestError) as ctx:
            client.get_coregame_match_id()
        self.assertTrue(ctx.exception.transient)

    def test_base_urls(self):
        client = self.make_client()
        client._ensure_glz()
        self.assertEqual(client._base_url("glz"), "https://glz-na-1.na.a.pvp.net")
        self.assertEqual(client._base_url("pd"), "https://pd.na.a.pvp.net")
        self.assertEqual(client._base_url("shared"), "https://shared.na.a.pvp.net")
        with self.assertRaises(ValueError):
            client._base_url("nope")


if __name__ == "__main__":
    unittest.main()
