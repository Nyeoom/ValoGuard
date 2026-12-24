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
- [x] Auto-requeue toggle (continue queuing after current match ends)
- [x] Agent auto-lock (choose a specific agent to lock, or random owned agent, with automatic fallback if taken/unowned)
- [x] Alt-tab pause (stops movement keys when the game loses focus)
- [x] Tested in all game modes
- [x] No ban or penalties
- [x] Easy to use — no CLI required
- [x] Settings persisted atomically in `%APPDATA%\ValoGuard\settings.json` (fallback `~/.config/valoguard/settings.json`)

## Settings

The settings menu (gear icon) lets you configure:

| Setting | Default | Description |
|---------|---------|-------------|
| **Auto-requeue** | `false` | Choose whether the bot continues queuing after the current match ends. Enabled only when the bot was INGAME at match end. |
| **Agent Lock** | `true` | Automatically lock an agent during agent select so the match doesn't dodge. |
| **Target Agent** | `null` (Random) | Pick a specific agent to lock first, or leave on **Random (Any Owned)**. If your chosen agent is already taken or not owned, ValoGuard automatically falls back to a random available owned agent. |

Settings are saved atomically at `%APPDATA%\ValoGuard\settings.json` (fallback `~/.config/valoguard/settings.json` on Linux/macOS). The file contains:

```json
{
  "auto_requeue": false,
  "auto_lock_agent": true,
  "preferred_agent_id": null
}
```

## How each feature works

### Auto-requeue

- **Enabled**: After a match ends while the bot was INGAME (core-game 404 or presence leaving INGAME), the bot will automatically queue again.
- **Disabled**: The bot stays in the lobby. Enabling the toggle mid-postgame does not retroactively arm a requeue for the next match end.
- **State assumptions**:
  - Only fires after a real match end (core-game 404 or INGAME presence leaves)
  - Never from idle lobby at startup
  - Never after an agent-select dodge
  - Disabling cancels any pending requeue

### Random agent lock

- **Disabled**: No locking occurs.
- **Enabled**: Randomly selects an owned agent (excluding teammates' selected/locked agents), then calls `select/{agentId}` → `lock/{agentId}`. If all owned agents are taken, it waits until one frees up (up to 6 attempts). If all attempts fail, it continues waiting until the pick phase ends.
- **Safety**: Self-selected agents are allowed to be locked. The lock is only applied during the agent select phase.

### Movement keys / alt-tab pause

- Movement keys are only sent while:
  - The core-game is live (`INGAME` + `_core_live_ok`)
  - The foreground process is `VALORANT-Win64-Shipping.exe` or unknown
- Keys are held for 2 seconds, released after 1 second pause.
- If the game loses focus (`PAUSED - GAME NOT FOCUSED`), all held keys are released immediately.
- Alt-tab pause works even if the game is not focused; keys resume when focus is regained.

## Riot Client / VALORANT requirements

- **Live data** (queue status, matchmaking, agent select) requires:
  - VALORANT running (core-game endpoint)
  - Riot Client running (presence API)
- **No mutating API calls** are made during testing — only local reads (GET requests) are used.
- **Riot API requirements**:
  - `Authorization: Bearer`
  - `X-Riot-Entitlements-JWT`
  - `X-Riot-ClientPlatform`
  - `X-Riot-ClientVersion`
  - `User-Agent: ShooterGame/13 Windows/10.0.19043.1.256.64bit`
- **Instalock risk**: Using `instalock` (locking an agent before the match starts) may violate Riot's terms of service. The bot only locks agents **after** the matchmaking queue is confirmed.

## Settings file location

- Windows: `%APPDATA%\ValoGuard\settings.json`
- Linux/macOS: `~/.config/valoguard/settings.json`

## Tests

Run all tests with:

```bash
python -m unittest discover -s tests
```

The test suite covers:

- Bot state machine (start/stop, lifecycle)
- Auto-requeue behavior (enabled/disabled, edge cases)
- Agent lock logic (random selection, waiting, edge cases)
- Movement gating (focus, core-game, anti-AFK)
- API bridge (settings, bot control, window events)
- Unit tests for all components

## Project Structure

```
src/
  main.py          # entry point — pywebview window + API
  valoguard.py     # bot logic — movement, logging, 80-min auto-stop
  riot.py          # stdlib Riot client (GET requests only)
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
  valoguard.py     # bot logic — movement, logging, 80-min auto-stop
  riot.py          # stdlib Riot client (GET requests only)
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