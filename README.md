# ValoGuard

![tested_dm](https://img.shields.io/badge/TESTED-DEATHMATCH-yellowgreen) ![tested_unrated](https://img.shields.io/badge/TESTED-UNRATED-yellowgreen) ![tested_comp](https://img.shields.io/badge/TESTED-COMPETITIVE-yellowgreen)

![ValoGuard_banner](assets/ValoGuard_banner.png "ValoGuard")

Never get AFK penalties again by using ValoGuard, the best anti-AFK optimized for VALORANT.

---

## Preview

![ValoGuard_APP](assets/preview_app.png "ValoGuard")

## Requirements

- ~50 MB RAM
- ~15 MB disk space
- Windows 10/11 (WebView2 required — included with Windows 11, auto-installed on Windows 10)

## Usage

1. Download `ValoGuard.exe` from the latest [releases](https://github.com/Nyeoom/ValoGuard/releases)
2. Run `ValoGuard.exe` — a Valorant-themed window will appear
3. Click **ACTIVATE** to start the anti-AFK bot
4. Click **ABORT** to stop it at any time
5. Close the window (×) to exit completely
6. Click the **gear** button in the UI to open the **Settings** menu

## Features

- [x] Valorant-themed native GUI (frameless, non-resizable)
- [x] Real-time session timer and action counter
- [x] Continuous anti-AFK movement, even while VALORANT is in the background or minimized — 32 varied actions mixing directions, strafes, diagonals, jumps, shooting, reloads and crouch-walks
- [x] Adjustable movement rate slider (50%–200%) in a scrollable settings menu, applied live while the bot runs
- [x] Auto-requeue toggle (continue queuing after current match ends; clicking **ACTIVATE** with it on also starts queueing from the lobby)
- [x] Stop-at-rank threshold — optionally stop auto-requeueing once your competitive rank reaches a chosen tier (Iron 1 through Radiant)
- [x] Agent auto-lock with an explicit **Lock Random Agent** option (or choose a specific target agent, with automatic fallback if taken/unowned)
- [x] Optional round-5 surrender (sends `/ff` at round 5, votes yes with F5, retries at the second half if the vote fails)
- [x] Single-instance guard (prevents two copies of ValoGuard from running at once)
- [x] Tested in all game modes
- [x] No ban or penalties
- [x] Easy to use — no CLI required
- [x] Settings persisted atomically in `%APPDATA%\ValoGuard\settings.json` (fallback `~/.config/valoguard/settings.json`)
- [x] Logs written to `%LOCALAPPDATA%\ValoGuard\logs\log.txt` (fallback `%APPDATA%`, then `~/.config/valoguard/logs`)

## Settings

The settings menu (gear icon) lets you configure:

| Setting | Default | Description |
|---------|---------|-------------|
| **Auto-requeue** | `false` | Choose whether the bot continues queuing after the current match ends. If it is already on when you click **ACTIVATE**, the bot also starts the queue from the lobby immediately (even without a prior match). |
| **Stop at Rank** | `false` / `Iron 1` | Opt-in auto-requeue stop. Before each auto-requeue or activation queue, ValoGuard reads your current Act's competitive rank and stops queueing once that rank is at or below the selected tier (Iron 1 through Radiant). Unranked accounts keep queueing; rank lookup failures pause the requeue and retry instead of queueing blindly. |
| **Movement Rate** | `100` | Slider from `50` to `200` (%). Controls how often anti-AFK bursts run: `100%` pauses 6–10 seconds between bursts, `200%` halves the pause (3–5s), and `50%` doubles it (12–20s). Applies live to the running bot. |
| **Agent Lock** | `true` | Master switch for automatic agent locking during agent select so the match doesn't dodge. |
| **Lock Random Agent** | `true` | Always lock a random available owned agent, ignoring any saved target below. Turn it off to use a specific **Target Agent**; turning it back on keeps the saved target but overrides it with random. |
| **Target Agent** | `null` (Random) | Pick a specific agent to lock first when **Lock Random Agent** is off, or leave on **Random (Any Owned)**. If your chosen agent is already taken or not owned, ValoGuard automatically falls back to a random available owned agent. |
| **Round‑5 Surrender** | `false` | Opt-in. Send `/ff` to team chat at the start of round 5, automatically press **F5** (yes) whenever a surrender vote opens, and retry `/ff` at the start of the second half if the round-5 vote did not pass. |

Each toggle shows an explicit **ON/OFF** label next to its switch, and the movement slider shows the current percentage and resulting pause range. The settings menu scrolls with the mouse wheel, touch or keyboard, while the **BACK** button and save status stay fixed and reachable at the bottom. Settings are saved atomically at `%APPDATA%\ValoGuard\settings.json` (fallback `~/.config/valoguard/settings.json` on Linux/macOS). The file contains:

```json
{
  "auto_requeue": false,
  "auto_lock_agent": true,
  "lock_random_agent": true,
  "auto_surrender": false,
  "preferred_agent_id": null,
  "movement_rate": 100,
  "stop_at_rank": false,
  "stop_at_rank_tier": 3
}
```

`stop_at_rank_tier` uses Riot's competitive tier numbers: `3` = Iron 1, `4` = Iron 2, … `12` = Gold 1, … `26` = Immortal 3, `27` = Radiant. Existing settings files that predate newer options load missing keys with their defaults (`auto_surrender: false`, `movement_rate: 100`, `stop_at_rank: false`, `stop_at_rank_tier: 3`, `lock_random_agent: true`). For older files that saved a specific `preferred_agent_id` before `lock_random_agent` existed, migration sets `lock_random_agent: false` so the chosen agent stays active.

## How each feature works

### Auto-requeue

- **Enabled**: After a match ends while the bot was INGAME (core-game 404 or presence leaving INGAME), the bot will automatically queue again.
- **Activation queue**: If **Auto-requeue** is already on when you click **ACTIVATE**, the bot starts the queue from the lobby even if no match just ended (using the same party/leader checks, retry rules and **Stop at Rank** gate). If VALORANT or Riot Client is not open yet at activation, it queues once the game reaches the lobby. If it was off at activation, turning it on later does not retroactively start a queue.
- **Disabled**: The bot stays in the lobby. Enabling the toggle mid-postgame does not retroactively arm a requeue for the next match end.
- **State assumptions**:
  - Joins on activation while in the lobby when the setting is already on
  - Otherwise only fires after a real match end (core-game 404 or INGAME presence leaves)
  - Never after an agent-select dodge
  - Disabling cancels any pending requeue
- **Robustness**:
  - While still on the post-game screen, retries every 6 seconds until the lobby is reached; transient HTTP errors such as 403/429 are retried, while definitive answers (not party leader, no party, queue unavailable) stop immediately.
  - Queue/join responses with empty or partial 2xx bodies are treated as successful instead of being misreported as failures.

### Stop at rank

- **Disabled (default)**: Auto-requeue behaves as before and no rank lookup is made.
- **Enabled**: Right before every auto-requeue, ValoGuard performs a read-only `GET /mmr/v1/players/{puuid}` request (via the `pd` shard host) and reads the current competitive Act's seasonal entry (`CompetitiveTier` and `RankedRating`).
  - The active Act is resolved from the public `valorant-api.com/v1/seasons` list by its start/end time and cached for 10 minutes. If that lookup fails, the `LatestCompetitiveUpdate.SeasonID` from the MMR response is used instead.
  - The account is stopped when its current Act tier is **at or below** the selected target. For example, target **Gold 1** stops at Gold 1, Silver 3, Bronze 2, Iron 1, etc., and keeps queueing at Gold 2 and above.
  - The activity line shows `STOPPED AT <RANK>` (for example `STOPPED AT GOLD 1`) and the log records the rank, RR and target. The check result is cached for the match cycle, so a failed queue join does not trigger extra MMR requests; it is cleared when the next match starts.
  - **Unranked** (no placement in the current Act) is not treated as reaching the target: the bot logs `Competitive rank: Unranked` and continues queueing.
  - **Unknown / lookup failure**: if the rank cannot be determined (Riot API error, no seasonal entry and no usable latest update, or no active Act information), the requeue is held with `RANK CHECK FAILED - RETRYING` and the read-only lookup is retried every 6 seconds. It never queues blindly past a configured threshold.
  - **Live changes**: raising the target keeps an existing stop in place; lowering it below the current rank, or turning **Stop at Rank** off, resumes the pending auto-requeue immediately using the cached rank. Turning **Auto-requeue** off clears the stop notice. Manual queueing is never blocked.
  - Only the rank check runs when auto-requeue is enabled; `stop_at_rank` has no effect while **Auto-requeue** is off.

### Agent lock

- **Disabled**: No locking occurs.
- **Enabled**: During agent select it picks an owned agent that no teammate has selected or locked, then calls `select/{agentId}` → `lock/{agentId}`.
  - With **Lock Random Agent** on (default), it ignores any saved target and locks a random available owned agent each match.
  - With **Lock Random Agent** off, the chosen **Target Agent** is tried first. If it is not owned or already taken, the bot logs that and falls back to a random available owned agent. Changes apply live on the next agent select.
  - If all owned agents are taken by teammates, it keeps waiting instead of failing; a teammate can switch picks before locking starts.
  - Transient errors (including 400/409 races while teammates pick) are retried up to 20 attempts. Permanent errors (for example a 403) show `LOCK FAILED - PICK MANUALLY`.
- **Safety**: The lock is only applied during the agent select phase.

### Movement keys / background operation

- Movement keys are only sent while a live match is confirmed through Riot's core-game endpoint (`INGAME` + `_core_live_ok`). Keys are never sent in the lobby, agent select, or post-game screens.
- Anti-AFK runs continuously even when VALORANT is in the background or minimized.
- **Varied actions**: each burst turns the camera by a varied random angle (mixing small adjustments with wider turns, never three turns in the same direction in a row), then holds a movement action for 2 seconds before releasing the keys.
  - The shuffled action deck has 32 actions: forward, backwards, left/right strafes, forward/backwards diagonals, jumps (`SPACE`), short left-click shooting bursts, combined jump-shots, diagonal jumps and diagonal shot combos, reload strafes (`R`), and crouch-walks (`CTRL` + movement).
  - Every action moves the character (jumping, shooting, reloading or crouching is combined with movement), and the deck is reshuffled each cycle so the same few actions are not repeated.
  - Anti-repeat rules skip an action with the same movement keys as the previous burst and never allow the same travel direction three bursts in a row, so the character does not keep pushing into the same wall or corner.
- **Adjustable rate**: after each burst the bot pauses for a jittered 6–10 seconds at `100%` movement rate. The **Movement Rate** slider scales that pause inversely (`50%` = 12–20s, `200%` = 3–5s) and rescales the current pause live when changed while the bot is running.
- **Shooting / jumping**: shooting uses relative left-click mouse events while VALORANT is focused for the burst; jumps tap and release `SPACE` during the burst. Both are ignored safely if mouse input is unavailable.
- While VALORANT is in the background, it stays focused for the entire press → hold → release burst (sending key-down and restoring focus immediately does not produce real in-game movement). The previously focused window is restored when the keys are released, and is left untouched during the pause.
- If a VALORANT window exists but cannot be focused, the burst is skipped (and logged once) so keys and mouse motion never land in an unrelated application. Anti-AFK resumes automatically once the window can be focused.
- If the Riot API has a transient failure after a match was already confirmed live, anti-AFK keeps running and the activity line shows `ANTI-AFK ACTIVE - API RETRYING` instead of stopping. A confirmed match end (core-game 404) still pauses and releases keys immediately.
- Before sending surrender chat (`/ff`) or pressing `F5`, any held movement keys are released first and the burst pause is respected.

### Round-5 surrender

- **Disabled (default)**: No surrender commands are sent and F5 is never pressed automatically.
- **Enabled**: ValoGuard tails VALORANT's `%LOCALAPPDATA%\VALORANT\Saved\Logs\ShooterGame.log` and:
  - Sends `/ff` to team chat ~3 seconds after round 4 ends (round 5 begins).
  - Automatically presses **F5** (yes) whenever a surrender vote prompt opens, including votes started by other players.
  - Never presses F5 for non-surrender votes (for example overtime `CONTINUE`).
  - If the round-5 vote did not pass and the match is still running, sends `/ff` again ~3 seconds after round 12 ends (the second half begins).
  - Stops acting once the match ends, and resets for the next match at round 1 (`OnRoundEnded for round '0'`).
  - Only acts while a live match is confirmed and the setting is enabled; turning the setting off cancels any pending request.
- Existing content in `ShooterGame.log` before the bot starts is ignored, and log rotation/truncation is handled automatically.

## Riot Client / VALORANT requirements

- **Live data** (queue status, matchmaking, agent select) requires:
  - VALORANT running (core-game endpoint)
  - Riot Client running (presence API)
- The bot reads local Riot Client data and uses the game's own party/matchmaking and agent-select endpoints when auto-requeue or agent locking is enabled.
- **Riot API requirements**:
  - `Authorization: Bearer`
  - `X-Riot-Entitlements-JWT`
  - `X-Riot-ClientPlatform`
  - `X-Riot-ClientVersion`
  - `User-Agent: ShooterGame/13 Windows/10.0.19043.1.256.64bit`
- **Instalock risk**: Using `instalock` (locking an agent before the match starts) may violate Riot's terms of service. The bot only locks agents **after** the matchmaking queue is confirmed.

## File locations

- Settings (Windows): `%APPDATA%\ValoGuard\settings.json`
- Settings (Linux/macOS): `~/.config/valoguard/settings.json`
- Logs (Windows): `%LOCALAPPDATA%\ValoGuard\logs\log.txt` (falls back to `%APPDATA%\ValoGuard\logs\log.txt`)
- Logs (Linux/macOS): `~/.config/valoguard/logs/log.txt`
- Surrender log watcher (Windows): `%LOCALAPPDATA%\VALORANT\Saved\Logs\ShooterGame.log`

## Tests

Run all tests with:

```bash
python -m unittest discover -s tests
```

The test suite covers:

- Bot state machine (start/stop, lifecycle)
- Auto-requeue behavior (enabled/disabled, activation queue from an idle lobby, offline-until-lobby activation, retries, empty/partial mutation responses, edge cases)
- Stop-at-rank behavior (tier mapping and boundaries, at/below vs above target, unranked, unknown/failed lookups with retry, caching per match cycle, live target/disable changes, new-match reset, manual queue)
- Competitive season and MMR parsing (active Act selection by time window, seasonal entry, latest-update fallback, unranked and invalid payloads)
- Agent lock logic (lock-random-agent override and toggle, preferred agent fallback, random selection, waiting, edge cases)
- Movement gating and background input delivery (burst focus hold/restore, varied camera turns and movement actions, jumps/shooting, shuffled 32-action deck anti-repeat, adjustable movement rate and live rate changes, core-game liveness and API retry, anti-AFK)
- Settings validation and persistence (including the movement-rate and stop-at-rank bounds, lock-random-agent migration for older settings files, and API bridge save rollback)
- Round-5 surrender (delayed `/ff`, automatic F5 on surrender votes, second-half retry, log tailing/rotation)
- API bridge (settings, bot control, window events, single-instance guard)
- Unit tests for all components

## Project Structure

```
src/
  main.py          # entry point — pywebview window + API
  valoguard.py     # bot logic — movement, focus delivery, surrender, logging, 80-min auto-stop
  riot.py          # stdlib Riot/VALORANT client (local reads + queue/agent-select actions)
  settings.py      # settings store with atomic file writes
web/
  index.html       # Valorant-themed UI
  main.js          # session timer, action counter, pywebview bridge
  icon.ico         # app icon
main.spec          # PyInstaller build config
makefile           # dev / build / install / test shortcuts
tests/
  test_settings.py
  test_riot.py
  test_valoguard.py
  test_movement.py
  test_main.py
makefile
```

## FAQ

**Can I get banned for using ValoGuard?**

Activating macros that trigger actions in the game is bannable, but ValoGuard does not work in a specific pattern and has a realistic reaction time, so it cannot be detected by Vanguard. The security of your account is guaranteed, but each player is responsible for the actions on their account.

**How do I stop ValoGuard?**

Click **ABORT** in the app, or close the window using the × button in the top-right corner. ValoGuard also stops automatically after 80 minutes.

## Contributing

Contributions are welcome and encouraged!

### Development Setup:

```bash
git clone https://github.com/Nyeoom/ValoGuard
cd ValoGuard
make install   # installs dependencies
make dev       # runs the app in dev mode
make build     # produces dist/ValoGuard.exe via PyInstaller
make clean     # removes build artifacts (dist, build, __pycache__)
```

### Dependencies:

- `pywebview`
- `pythonnet` (pre-release)
- `keyboard`
- `pyinstaller`

### Project Structure:

```
src/
  main.py          # entry point — pywebview window + API
  valoguard.py     # bot logic — movement, focus delivery, surrender, logging, 80-min auto-stop
  riot.py          # stdlib Riot/VALORANT client (local reads + queue/agent-select actions)
  settings.py      # settings store with atomic file writes
web/
  index.html       # Valorant-themed UI
  main.js          # session timer, action counter, pywebview bridge
  icon.ico         # app icon
main.spec          # PyInstaller build config
makefile           # dev / build / install / test shortcuts
```

---

## License

This project is licensed under the **MIT License** - see the [LICENSE](LICENSE) file for details.

> Made with ♥ by Qode