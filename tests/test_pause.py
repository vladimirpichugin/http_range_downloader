import asyncio
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

import main
from download_queue import DownloadQueue


class PauseTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = asyncio.SelectorEventLoop

    @classmethod
    def setUpClass(cls):
        if sys.platform == "win32" and sys.version_info < (3, 13):
            cls.addClassCleanup(asyncio.set_event_loop_policy, asyncio.get_event_loop_policy())
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    async def asyncSetUp(self):
        self.enterContext(patch.multiple(main, MIN_PART_SIZE=32, PROGRESS_INTERVAL=0.02))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.output = self.root / "archive.zip"
        self.data = bytes(range(128))
        self.version = '"v1"'
        self.ranges = True
        self.offline = False
        self.requests = []
        self.release = asyncio.Event()
        app = web.Application()
        app.router.add_get("/archive.zip", self.serve)
        server = await self.enterAsyncContext(TestServer(app, host="127.0.0.1"))
        self.url = str(server.make_url("/archive.zip"))
        self.addCleanup(self.release.set)
        self.queue = DownloadQueue(self.root / "queue.sqlite3")
        await self.queue.start()
        self.addAsyncCleanup(self.queue.close)

    async def serve(self, request):
        if self.offline:
            raise web.HTTPNotFound()
        start, end = 0, len(self.data) - 1
        headers = {}
        status = 200
        if self.ranges:
            start, end = map(int, request.headers["Range"][6:].split("-"))
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{len(self.data)}"
            headers["ETag"] = self.version
        if request.headers.get("Range") == "bytes=0-0":
            return web.Response(status=status, headers=headers, body=self.data[:end + 1])
        self.requests.append((start, end, request.headers.get("If-Range")))
        if self.release.is_set() or end == 63:
            return web.Response(status=status, headers=headers, body=self.data[start:end + 1])
        response = web.StreamResponse(status=status, headers=headers)
        response.content_length = end - start + 1
        await response.prepare(request)
        await response.write(self.data[start:start + 13])
        await self.release.wait()
        return response

    async def wait_for(self, status, downloaded=None):
        async with asyncio.timeout(6):
            while True:
                job, = await self.queue.snapshot()
                if job["status"] == status and (downloaded is None or job["downloaded"] == downloaded):
                    return job
                self.assertNotEqual(job["status"], "failed", job["error"])
                await asyncio.sleep(0.01)

    async def begin(self):
        await self.queue.add([{"url": self.url}], str(self.root), 2)
        await self.wait_for("running", 77 if self.ranges else 13)

    async def pause(self):
        await self.begin()
        await self.queue.action(1, "pause")
        paused = await self.wait_for("paused", 77 if self.ranges else 13)
        self.assertEqual(paused["speed"], 0)
        self.assertEqual(paused["resumable"], self.ranges)
        self.assertIsNone(paused["finished_at"])
        self.assertFalse(self.output.exists())
        self.release.set()
        self.requests.clear()

    async def check_complete(self):
        await self.wait_for("completed", len(self.data))
        self.assertEqual(self.output.read_bytes(), self.data)
        self.assertFalse(list(self.root.glob("*.part")))

    async def test_multistream_pause_persists_and_skips_finished_parts(self):
        self.enterContext(patch("download_queue.monotonic", side_effect=[10, 15, 100, 103]))
        await self.pause()
        await self.queue.close()
        await self.queue.start()
        await self.wait_for("paused", 77)
        self.assertFalse(self.requests)
        with self.assertRaises(ValueError):
            await self.queue.add([{"url": self.url}], str(self.root), 2)
        await self.queue.action(1, "resume")
        await self.check_complete()
        self.assertEqual(self.requests, [(77, 127, self.version)])
        job, = await self.queue.snapshot()
        self.assertEqual(job["average_speed"], len(self.data) / (5 + 3))
        self.assertFalse(job["speed_estimated"])

    async def test_closing_while_running_resumes_automatically(self):
        await self.begin()
        await self.queue.close()
        self.release.set()
        self.requests.clear()
        await self.queue.start()
        await self.check_complete()
        self.assertEqual(self.requests, [(77, 127, self.version)])

    async def test_changed_version_restarts_instead_of_mixing_files(self):
        self.enterContext(patch("download_queue.monotonic", side_effect=[10, 15, 100, 103]))
        await self.pause()
        self.version = '"v2"'
        self.data = self.data[::-1]
        await self.queue.action(1, "resume")
        await self.check_complete()
        self.assertCountEqual(self.requests, [(0, 63, self.version), (64, 127, self.version)])
        job, = await self.queue.snapshot()
        self.assertEqual(job["average_speed"], len(self.data) / 3)

    async def test_no_ranges_restarts_and_does_not_keep_useless_partial(self):
        self.ranges = False
        await self.pause()
        self.assertFalse(list(self.root.glob("*.part")))
        await self.queue.action(1, "resume")
        await self.check_complete()
        self.assertEqual(self.requests, [(0, 127, None)])

    async def test_failed_probe_on_resume_retains_progress(self):
        await self.pause()
        self.offline = True
        await self.queue.action(1, "resume")
        job = await self.wait_for("paused", 77)
        self.assertIn("404", job["error"])
        self.offline = False
        await self.queue.action(1, "resume")
        await self.check_complete()
        self.assertEqual(self.requests, [(77, 127, self.version)])

    async def test_cancelling_paused_job_removes_only_its_partial(self):
        await self.pause()
        unrelated = self.root / "AsyncDownload-unrelated.part"
        unrelated.write_bytes(b"other")
        await self.queue.action(1, "cancel")
        await self.wait_for("cancelled")
        self.assertEqual(list(self.root.glob("*.part")), [unrelated])

    async def test_replaced_partial_is_never_deleted_or_reused(self):
        await self.pause()
        partial, = self.root.glob("*.part")
        partial.write_bytes(b"replacement")
        await self.queue.action(1, "resume")
        await self.wait_for("completed")
        self.assertEqual(partial.read_bytes(), b"replacement")
        self.assertEqual(self.output.read_bytes(), self.data)
