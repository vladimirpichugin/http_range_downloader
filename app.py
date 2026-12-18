"""Windows desktop entry point. The queue lives on one dedicated asyncio loop."""

import asyncio
import json
import os
import shutil
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

import webview

import main
import win_native
from connection import ProxySettings
from download_queue import DownloadQueue, validate_directory
from download_templates import source, template_items
from speed_test import SpeedTest

APP_NAME = "Async Download"
RESOURCES = Path(__file__).parent / "resources"


def load_ui() -> str:
    def read(name):
        return (RESOURCES / name).read_text(encoding="utf-8")

    return (read("index.html")
            .replace('<link rel="stylesheet" href="app.css">', f"<style>{read('app.css')}</style>")
            .replace('<img src="transfer.svg" alt="">', read("transfer.svg"))
            .replace('<script src="app.js"></script>', f"<script>{read('app.js')}</script>"))


def defaults() -> dict:
    return {"directory": str(Path.home() / "Downloads"), "streams": 0}


def check_options(directory: str, streams: int, proxy: dict | None = None) -> dict:
    if type(streams) is not int or not 0 <= streams <= main.MAX_STREAMS_HARD:
        raise ValueError(f"Укажите число потоков от 0 до {main.MAX_STREAMS_HARD}.")
    settings = ProxySettings(**proxy) if proxy is not None else ProxySettings()
    return {"directory": str(validate_directory(directory)), "streams": streams, "proxy": asdict(settings)}


