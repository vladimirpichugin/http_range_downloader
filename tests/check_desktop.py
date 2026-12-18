"""Run with python tests/check_desktop.py on a Windows desktop with WebView2."""

import asyncio
import json
import sqlite3
import sys
import threading
import time
import unittest
from concurrent.futures import Future
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
import speed_test


FILES = {
    "/quick.bin": b"quick download",
    "/later.bin": b"scheduled download",
    "/report-2026-01-31_11-15-00.zip": b"january",
    "/report-2026-02-01_11-15-00.zip": b"february",
    "/pause.bin": bytes(range(256)) * 128,
}


async def attachment(request):
    if request.path not in FILES:
        raise web.HTTPNotFound()
    return web.Response(body=FILES[request.path])


class DesktopCheck(unittest.TestCase):
    def test_quick_and_scheduled_downloads(self):
        base = Path(self.enterContext(TemporaryDirectory()))
        folder = base / "files"
        folder.mkdir()
        settings = {"directory": str(folder), "streams": 1}
        (base / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

        web_app = web.Application()
        self.download_offsets = []
        self.block_test = threading.Event()
        self.test_started = threading.Event()
        self.test_stopped = threading.Event()
        web_app.router.add_get("/pause.bin", self.slow_attachment)
        web_app.router.add_get("/speed", self.measure)
        web_app.router.add_get("/{filename}", attachment)
        server = TestServer(web_app, host="127.0.0.1")
        loop = self.enterContext(closing(asyncio.SelectorEventLoop()))
        loop.run_until_complete(server.start_server())
        self.addCleanup(lambda: loop.run_until_complete(server.close()))
        origin = str(server.make_url("/")).rstrip("/")
        self.enterContext(patch.object(speed_test, "ENDPOINT", origin + "/speed"))
        self.enterContext(patch.object(speed_test, "SAMPLE_BYTES", 65536))
        self.copied = self.enterContext(patch.object(app.win_native, "copy_text"))
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(loop.call_soon_threadsafe, loop.stop)

        # pywebview runs the callback on another thread. Fail the main test on any error.
        outcome = Future()

        def check(window):
            try:
                self.exercise(window, origin, folder)
            except BaseException as exc:
                outcome.set_exception(exc)
            else:
                outcome.set_result(None)
            finally:
                window.destroy()

        app.run(base, check)
        outcome.result(timeout=5)

        # Inspect the saved history only after the application's exclusive lock is released.
        with closing(sqlite3.connect(base / "downloads.sqlite3")) as db:
            rows = db.execute(
                "SELECT name, status, downloaded FROM jobs WHERE status='completed' ORDER BY id"
            ).fetchall()
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], len(FILES) + 4)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs WHERE status='scheduled'").fetchone()[0], 0)
            cancelled = db.execute("SELECT scheduled_at FROM jobs WHERE status='cancelled' ORDER BY id").fetchall()
            self.assertEqual([datetime.fromtimestamp(t) for t, in cancelled],
                             [self.daily_first + timedelta(days=i) for i in range(4)])
        self.assertEqual(rows, [(path[1:], "completed", len(data)) for path, data in FILES.items()])
        self.assertEqual(json.loads((base / "settings.json").read_text(encoding="utf-8"))["streams"], 4)

    async def measure(self, request):
        size = int(request.query["bytes"])
        if size and self.block_test.is_set():
            self.test_started.set()
            try:
                async with asyncio.timeout(10):
                    while request.transport and not request.transport.is_closing():
                        await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                # TestServer may cancel the request handler on disconnect.
                self.test_stopped.set()
                raise
            self.test_stopped.set()
        return web.Response(body=bytes(size))

    async def slow_attachment(self, request):
        data = FILES[request.path]
        start, end = map(int, request.headers["Range"][6:].split("-"))
        headers = {"Content-Range": f"bytes {start}-{end}/{len(data)}", "ETag": '"pause-v1"'}
        if end == 0:  # Initial or resumed probe.
            return web.Response(status=206, headers=headers, body=data[:1])
        self.download_offsets.append(start)
        if start or len(self.download_offsets) > 1:
            return web.Response(status=206, headers=headers, body=data[start:end + 1])

        # Halt exactly halfway until the client's pause closes this connection.
        response = web.StreamResponse(status=206, headers=headers)
        response.content_length = len(data)
        await response.prepare(request)
        await response.write(data[:len(data) // 2])
        async with asyncio.timeout(20):
            while request.transport and not request.transport.is_closing():
                await asyncio.sleep(0.05)
        return response

    def exercise(self, window, origin, folder):
        js = window.evaluate_js

        def wait(condition):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if js(condition):
                    return
                time.sleep(0.1)
            details = js("""document.querySelector('#toast').textContent +
                            document.querySelector('#editor .error').textContent""")
            self.fail(f"Timed out waiting for {condition}. {details}")

        def fill(selector, value):
            js(f"""(() => {{
                const input = document.querySelector('{selector}');
                input.value = {json.dumps(value)};
                input.dispatchEvent(new Event('input', {{bubbles: true}}));
                input.dispatchEvent(new Event('change', {{bubbles: true}}));
            }})()""")

        def click(selector):
            js(f"document.querySelector('{selector}').click()")

        def check_history(name, original=None):
            deadline = time.monotonic() + 15
            while not (folder / name).is_file() and time.monotonic() < deadline:
                if js("!!document.querySelector('#recentList .failed')"):
                    break
                time.sleep(0.1)
            if not (folder / name).is_file():
                state = js("document.querySelector('main').innerText + document.querySelector('#toast').textContent")
                self.fail(f"Missing download {name}. {state}")
            self.assertEqual((folder / name).read_bytes(), FILES["/" + (original or name)])
            click('[data-page="history"]')
            wait(f"""!document.querySelector('#history').hidden &&
                     document.querySelector('#historyList').textContent.includes('{name}')""")

        self.assertTrue(window.events.loaded.wait(20), "WebView did not load")
        wait("document.body.dataset.ready === 'yes'")
        fill("#quickUrl", origin + "/quick.bin")
        js("document.querySelector('#quickForm').requestSubmit()")
        check_history("quick.bin")

        click('[data-page="downloads"]')
        click("#scheduleQuick")
        wait("document.querySelector('#editor').open && document.querySelector('#later').checked")
        fill("#url", origin + "/later.bin")
        fill("#when", (datetime.now() + timedelta(days=1)).isoformat(timespec="minutes"))
        click("#submitJob")
        wait("!document.querySelector('#editor').open")
        click('[data-page="schedule"]')
        wait("""!document.querySelector('#schedule').hidden &&
                document.querySelector('#plannedList').textContent.includes('later.bin') &&
                !!document.querySelector('#plannedList button[data-action=start]')""")
        self.assertFalse((folder / "later.bin").exists())
        click("#plannedList button[data-action=reschedule]")
        wait("document.querySelector('#editor').open")
        rescheduled = (datetime.now() + timedelta(days=2)).replace(second=0, microsecond=0)
        fill("#when", rescheduled.isoformat(timespec="minutes"))
        click("#submitJob")
        wait("!document.querySelector('#editor').open")
        wait(f"document.querySelector('#plannedList').textContent.includes('{rescheduled:%d.%m.%Y}')")
        click("#plannedList button[data-action=start]")
        wait("document.querySelector('[data-page=downloads]').hasAttribute('aria-current')")
        check_history("later.bin")
        click('[data-page="schedule"]')
        wait("!document.querySelector('#plannedList').textContent.includes('later.bin')")

        # A cancelled job can be removed from history without downloading anything.
        click("#newJob")
        fill("#url", origin + "/cancel.bin")
        click("#submitJob")
        wait("!!document.querySelector('#plannedList button[data-action=cancel]')")
        click("#plannedList button[data-action=cancel]")
        wait("""!document.querySelector('#confirm').open && !document.querySelector('#schedule').hidden &&
                !document.querySelector('#plannedList .job') && document.querySelector('#cancelScheduled').disabled""")
        click('[data-page="history"]')
        fill("#filter", "cancelled")
        wait("document.querySelector('#historyList').textContent.includes('cancel.bin')")
        click("#historyList [data-action=remove]")
        click("#agree")
        wait("!document.querySelector('#confirm').open && !document.querySelector('#historyList .job')")
        self.assertFalse((folder / "cancel.bin").exists())

        # Retry produces a separate copy. Removing the history row leaves both copies intact.
        fill("#filter", "completed")
        fill("#search", "quick.bin")
        click("#historyList [data-action=retry]")
        wait("!document.querySelector('#downloads').hidden")
        fill("#search", "")
        check_history("quick (1).bin", "quick.bin")
        fill("#search", "quick (1)")
        click("#historyList [data-action=remove]")
        click("#agree")
        wait("!document.querySelector('#confirm').open && !document.querySelector('#historyList .job')")
        self.assertEqual((folder / "quick (1).bin").read_bytes(), FILES["/quick.bin"])
        self.assertEqual((folder / "quick.bin").read_bytes(), FILES["/quick.bin"])
        fill("#search", "")

        click("#settingsButton")
        fill("#streamMode", "manual")
        fill("#streams", "4")
        click("#submitJob")
        wait("!document.querySelector('#editor').open")
        click('[data-page="downloads"]')
        click("#templatesQuick")
        self.assertEqual(js("document.querySelector('#streams').value"), "4")
        self.assertEqual(js("document.querySelector('#pattern').value"), "")
        fill("#pattern", origin + "/report-{date}_{time}.zip")
        fill("#start", "2026-01-31")
        fill("#end", "2026-02-01")
        fill("#fileTime", "11:15:00")
        wait("document.querySelector('#templatePreview').textContent.includes('report-2026-01-31_11-15-00.zip')")
        click("#saveTemplate")
        fill("#templateTitle", "Отчёты")
        click("#confirmTemplate")
        wait("!document.querySelector('#templateDialog').open && document.querySelector('#templateList').value === '1'")
        self.assertEqual(js("document.querySelector('#saveTemplate').textContent"), "Сохранено")
        # A hidden WebView does not receive native focus from Windows.
        js("document.querySelector('#templateFilename').dispatchEvent(new FocusEvent('focus'))")
        click('[data-marker="date"]')
        self.assertEqual(js("document.querySelector('#templateFilename').value"), "{date}")
        self.assertEqual(js("document.querySelector('#saveTemplate').textContent"), "Сохранить шаблон")
        fill("#templateFilename", "")
        click("#submitJob")
        wait("!document.querySelector('#editor').open")
        for path in FILES:
            if path.endswith(".zip"):
                check_history(path[1:])

        click('[data-page="downloads"]')
        fill("#quickUrl", origin + "/pause.bin")
        js("document.querySelector('#quickForm').requestSubmit()")
        half = "document.querySelector('#queueList .progress .track span')?.style.width === '50%'"
        wait(half)
        click("#queueList [data-action=pause]")
        wait("!!document.querySelector('#queueList .paused') && !!document.querySelector('#queueList [data-action=resume]')")
        self.assertTrue(js(half))
        self.assertFalse((folder / "pause.bin").exists())
        self.assertEqual(len(list(folder.glob("*.part"))), 1)
        click('[data-page="history"]')
        fill("#filter", "")
        self.assertFalse(js("document.querySelector('#historyList').textContent.includes('pause.bin')"))
        click('[data-page="downloads"]')
        click("#queueList [data-action=resume]")
        check_history("pause.bin")
        self.assertEqual(self.download_offsets, [0, len(FILES["/pause.bin"]) // 2])
        self.assertFalse(list(folder.glob("*.part")))
        wait("document.querySelector('#historyList .average')?.textContent.includes('/с')")
        click("#historyList .sourceLink")
        wait("document.querySelector('#toast').textContent.includes('Ссылка скопирована')")
        self.copied.assert_called_once_with(origin + "/pause.bin")

        click('[data-page="downloads"]')
        click("#checkSpeed")
        wait("document.querySelector('#testDialog').open && !document.querySelector('#lastTest').hidden")
        self.assertIn("Мбит/с", js("document.querySelector('#lastTest').textContent"))
        self.assertIn("мс", js("document.querySelector('#testLatency').textContent"))
        # A minimized test on one route must stop when the user changes proxy.
        self.block_test.set()
        click("#testAction")
        self.assertTrue(self.test_started.wait(5))
        click("#testDialog footer [data-close]")
        click("#connectionMode")
        click('[name=proxyMode][value=custom]')
        fill("#proxyHost", "127.0.0.1")
        fill("#proxyPort", "3128")
        fill("#proxyLogin", "test")
        fill("#proxyPassword", "local-test")
        click("#submitJob")
        wait("!document.querySelector('#editor').open && document.querySelector('#lastTest').hidden")
        self.assertEqual(js("document.querySelector('#testMessage').textContent"), "Проверка остановлена.")
        self.assertTrue(self.test_stopped.wait(5))
        self.assertEqual(js("document.querySelector('#checkSpeed span').textContent"), "Проверить скорость")
        self.assertIn("127.0.0.1:3128", js("document.querySelector('#modeLabel').textContent"))
        click("#connectionMode")
        self.assertEqual(js("document.querySelector('#proxyPassword').value"), "")
        self.assertEqual(js("document.querySelector('#proxyPassword').placeholder"), "Пароль сохранён")
        for mode, label in (("system", "Системный прокси"), ("none", "Без прокси")):
            if mode == "none":
                click("#settingsButton")
            click(f'[name=proxyMode][value={mode}]')
            self.assertTrue(js("document.querySelector('#customProxy').disabled"))
            click("#submitJob")
            wait(f"!document.querySelector('#editor').open && document.querySelector('#modeLabel').textContent === '{label}'")

        # Two overlapping date ranges must leave exactly one file per calendar day.
        click('[data-page="schedule"]')
        self.daily_first = datetime(datetime.now().year + 1, 12, 31, 6, 51)
        for offset in range(2):
            first = self.daily_first + timedelta(days=offset)
            last = first + timedelta(days=2)
            click("#newJob")
            click("#batch")
            fill("#templateList", "1")
            self.assertEqual(js("document.querySelector('#pattern').value"), origin + "/report-{date}_{time}.zip")
            fill("#start", first.date().isoformat())
            fill("#end", last.date().isoformat())
            self.assertTrue(js("document.querySelector('#when').value").startswith(first.date().isoformat()))
            fill("#when", first.isoformat(timespec="minutes"))
            self.assertEqual(js("document.querySelector('#seriesMode').value"), "daily")
            self.assertIn(last.strftime("%d.%m.%Y"), js("document.querySelector('#scheduleHint').textContent"))
            fill("#seriesMode", "together")
            self.assertIn("Все файлы", js("document.querySelector('#scheduleHint').textContent"))
            fill("#seriesMode", "daily")
            click("#submitJob")
            wait(f"!document.querySelector('#editor').open && document.querySelectorAll('#plannedList .job').length === {3 + offset}")
            self.assertIn(last.strftime("%d.%m.%Y, 06:51"), js("document.querySelector('#plannedList .job:last-child b').textContent"))
        self.assertIn("Пропущено повторов (2)", js("document.querySelector('#toast').textContent"))

        # Templates are independent of already scheduled items.
        click("#newJob")
        click("#batch")
        fill("#templateList", "1")
        fill("#pattern", origin + "/changed-{date}.zip")
        click("#saveTemplate")
        fill("#templateTitle", "Новый отчёт")
        click("#confirmTemplate")
        wait("!document.querySelector('#templateDialog').open && document.querySelector('#templateList').selectedOptions[0].textContent === 'Новый отчёт'")
        click("#deleteTemplate")
        click("#agree")
        wait("!document.querySelector('#confirm').open && document.querySelector('#templateList').options.length === 1")
        self.assertEqual(js("document.querySelector('#pattern').value"), "")
        click("#editor footer [data-close]")
        self.assertEqual(js("document.querySelectorAll('#plannedList .job').length"), 4)
        self.assertNotIn("changed-", js("document.querySelector('#plannedList').textContent"))

        # Back out once, then confirm bulk cancellation on this temporary schedule.
        click("#cancelScheduled")
        wait("document.querySelector('#confirm').open && document.querySelector('#confirmFile').textContent.includes('4')")
        click("#confirm [data-close]")
        self.assertEqual(js("document.querySelectorAll('#plannedList .job').length"), 4)
        click("#cancelScheduled")
        click("#agree")
        wait("""!document.querySelector('#confirm').open && !document.querySelector('#schedule').hidden &&
                !document.querySelector('#emptySchedule').hidden && document.querySelector('#cancelScheduled').disabled""")
        click('[data-page="history"]')
        fill("#filter", "cancelled")
        wait("document.querySelectorAll('#historyList .cancelled').length === 4")


if __name__ == "__main__":
    unittest.main()
