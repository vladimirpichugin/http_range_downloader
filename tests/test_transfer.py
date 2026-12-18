import asyncio
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from aiohttp import ClientOSError, web
from aiohttp.test_utils import TestServer

import main


DATA = bytes(range(37))


class TransferTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = asyncio.SelectorEventLoop

    @classmethod
    def setUpClass(cls):
        # IsolatedAsyncioTestCase added loop_factory in 3.13.
        if sys.platform == "win32" and sys.version_info < (3, 13):
            cls.addClassCleanup(asyncio.set_event_loop_policy, asyncio.get_event_loop_policy())
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    async def asyncSetUp(self):
        self.output = Path(self.enterContext(TemporaryDirectory())) / "backup.zip"
        self.snapshots = []
        self.enterContext(patch.multiple(main, MIN_PART_SIZE=8, BENCH_BYTES_PER_STREAM=3))

    async def download(self, handler, streams=0, report=None):
        app = web.Application()
        app.router.add_get("/file", handler, allow_head=False)
        async with TestServer(app, host="127.0.0.1") as server:
            await main.transfer(str(server.make_url("/file")), self.output,
                                streams, report or self.snapshots.append)

    def ranged(self, request):
        start, end = map(int, request.headers["Range"][6:].split("-"))
        headers = {"Content-Range": f"bytes {start}-{end}/{len(DATA)}", "ETag": '"v1"'}
        return web.Response(status=206, body=DATA[start:end + 1], headers=headers)

    async def test_auto_range_and_progress(self):
        async def handler(request):
            return self.ranged(request)

        await self.download(handler)
        self.assertEqual(self.output.read_bytes(), DATA)
        self.assertEqual([s["phase"] for s in self.snapshots[:2]], ["probe", "benchmark"])
        final = self.snapshots[-1]
        self.assertEqual(final["phase"], "download")
        self.assertEqual(final["total"], len(DATA))
        self.assertEqual(final["downloaded"], len(DATA))
        self.assertEqual(len(final["parts"]), 4)
        self.assertTrue(all(p["status"] == "done" for p in final["parts"]))

    async def test_signed_url_preserved_for_probe_benchmark_and_parts(self):
        requests = []
        target = "/%66ile?sig=a%2Fb%3D%3D&expires=14%3a45"

        async def handler(request):
            requests.append(request.raw_path)
            return self.ranged(request)

        app = web.Application()
        app.router.add_get("/{name}", handler)
        async with TestServer(app, host="127.0.0.1") as server:
            url = str(server.make_url("/")).rstrip("/") + target
            await main.transfer(url, self.output, 0, self.snapshots.append)
        self.assertEqual(self.output.read_bytes(), DATA)
        self.assertEqual(requests, [target] * 9)  # probe, four benchmark streams, four parts

    def test_request_url_host_and_unescaped_input(self):
        url = main.request_url("https://пример.рф/файл.zip")
        self.assertEqual(url.host, "пример.рф")
        self.assertEqual(url.path, "/файл.zip")
        self.assertTrue(str(url).isascii())
        signed = main.request_url("https://пример.рф/файл.zip?sig=b%2Fc")
        self.assertEqual(signed.raw_path, url.raw_path)
        self.assertEqual(signed.raw_query_string, "sig=b%2Fc")
        self.assertEqual(main.request_url("https://EXAMPLE.test/a?sig=b%2Fc").raw_host, "example.test")
        for unsafe in (" ", "\n", "\r", "\t"):
            with self.assertRaises(ValueError):
                main.request_url(f"https://example.test/a{unsafe}b?sig=c%2Fd")

    async def test_redirect_uses_final_url_for_parts(self):
        requests = []

        async def handler(request):
            requests.append(request.path)
            if request.path == "/initial":
                raise web.HTTPFound("/final")
            return self.ranged(request)

        app = web.Application()
        app.router.add_get("/{name}", handler)
        async with TestServer(app, host="127.0.0.1") as server:
            url = str(server.make_url("/initial")) + "?sig=b%2Fc"
            await main.transfer(url, self.output, 1, self.snapshots.append)
        self.assertEqual(self.output.read_bytes(), DATA)
        self.assertEqual(requests, ["/initial", "/final", "/final"])

    async def test_no_ranges_or_length(self):
        async def handler(request):
            response = web.StreamResponse()
            await response.prepare(request)
            await response.write(DATA)
            await response.write_eof()
            return response

        await self.download(handler, streams=8)
        self.assertEqual(self.output.read_bytes(), DATA)
        self.assertEqual(len(self.snapshots[-1]["parts"]), 1)
        self.assertEqual(self.snapshots[-1]["total"], len(DATA))

    async def test_empty_file(self):
        async def handler(request):
            return web.Response(status=416 if "Range" in request.headers else 200)

        await self.download(handler)
        self.assertEqual(self.output.read_bytes(), b"")

    async def test_interrupted_range_resumes_at_first_missing_byte(self):
        ranges = []

        async def handler(request):
            ranges.append((request.headers["Range"], request.headers.get("If-Range")))
            if len(ranges) == 2:
                response = web.StreamResponse(status=206, headers={"Content-Range": "bytes 0-36/37"})
                await response.prepare(request)
                await response.write(DATA[:7])
                await response.write_eof()
                return response
            return self.ranged(request)

        await self.download(handler, streams=1)
        self.assertEqual(self.output.read_bytes(), DATA)
        self.assertEqual(ranges[-1], ("bytes=7-36", '"v1"'))
        self.assertEqual(self.snapshots[-1]["parts"][0]["retries"], 1)

    async def test_incorrect_range_is_rejected(self):
        async def handler(request):
            response = self.ranged(request)
            if request.headers["Range"] != "bytes=0-0":
                response.headers["Content-Range"] = "bytes 1-37/38"
            return response

        with self.assertRaisesRegex(RuntimeError, "диапазон"):
            await self.download(handler, streams=2)
        self.assertEqual(list(self.output.parent.iterdir()), [])

    async def test_probe_retries_after_connection_reset(self):
        real_probe = main._probe_once
        attempts = 0

        async def reset_once(session, url):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ClientOSError(10054, "Connection reset")
            return await real_probe(session, url)

        async def handler(request):
            return self.ranged(request)

        with patch.object(main, "_probe_once", reset_once):
            await self.download(handler, streams=1)
        self.assertEqual(attempts, 2)
        self.assertEqual(self.output.read_bytes(), DATA)

    async def test_cancel_stops_writers_and_removes_partial(self):
        ready = asyncio.Event()
        release = asyncio.Event()

        async def handler(request):
            if request.headers["Range"] != "bytes=0-0":
                ready.set()
                await release.wait()
            return self.ranged(request)

        task = asyncio.create_task(self.download(handler, streams=2))
        try:
            await asyncio.wait_for(ready.wait(), timeout=5)
            task.cancel()
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(list(self.output.parent.iterdir()), [])

    async def test_interrupted_transfer_reports_bytes_since_last_tick(self):
        async def handler(request):
            return self.ranged(request)

        for error in (asyncio.CancelledError, RuntimeError):
            async def interrupted(session, source, partial, part):
                part.downloaded = 7
                raise error()

            with self.subTest(error=error), patch.object(main, "download_part", interrupted):
                with self.assertRaises(error):
                    await self.download(handler, streams=1)
                self.assertEqual(self.snapshots[-1]["downloaded"], 7)
                self.assertEqual(list(self.output.parent.iterdir()), [])

    async def test_never_overwrites_a_file_created_during_transfer(self):
        async def handler(request):
            return self.ranged(request)

        def report(snapshot):
            if snapshot["phase"] == "download":
                self.output.write_bytes(b"existing")

        with self.assertRaises(FileExistsError):
            await self.download(handler, streams=1, report=report)
        self.assertEqual(self.output.read_bytes(), b"existing")
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])