class Desktop:
    def __init__(self, base: Path):
        self.queue = DownloadQueue(base / "downloads.sqlite3")
        self.speed = SpeedTest()
        self.config = base / "settings.json"
        self.loop = asyncio.SelectorEventLoop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="downloads")
        self.window = None

    def call(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result()

    def start(self):
        self.thread.start()
        if self.config.exists():
            try:
                self.options = check_options(**json.loads(self.config.read_text(encoding="utf-8")))
            except (ValueError, TypeError) as exc:
                raise RuntimeError(f"Проверьте файл настроек {self.config}.") from exc
        else:
            self.options = check_options(**defaults())
        self.queue.proxy = ProxySettings(**self.options["proxy"])
        self.call(self.queue.start())

    def close(self):
        try:
            self.call(self.speed.close())
            self.call(self.queue.close())
            self.call(self.loop.shutdown_asyncgens())
            self.call(self.loop.shutdown_default_executor())
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join()
            self.loop.close()

    def confirm_close(self):
        jobs = self.call(self.queue.snapshot())
        if any(job["status"] in ("running", "queued") for job in jobs):
            return self.window.create_confirmation_dialog(
                APP_NAME, "Выйти из программы? Очередь и расписание сохранятся. При следующем запуске "
                "активная загрузка продолжится, если сервер поддерживает докачку. Иначе она начнётся заново.",
            )
        return True

    def save_options(self, directory, streams, changes=None):
        proxy = self.queue.proxy if changes is None else self.queue.proxy.edited(changes)
        options = check_options(directory, streams, asdict(proxy))
        tmp = self.config.with_suffix(".tmp")
        tmp.write_text(json.dumps(options, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.config)
        self.queue.proxy = proxy
        self.options = options


class Api:
    """Expose only the UI actions, never the loop, window or arbitrary file access."""
    __slots__ = ("_desktop",)

    def __init__(self, desktop):
        self._desktop = desktop

    def options(self):
        settings = self._desktop.options
        folder = Path(settings["directory"])
        try:
            usage = shutil.disk_usage(folder if folder.is_dir() else folder.anchor)
            space = {"free": usage.free, "total": usage.total}
        except OSError:
            space = None
        return dict(settings, space=space, proxy=self._desktop.queue.proxy.public(),
                    max_streams=main.MAX_STREAMS_HARD)

    def save(self, directory, streams, proxy=None):
        self._desktop.save_options(directory, streams, proxy)
        return self.options()

    def speed_test(self, action):
        return self._desktop.call(self._desktop.speed.command(action, self._desktop.queue.proxy))

    def copy_url(self, job_id):
        url = self._desktop.call(self._desktop.queue.job_url(job_id))
        win_native.copy_text(url)

    def jobs(self, revision=None):
        return self._desktop.call(self._desktop.queue.updates(revision))

    def templates(self):
        return self._desktop.call(self._desktop.queue.templates())

    def save_template(self, data):
        return self._desktop.call(self._desktop.queue.save_template(data))

    def delete_template(self, template_id):
        self._desktop.call(self._desktop.queue.delete_template(template_id))

    def preview_template(self, data):
        try:
            item, = template_items(data["pattern"], data["start"], data["start"],
                                   data.get("file_time", "00:00:00"), data.get("filename", ""))
            return {"url": item["url"], "name": source(item)[1]}
        except ValueError as exc:
            return {"error": str(exc)}

    def add(self, data):
        if data.get("template"):
            items = template_items(data["pattern"], data["start"], data["end"],
                                   data.get("file_time", "00:00:00"), data.get("filename", ""))
        else:
            items = [{"url": data["url"], "name": data.get("name", "")}]
        return self._desktop.call(self._desktop.queue.add(
            items, data["directory"], data["streams"], data.get("scheduled_at"),
            daily=bool(data.get("template") and data.get("daily", True)),
        ))

    def action(self, job_id, action, when=None):
        self._desktop.call(self._desktop.queue.action(job_id, action, when))

    def cancel_scheduled(self):
        return self._desktop.call(self._desktop.queue.cancel_scheduled())

    def browse(self, directory):
        result = self._desktop.window.create_file_dialog(webview.FileDialog.FOLDER, directory=directory)
        return result[0] if result else None

    def open_folder(self, job_id=None):
        directory = self._desktop.options["directory"]
        if job_id is not None:
            job = next((job for job in self.jobs()["jobs"] if job["id"] == job_id), None)
            if job is None:
                raise ValueError("Запись не найдена.")
            directory = job["directory"]
        folder = validate_directory(directory)
        if not folder.is_dir():
            raise ValueError("Папка недоступна. Проверьте путь и подключение диска.")
        os.startfile(folder, "explore")


def run(base: Path, check=None):
    desktop = Desktop(base)
    try:
        desktop.start()
        webview.settings["ALLOW_FILE_URLS"] = False
        desktop.window = webview.create_window(
            APP_NAME, html=load_ui(), js_api=Api(desktop), width=1160, height=760,
            min_size=(760, 540), hidden=check is not None, text_select=True,
            background_color="#f2f5f8",
        )
        if check is None:
            desktop.window.events.closing += desktop.confirm_close
        webview.start(check, args=(desktop.window,) if check else None, private_mode=True,
                      icon=str(RESOURCES / "download.ico"),
                      storage_path=str(base / "browser"))
    finally:
        desktop.close()


def self_test():
    passed = threading.Event()

    def check(window):
        try:
            if not window.events.loaded.wait(15):
                return
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if window.evaluate_js("document.body.dataset.ready === 'yes'"):
                    break
                time.sleep(0.1)
            if not window.evaluate_js("""
                (() => {
                    document.querySelector('#connectionMode').click();
                    document.querySelector('[name=proxyMode][value=custom]').click();
                    const proxy = !document.querySelector('#customProxy').disabled;
                    document.querySelector('#editor').close();
                    document.querySelector('[data-page="history"]').click();
                    const history = !document.querySelector('#history').hidden;
                    document.querySelector('[data-page="schedule"]').click();
                    document.querySelector('#newJob').click();
                    document.querySelector('#batch').click();
                    if (!document.querySelector('#later').checked) return false;
                    document.querySelector('#start').value = '2026-12-19';
                    const end = document.querySelector('#end');
                    end.value = '2027-02-28';
                    end.dispatchEvent(new Event('input', {bubbles:true}));
                    if (document.querySelector('#seriesMode').value !== 'daily') return false;
                    document.querySelector('#pattern').value = 'https://example.invalid/export-{date}.zip';
                    document.querySelector('#submitJob').click();
                    return proxy && history && !!document.querySelector('#checkSpeed') &&
                        getComputedStyle(document.body).display === 'grid';
                })()
            """):
                return
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if window.evaluate_js("""
                    !document.querySelector('#editor').open &&
                    document.querySelectorAll('#plannedList .job').length === 72 &&
                    new Set([...document.querySelectorAll('#plannedList .job b')].map(b => b.textContent)).size === 72 &&
                    document.querySelector('#plannedList').textContent.includes('export-2027-02-28.zip')
                """):
                    passed.set()
                    break
                time.sleep(0.1)
        finally:
            window.destroy()

    with TemporaryDirectory() as temp:
        base = Path(temp)
        (base / "settings.json").write_text(json.dumps({"directory": temp, "streams": 0}), encoding="utf-8")
        run(base, check)
    if not passed.is_set():
        raise RuntimeError("Не удалось проверить запуск интерфейса.")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        try:
            run(Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AsyncDownload")
        except Exception as error:
            if sys.platform != "win32":
                raise
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, str(error), APP_NAME, 0x10)
            raise SystemExit(1)
