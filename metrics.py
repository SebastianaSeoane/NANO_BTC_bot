from __future__ import annotations
import asyncio
import glob
import json
import logging
import os
import time
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


class MetricsLogger:
    def __init__(self, log_dir: str, retain_days: int) -> None:
        self._log_dir = log_dir
        self._retain_days = retain_days
        self._current_date: str = ""
        self._fh: "IO[str] | None" = None
        os.makedirs(log_dir, exist_ok=True)

    def _rotate(self) -> None:
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        if today == self._current_date:
            return
        if self._fh:
            self._fh.close()
        self._current_date = today
        path = os.path.join(self._log_dir, f"deribit_bot_{today}.jsonl")
        self._fh = open(path, "a", buffering=1)
        self._purge_old()

    def _purge_old(self) -> None:
        pattern = os.path.join(self._log_dir, "deribit_bot_*.jsonl")
        files = sorted(glob.glob(pattern))
        cutoff = len(files) - self._retain_days
        for f in files[:cutoff]:
            try:
                os.remove(f)
            except OSError:
                pass

    def _write(self, event: dict) -> None:
        self._rotate()
        line = json.dumps(event)
        print(line, flush=True)
        if self._fh:
            self._fh.write(line + "\n")

    async def run(self, queue: asyncio.Queue) -> None:
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=1.0)
                if "ts" not in event:
                    event["ts"] = time.time()
                self._write(event)
                queue.task_done()
            except asyncio.TimeoutError:
                pass
            except Exception as e:
                logger.error("MetricsLogger error: %s", e)
