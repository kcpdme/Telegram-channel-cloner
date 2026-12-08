"""Run one copy inside tmux so closing SSH does not stop it."""

import asyncio
import json
import os
import signal
from pathlib import Path

os.chdir(Path(__file__).resolve().parents[1])

from webapp import engine
from webapp.engine import CopyStopped


async def amain() -> None:
    request = json.loads(engine.REQUEST_PATH.read_text(encoding="utf-8"))
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    if task is not None:
        loop.add_signal_handler(signal.SIGINT, task.cancel)
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
    await engine.connect()
    try:
        await engine._run(
            str(request["source_id"]),
            str(request["dest_id"]),
            bool(request.get("use_topics")),
            [int(item) for item in request.get("topic_ids") or []],
            bool(request.get("start_over")),
        )
    except (asyncio.CancelledError, CopyStopped):
        engine.job["status"] = "stopped"
        engine._log("Stopped. Start again to continue from the last saved message.")
    except Exception as exc:
        engine.logger.exception("Copy failed")
        engine.job["status"] = "error"
        engine._log(str(exc))
    finally:
        engine._flush_job()
        await engine.disconnect()


if __name__ == "__main__":
    asyncio.run(amain())
