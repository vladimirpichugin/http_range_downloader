"""Network routing checks use loopback listeners and synthetic credentials only."""

import asyncio
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

import main
from connection import Connection, ProxySettings, proxy_error


HOST = "127.0.0.1"
DATA = bytes(range(32))
AUTH = "Basic dXNlcjpwYXNz"  # user:pass


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = asyncio.SelectorEventLoop

    @classmethod
    def setUpClass(cls):
        if sys.platform == "win32" and sys.version_info < (3, 13):
            cls.addClassCleanup(asyncio.set_event_loop_policy, asyncio.get_event_loop_policy())
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    async def asyncSetUp(self):
        self.output = Path(self.enterContext(TemporaryDirectory())) / "file.bin"
        self.requests = []
        self.enterContext(patch.multiple(main, MIN_PART_SIZE=8, BENCH_BYTES_PER_STREAM=3))
        self.decrypt = self.enterContext(patch("connection.win_native.unprotect_password", return_value="pass"))
        self.route = self.enterContext(patch("connection.system_proxy", return_value=None))
        self.origin = await self.listener("direct")
        self.proxy = await self.listener("proxy")
        self.custom = ProxySettings("custom", "http", HOST, self.proxy.port, "user", "dummy-blob")
        self.url = str(self.origin.make_url("/file")) + "?key=a%2Fb"

    async def listener(self, name):
        async def handler(request):
            headers = request.headers
            self.requests.append((name, request.raw_path, headers.get("Range"),
                                  headers.get("Proxy-Authorization"), headers.get("Authorization")))
            if request.path == "/redirect":
                raise web.HTTPFound("/file")
            if request.path == "/reject" and name == "proxy":
                return web.Response(status=407)
            first, last = map(int, headers["Range"].removeprefix("bytes=").split("-"))
            return web.Response(status=206, body=DATA[first:last + 1],
                                headers={"Content-Range": f"bytes {first}-{last}/{len(DATA)}"})

        app = web.Application()
        app.router.add_get("/{name}", handler)
        return await self.enterAsyncContext(TestServer(app, host=HOST))

    async def transfer(self, settings, url=None, streams=1):
        async with asyncio.timeout(6):
            await main.transfer(url or self.url, self.output, streams, lambda _: None,
                                main.TransferState(proxy=settings))
        self.assertEqual(self.output.read_bytes(), DATA)

    async def test_authenticated_http_proxy_for_probe_benchmark_and_all_parts(self):
        await self.transfer(self.custom, streams=0)
        ranges = ["bytes=0-0"]
        ranges += [f"bytes={i}-{i + 2}" for i in range(0, 12, 3)]
        ranges += [f"bytes={i}-{i + 7}" for i in range(0, len(DATA), 8)]
        self.assertCountEqual(self.requests, [("proxy", self.url, part, AUTH, None) for part in ranges])
        self.decrypt.assert_called_once_with("dummy-blob")
        self.route.assert_not_called()

    async def test_rejected_proxy_never_retries_direct(self):
        with self.assertRaises(aiohttp.ClientResponseError) as error:
            await self.transfer(self.custom, str(self.origin.make_url("/reject")))
        self.assertEqual(error.exception.status, 407)
        self.assertIn("авторизац", proxy_error(error.exception))
        self.assertEqual([entry[0] for entry in self.requests], ["proxy"])
        self.assertFalse(self.output.exists())

    async def test_system_rechecks_redirect_and_strips_proxy_credentials_on_bypass(self):
        start = str(self.origin.make_url("/redirect"))
        final = str(self.origin.make_url("/file"))
        self.route.side_effect = lambda url: f"http://user:pass@{HOST}:{self.proxy.port}" if url == start else None
        await self.transfer(ProxySettings(mode="system"), start)
        self.assertEqual(self.route.call_args_list, [call(start), call(final)])
        self.assertEqual(self.requests, [
            ("proxy", start, "bytes=0-0", AUTH, None),
            ("direct", "/file", "bytes=0-0", None, None),
            ("direct", "/file", "bytes=0-31", None, None),
        ])

    async def test_system_redirect_from_bypassed_address_to_proxy(self):
        start = str(self.origin.make_url("/redirect"))
        final = str(self.origin.make_url("/file"))
        self.route.side_effect = lambda url: None if url == start else f"http://{HOST}:{self.proxy.port}"
        await self.transfer(ProxySettings(mode="system"), start)
        self.assertEqual(self.route.call_args_list, [call(start), call(final)])
        self.assertEqual(self.requests, [
            ("direct", "/redirect", "bytes=0-0", None, None),
            ("proxy", final, "bytes=0-0", None, None),
            ("proxy", final, "bytes=0-31", None, None),
        ])

    async def test_direct_mode_ignores_environment_and_saved_custom_credentials(self):
        proxy = f"http://{HOST}:{self.proxy.port}"
        with patch.dict(os.environ, HTTP_PROXY=proxy, http_proxy=proxy, NO_PROXY="", no_proxy=""):
            await self.transfer(self.custom.edited({"mode": "none"}))
        self.route.assert_not_called()
        self.decrypt.assert_not_called()
        self.assertEqual(self.requests, [
            ("direct", "/file?key=a%2Fb", "bytes=0-0", None, None),
            ("direct", "/file?key=a%2Fb", "bytes=0-31", None, None),
        ])

    async def test_https_sends_auth_on_connect(self):
        received = []

        async def reject(reader, writer):
            received.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            # An immediate close can reset the socket before Windows delivers the 407.
            await asyncio.wait_for(reader.read(1), timeout=3)
            writer.close()

        async with await asyncio.start_server(reject, HOST, 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            proxy = ProxySettings("custom", "http", HOST, port, "user", "dummy-blob")
            with self.assertRaises(aiohttp.ClientHttpProxyError) as error:
                await self.transfer(proxy, self.url.replace("http://", "https://"))
        self.assertEqual(error.exception.status, 407)
        self.assertEqual(len(received), 1)
        self.assertTrue(received[0].startswith(f"CONNECT {HOST}:{self.origin.port} HTTP/1.1\r\n".encode()))
        self.assertIn(f"\r\nProxy-Authorization: {AUTH}\r\n".encode(), received[0])
        self.assertNotIn(b"\r\nAuthorization:", received[0])
        self.assertNotIn(b"key=", received[0])

    async def test_socks5_uses_local_handshake_and_tunnels_http(self):
        frames = []

        async def socks(reader, writer):
            greeting = await reader.readexactly(2)
            frames.append(greeting + await reader.readexactly(greeting[1]))
            writer.write(b"\x05\x00")
            frames.append(await reader.readexactly(10))  # SOCKS5 CONNECT to an IPv4 address
            writer.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
            frames.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
            writer.close()

        self.decrypt.return_value = ""
        async with await asyncio.start_server(socks, HOST, 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            connection = Connection(ProxySettings("custom", "socks5", HOST, port))
            async with connection.session(1, aiohttp.ClientTimeout(total=5)) as session:
                async with session.get(self.url) as response:
                    self.assertEqual(await response.read(), b"ok")
        self.assertEqual(frames[0], b"\x05\x01\x00")
        self.assertEqual(frames[1], b"\x05\x01\x00\x01\x7f\x00\x00\x01" + self.origin.port.to_bytes(2))
        self.assertTrue(frames[2].startswith(b"GET /file?key="))
        self.assertNotIn(b"Proxy-Authorization", frames[2])
        self.assertFalse(self.requests)
