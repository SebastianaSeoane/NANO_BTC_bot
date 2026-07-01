"""Tests for metrics.py MetricsLogger."""
from __future__ import annotations
import asyncio
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from metrics import MetricsLogger


class TestMetricsLogger:
    """Test suite for MetricsLogger class."""

    def test_init_creates_log_dir(self):
        """Test that __init__ creates the log directory if it doesn't exist."""
        with tempfile.TemporaryDirectory() as tmpdir:
            log_dir = os.path.join(tmpdir, "new_logs")
            assert not os.path.exists(log_dir)
            ml = MetricsLogger(log_dir, retain_days=30)
            assert os.path.exists(log_dir)
            assert ml._retain_days == 30
            assert ml._log_dir == log_dir

    def test_rotate_creates_daily_file(self):
        """Test that _rotate creates a daily JSONL file with correct naming."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            ml._rotate()
            today = datetime.now(timezone.utc).strftime("%Y%m%d")
            expected_file = os.path.join(tmpdir, f"deribit_bot_{today}.jsonl")
            assert os.path.exists(expected_file)
            assert ml._current_date == today

    def test_rotate_idempotent_same_day(self):
        """Test that _rotate is idempotent on the same day."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            ml._rotate()
            file_handle_1 = ml._fh
            ml._rotate()
            file_handle_2 = ml._fh
            assert file_handle_1 is file_handle_2

    def test_rotate_closes_old_file_on_new_day(self):
        """Test that _rotate closes the file when transitioning to a new day."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            ml._rotate()
            old_handle = ml._fh
            assert not old_handle.closed

            # Mock datetime to return a new day
            with patch(
                "metrics.datetime"
            ) as mock_datetime:
                mock_datetime.now.return_value.strftime.return_value = "20260702"
                mock_datetime.side_effect = lambda *args, **kw: datetime(*args, **kw)
                ml._rotate()
                # Old file should be closed
                assert old_handle.closed

    def test_purge_old_removes_old_files(self):
        """Test that _purge_old removes files beyond retain_days."""
        with tempfile.TemporaryDirectory() as tmpdir:
            # Create 5 log files
            for i in range(5):
                filename = os.path.join(tmpdir, f"deribit_bot_{202605}{i:02d}.jsonl")
                Path(filename).touch()

            ml = MetricsLogger(tmpdir, retain_days=3)
            ml._purge_old()

            files = sorted(os.listdir(tmpdir))
            # Should keep only the last 3
            assert len(files) == 3
            assert files[-1] == "deribit_bot_20260504.jsonl"

    def test_write_does_not_add_ts(self):
        """Test that _write does not add timestamp (run() does)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            event = {"event": "test"}
            ml._write(event)
            # Timestamp should NOT be added by _write - it's added by run()
            assert "ts" not in event

    def test_write_preserves_ts_if_present(self):
        """Test that _write preserves existing timestamp."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            original_ts = 1234567890.0
            event = {"event": "test", "ts": original_ts}
            ml._write(event)
            assert event["ts"] == original_ts

    def test_write_saves_to_file(self):
        """Test that _write saves JSON to the log file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            event = {"event": "test", "value": 42}
            ml._write(event)

            today = datetime.now(timezone.utc).strftime("%Y%m%d")
            filepath = os.path.join(tmpdir, f"deribit_bot_{today}.jsonl")
            with open(filepath, "r") as f:
                content = f.read().strip()

            parsed = json.loads(content)
            assert parsed["event"] == "test"
            assert parsed["value"] == 42
            # Timestamp is added by run(), not _write()
            assert "ts" not in parsed

    def test_write_prints_to_stdout(self, capsys):
        """Test that _write prints JSON line to stdout."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            event = {"event": "test", "value": 42}
            ml._write(event)

            captured = capsys.readouterr()
            assert '{"event": "test", "value": 42' in captured.out

    @pytest.mark.asyncio
    async def test_run_processes_queue(self):
        """Test that run() processes events from the queue."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            q = asyncio.Queue()

            # Put an event in the queue
            await q.put({"event": "test", "value": 42})

            # Run the logger briefly
            task = asyncio.create_task(ml.run(q))
            await asyncio.sleep(0.05)
            task.cancel()

            # Check that the file was created and contains the event
            today = datetime.now(timezone.utc).strftime("%Y%m%d")
            filepath = os.path.join(tmpdir, f"deribit_bot_{today}.jsonl")
            assert os.path.exists(filepath)

            with open(filepath, "r") as f:
                content = f.read().strip()
            parsed = json.loads(content)
            assert parsed["event"] == "test"
            assert parsed["value"] == 42

    @pytest.mark.asyncio
    async def test_run_adds_timestamp_if_missing(self):
        """Test that run() adds timestamp if not in event."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            q = asyncio.Queue()

            await q.put({"event": "test"})

            task = asyncio.create_task(ml.run(q))
            await asyncio.sleep(0.05)
            task.cancel()

            today = datetime.now(timezone.utc).strftime("%Y%m%d")
            filepath = os.path.join(tmpdir, f"deribit_bot_{today}.jsonl")
            with open(filepath, "r") as f:
                content = f.read().strip()
            parsed = json.loads(content)
            assert "ts" in parsed

    @pytest.mark.asyncio
    async def test_run_handles_multiple_events(self):
        """Test that run() handles multiple events in sequence."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            q = asyncio.Queue()

            # Put multiple events
            for i in range(3):
                await q.put({"event": f"test_{i}", "value": i})

            task = asyncio.create_task(ml.run(q))
            await asyncio.sleep(0.1)
            task.cancel()

            today = datetime.now(timezone.utc).strftime("%Y%m%d")
            filepath = os.path.join(tmpdir, f"deribit_bot_{today}.jsonl")
            with open(filepath, "r") as f:
                lines = f.readlines()

            assert len(lines) == 3
            for i, line in enumerate(lines):
                parsed = json.loads(line.strip())
                assert parsed["event"] == f"test_{i}"
                assert parsed["value"] == i

    @pytest.mark.asyncio
    async def test_run_timeout_continues(self):
        """Test that run() continues despite queue timeout."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            q = asyncio.Queue()

            # Don't put anything in the queue
            task = asyncio.create_task(ml.run(q))
            await asyncio.sleep(2.0)  # Wait through at least one timeout
            task.cancel()

            # Should complete without error

    @pytest.mark.asyncio
    async def test_run_never_blocks_caller(self):
        """Test that run() never blocks the calling coroutine."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            q = asyncio.Queue()

            await q.put({"event": "test"})

            # run() should not block - task should be spawned independently
            task = asyncio.create_task(ml.run(q))
            start_time = asyncio.get_event_loop().time()
            await asyncio.sleep(0.01)
            elapsed = asyncio.get_event_loop().time() - start_time

            # Should have processed quickly without blocking
            assert elapsed < 0.05

            task.cancel()

    def test_json_validity(self):
        """Test that all logged events are valid JSON."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)

            events = [
                {"event": "test1", "value": 42},
                {"event": "test2", "value": 3.14, "nested": {"key": "value"}},
                {"event": "test3", "array": [1, 2, 3]},
            ]

            for event in events:
                ml._write(event)

            today = datetime.now(timezone.utc).strftime("%Y%m%d")
            filepath = os.path.join(tmpdir, f"deribit_bot_{today}.jsonl")
            with open(filepath, "r") as f:
                for line in f:
                    # Should be able to parse every line as JSON
                    parsed = json.loads(line.strip())
                    assert isinstance(parsed, dict)

    def test_file_buffering(self):
        """Test that file is opened with line buffering."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            ml._rotate()
            # buffering=1 means line buffering
            assert ml._fh.line_buffering or ml._fh.buffering == 1

    def test_empty_event(self):
        """Test that empty events are handled correctly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            event = {}
            ml._write(event)
            # Timestamp is added by run(), not _write()
            assert "ts" not in event

            today = datetime.now(timezone.utc).strftime("%Y%m%d")
            filepath = os.path.join(tmpdir, f"deribit_bot_{today}.jsonl")
            with open(filepath, "r") as f:
                content = f.read().strip()
            parsed = json.loads(content)
            assert parsed == {}

    def test_special_characters_in_event(self):
        """Test that special characters are properly JSON encoded."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ml = MetricsLogger(tmpdir, retain_days=30)
            event = {"message": 'Test with "quotes" and \\ backslash\nand newline'}
            ml._write(event)

            today = datetime.now(timezone.utc).strftime("%Y%m%d")
            filepath = os.path.join(tmpdir, f"deribit_bot_{today}.jsonl")
            with open(filepath, "r") as f:
                content = f.read().strip()
            parsed = json.loads(content)
            assert (
                parsed["message"]
                == 'Test with "quotes" and \\ backslash\nand newline'
            )
