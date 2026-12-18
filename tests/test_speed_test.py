import asyncio
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

import app
import speed_test
from connection import ProxySettings


HOST = "127.0.0.1"
CHUNK_SIZE = 8 * 1024
DIRECT = ProxySettings()


class SpeedTestChecks(unittest.IsolatedAsyncioTestCase):
    loop_factory = asyncio.SelectorEventLoop

    @classmethod
    def setUpClass(cls):
        if sys.platform == "win32" and sys.version_info < (3, 13):
            cls.addClassCleanup(asyncio.set_event_loop_policy, asyncio.get_event_loop_policy())
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    async def asyncSetUp(self):
        self.requests = []
        self.invalid = None
        self.blocked = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        origin = await self.listen("direct")
        endpoint = str(origin.make_url("/__down"))
        self.enterContext(patch.multiple(speed_test, ENDPOINT=endpoint, SAMPLE_BYTES=CHUNK_SIZE))
        self.addCleanup(self.release.set)
        self.speed = speed_test.SpeedTest()
        self.addAsyncCleanup(self.speed.close)

    async def listen(self, route):
        async def handler(request):
            size = int(request.query["bytes"])
            self.requests.append((route, size, request.raw_path, request.headers.get("Cache-Control")))
            if size:
                if self.invalid == "html":
                    return web.Response(body=bytes(size), content_type="text/html")
                if self.invalid == "truncated":
                    return web.Response(body=bytes(size - 1))
                if self.invalid == "redirect":
                    raise web.HTTPFound("/login")
                if not self.release.is_set():
                    self.blocked.set()
                    await self.release.wait()
            return web.Response(body=bytes(size))

        service = web.Application()
        service.router.add_get("/__down", handler)
        return await self.enterAsyncContext(TestServer(service, host=HOST))

    async def run_check(self, proxy=DIRECT):
        first = await self.speed.command("start", proxy)
        self.assertEqual(first["status"], "running")
        async with asyncio.timeout(5):
            while (status := await self.speed.command("status", proxy))["status"] == "running":
                await asyncio.sleep(0.01)
        return status

    async def test_measures_download_without_files_or_history(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        folder = home / "downloads"
        folder.mkdir()
        self.enterContext(patch.object(app, "defaults", return_value={"directory": str(folder), "streams": 0}))
        desktop = app.Desktop(home)
        self.addCleanup(desktop.close)
        desktop.start()
        api = app.Api(desktop)
        before = api.jobs()
        self.assertEqual(api.speed_test("status")["status"], "idle")
        self.assertEqual(api.speed_test("start")["status"], "running")
        async with asyncio.timeout(5):
            while (result := api.speed_test("status"))["status"] == "running":
                await asyncio.sleep(0.01)
        self.assertEqual(result["status"], "done", result)
        self.assertGreater(result["elapsed"], 0)
        self.assertGreaterEqual(result["latency"], 0)
        self.assertEqual(result["received"], CHUNK_SIZE * speed_test.STREAMS)
        self.assertEqual(result["received"], result["limit"])
        self.assertAlmostEqual(result["speed"], result["received"] / max(result["elapsed"], 0.001))
        self.assertEqual([r[1] for r in self.requests], [0] * 4 + [CHUNK_SIZE] * speed_test.STREAMS)
        self.assertTrue(all(r[3] == "no-store" for r in self.requests))
        self.assertEqual(api.jobs(), before)
        self.assertFalse(list(folder.iterdir()))

    async def test_cancel_stalled_download_and_restart(self):
        self.release.clear()
        await self.speed.command("start", DIRECT)
        await asyncio.wait_for(self.blocked.wait(), 5)
        cancelled = await asyncio.wait_for(self.speed.command("cancel", DIRECT), 2)
        self.assertEqual(cancelled["status"], "cancelled")
        self.release.set()
        self.assertEqual((await self.run_check())["status"], "done")

    async def test_rejects_html_redirects_and_short_responses(self):
        for self.invalid in ("html", "redirect", "truncated"):
            with self.subTest(response=self.invalid):
                result = await self.run_check()
                self.assertEqual(result["status"], "error")
                self.assertTrue(result["error"])
                self.assertNotIn("finished_at", result)
                self.assertEqual(result["received"], 0)

    async def test_custom_http_proxy_for_latency_and_all_samples(self):
        proxy = await self.listen("proxy")
        settings = ProxySettings(mode="custom", host=HOST, port=proxy.port)
        result = await self.run_check(settings)
        self.assertEqual(result["status"], "done", result)
        self.assertEqual(result["mode"], "custom")
        self.assertEqual(len(self.requests), 4 + speed_test.STREAMS)
        for route, _, target, _ in self.requests:
            self.assertEqual(route, "proxy")
            self.assertTrue(target.startswith(speed_test.ENDPOINT + "?"))
