import sys
from pathlib import Path

try:
    import webview
except ImportError:  # Allows importing Api in headless test environments.
    webview = None

from riot import list_known_agents
from settings import DEFAULT_SETTINGS, SettingsError, SettingsStore
from valoguard import ValoGuardBot

WINDOW_WIDTH = 450
WINDOW_HEIGHT = 360

_base = Path(sys._MEIPASS) if getattr(sys, 'frozen', False) else Path(__file__).parent.parent
_icon = str(_base / 'assets' / 'icon.ico')

settings_store = SettingsStore()
bot = ValoGuardBot(settings=settings_store)
win = None


class Api:
    """Methods exposed to the web UI through pywebview's js_api bridge."""

    def __init__(self, bot_instance=None, store=None):
        self._bot = bot if bot_instance is None else bot_instance
        self._store = settings_store if store is None else store

    def _safe_snapshot(self):
        try:
            return self._store.snapshot()
        except Exception:
            return dict(DEFAULT_SETTINGS)

    def get_settings(self):
        try:
            settings = self._store.snapshot()
            warning = self._store.load_error
        except Exception as exc:
            return {
                "ok": False,
                "settings": dict(DEFAULT_SETTINGS),
                "error": f"Could not load settings: {exc}",
            }
        result = {"ok": True, "settings": settings}
        if warning:
            result["warning"] = warning
        return result

    def save_settings(self, updates):
        try:
            saved = self._store.update(updates)
        except SettingsError as exc:
            return {"ok": False, "settings": self._safe_snapshot(), "error": str(exc)}
        except Exception as exc:
            return {
                "ok": False,
                "settings": self._safe_snapshot(),
                "error": f"Could not save settings: {exc}",
            }
        return {"ok": True, "settings": saved}

    def get_agents(self):
        try:
            agents = list_known_agents()
        except Exception as exc:
            return {"ok": False, "agents": [], "error": f"Could not load agents: {exc}"}
        return {"ok": True, "agents": agents}

    def start_bot(self):
        try:
            return self._bot.start_async()
        except Exception as exc:
            self._bot._safe_status(f"Could not start ValoGuard: {exc!r}")
            return False

    def stop_bot(self):
        self._bot.stop()
        return True

    def minimize_window(self):
        window = self._get_window()
        if window is not None:
            window.minimize()
        return True

    def close_window(self):
        self._bot.stop(wait=True, timeout=2.0)
        window = self._get_window()
        if window is not None:
            window.destroy()
        return True

    def _get_window(self):
        return win


def _on_closed():
    bot.stop(wait=True, timeout=2.0)


if __name__ == '__main__':
    if webview is None:
        raise SystemExit(
            "pywebview is required to run ValoGuard. "
            "Install dependencies with: pip install -r requirements.txt"
        )
    api = Api()
    win = webview.create_window(
        'ValoGuard — Anti-AFK',
        str(_base / 'web' / 'index.html'),
        js_api=api,
        width=WINDOW_WIDTH,
        height=WINDOW_HEIGHT,
        resizable=False,
        frameless=True,
    )
    bot.set_window(win)
    win.events.closed += _on_closed
    webview.start(icon=_icon)
