"""Console worker used by the packaged GUI to keep logs visible in its window."""

import asyncio
import os
import sys
import threading

from bot import Bot, config
from app_version import log_startup
from process_output import parent_input
from runtime_events import UiEventEmitter, install_ui_events, emit_ui


def _start_stdin_stop_watcher(bot: Bot) -> None:
    """Stop the bot cleanly when the parent GUI sends STOP or closes stdin."""
    def watch() -> None:
        try:
            with parent_input() as stream:
                while True:
                    line = stream.readline()
                    if not line or line.strip().upper() == b"STOP":
                        bot.request_stop()
                        return
        except OSError:
            return

    threading.Thread(target=watch, name="worker-stop-ipc", daemon=True).start()


def main() -> int:
    try:
        log_startup()
        stop_on_stdin = bool(os.environ.pop("TWITCH_AI_STOP_STDIN", ""))
        if sys.argv[1:] == ["--self-test"]:
            Bot(config())
            print("WORKER_READY", flush=True)
            return 0
        if len(sys.argv) != 1:
            print("Использование: worker.py [--self-test]", flush=True)
            return 2
        cfg = config()
        bot = Bot(cfg)
        install_ui_events(UiEventEmitter(bot.history.session, secrets=(cfg.get("AI_API_KEY", ""),)))
        emit_ui("lifecycle", state="starting", channel=cfg["TWITCH_CHANNEL"],
                model=cfg["AI_MODEL"], reward=cfg["TWITCH_REWARD_TITLE"])
        emit_ui("settings", section="autonomous", version=bot.autonomous.revision)
        bot.safety_store.snapshot()
        bot.local_context.snapshot()
        bot.autonomous.emit_status()
        if stop_on_stdin:
            _start_stdin_stop_watcher(bot)
        asyncio.run(bot.run())
    except (ValueError, RuntimeError) as exc:
        print(exc, flush=True)
        return 1
    except KeyboardInterrupt:
        print("Бот остановлен", flush=True)
    finally:
        install_ui_events(None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
