import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

from bazarr_scribe_adapter import settings
from bazarr_scribe_adapter.automation import service

if TYPE_CHECKING:
    from bazarr_scribe_adapter.automation.models import Kind
    from bazarr_scribe_adapter.automation.worker import Worker


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_scan_failure_preserves_grant_rotation_and_cancellation(self) -> None:
        order: list[Kind] = []

        async def scan(worker: Worker, kind: Kind) -> None:
            order.append(kind)
            if len(order) == 1:
                worker.granted = True
                # A malformed response during reconciliation after a grant.
                raise RecursionError("private response details")

        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            key = state / "key"
            _ = key.write_text("test")
            config = settings.Settings((settings.Instance("home", "http://bazarr", key),))
            with (
                patch.dict(os.environ),
                patch.object(service, "STATE_DIR", state),
                patch.object(settings, "STATE_DIR", state),
                patch.object(service, "scan", scan),
                patch.object(asyncio, "sleep", side_effect=[None, asyncio.CancelledError]),
                self.assertLogs(service.logger, "WARNING") as logs,
                self.assertRaises(asyncio.CancelledError),
            ):
                _ = os.environ.pop("SCRIBE_LANGUAGES", None)
                await service.run(config)
        self.assertIn("RecursionError", "".join(logs.output))
        # Default languages also scope translation sources, even in a dry run.
        self.assertIn("Default languages enabled", "".join(logs.output))
        self.assertNotIn("private", "".join(logs.output))
        self.assertEqual(order, ["episode", "movie", "movie", "episode"])

    async def test_queues_take_turns_only_while_no_queue_waits_for_a_grant(self) -> None:
        order: list[Kind] = []

        async def scan(worker: Worker, kind: Kind) -> None:
            order.append(kind)
            # During the first pass a transcription holds the job slot.
            worker.held = len(order) <= 2

        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            key = state / "key"
            _ = key.write_text("test")
            config = settings.Settings((settings.Instance("home", "http://bazarr", key),))
            with (
                patch.dict(os.environ, SCRIBE_LANGUAGES="tr"),
                patch.object(service, "STATE_DIR", state),
                patch.object(settings, "STATE_DIR", state),
                patch.object(service, "scan", scan),
                patch.object(asyncio, "sleep", side_effect=[None, None, asyncio.CancelledError]),
                self.assertRaises(asyncio.CancelledError),
            ):
                await service.run(config)
        # The busy pass keeps the grant order. The idle one rotates translation turns.
        self.assertEqual(order, ["episode", "movie", "episode", "movie", "movie", "episode"])
