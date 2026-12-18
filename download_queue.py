"""Single-loop download queue. SQLite owns job state, progress lives in memory."""

import asyncio
import errno
import json
import math
import sqlite3
import time
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import aiohttp

import main
from connection import ProxySettings, proxy_error
from download_templates import check_name as _check_name, source as _source, validate_template


_TERMINAL = {"completed", "failed", "cancelled"}


def validate_directory(value: str) -> Path:
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("Укажите полный путь к папке загрузок.")
    folder = Path(value)
    if folder.drive.startswith(("\\\\?\\", "\\\\.\\")):
        raise ValueError("Укажите обычную папку загрузок.")
    for part in folder.parts[1:]:
        _check_name(part)
    return folder


def _check_schedule(when: float) -> None:
    if type(when) not in (int, float) or not time.time() < when < 253402300800:
        raise ValueError("Укажите дату и время в будущем.")


def daily_timestamp(first: float, day: int) -> float:
    """Keep local clock time across month boundaries and daylight saving changes."""
    if not day:
        return first
    try:
        local = datetime.fromtimestamp(first) + timedelta(days=day)
        stamp = local.timestamp()
        if datetime.fromtimestamp(stamp) != local:
            raise ValueError
        return stamp
    except (ValueError, OverflowError, OSError):
        raise ValueError("В выбранном периоде это местное время недоступно. Измените время запуска.") from None


def _url_key(url: str) -> tuple:
    # Compare the actual request target, keeping signed query strings intact.
    target = main.request_url(url)
    return target.scheme, target.raw_host, target.port, target.raw_path_qs


def _available(folder: Path, name: str, reserved: set[str], next_suffix: dict[str, int] | None = None) -> str:
    candidate = name
    # A query-only date can give every URL in the batch the same basename.
    key = name.casefold()
    number = next_suffix.get(key, 1) if next_suffix is not None else 1
    while candidate.casefold() in reserved or (folder / candidate).exists() or (folder / candidate).is_symlink():
        candidate = f"{Path(name).stem} ({number}){Path(name).suffix}"
        _check_name(candidate)
        number += 1
    if next_suffix is not None:
        next_suffix[key] = number
    return candidate


def _error(exc: Exception) -> str:
    # aiohttp exception strings may include signed URLs, including after redirects.
    if reason := proxy_error(exc):
        return reason
    if isinstance(exc, aiohttp.ClientResponseError):
        return f"Сервер вернул ошибку HTTP {exc.status}."
    if isinstance(exc, TimeoutError):
        return "Сервер не ответил вовремя. Повторите загрузку."
    if isinstance(exc, aiohttp.ClientSSLError):
        return "Не удалось проверить сертификат сервера."
    if isinstance(exc, aiohttp.ClientConnectorError):
        return "Не удалось подключиться к серверу. Проверьте адрес и доступность сайта."
    if isinstance(exc, (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError)):
        return "Соединение прервалось до получения файла. Повторите загрузку."
    if isinstance(exc, aiohttp.ClientError):
        return "Сбой соединения. Проверьте ссылку и подключение к сети."
    if isinstance(exc, FileExistsError):
        return "Файл с таким именем уже существует. Повторите загрузку."
    if isinstance(exc, OSError):
        if exc.errno == errno.ENOSPC:
            return "На диске недостаточно места."
        return "Не удалось записать файл. Проверьте папку и права доступа."
    if isinstance(exc, RuntimeError) and "?" not in str(exc) and "://" not in str(exc):
        return str(exc)[:500] or "Не удалось скачать файл."
    return "Не удалось скачать файл. Проверьте ссылку и повторите попытку."


def _history_speed(row: sqlite3.Row) -> tuple[float | None, bool]:
    if row["status"] not in _TERMINAL or not row["downloaded"]:
        return None, False
    amount, elapsed = row["timed_bytes"], row["active_seconds"]
    if amount is None and row["status"] == "completed":
        # Older versions recorded only the wall clock times of the last attempt.
        start, end = row["started_at"], row["finished_at"]
        if not (isinstance(start, (int, float)) and isinstance(end, (int, float)) and 0 < start < end):
            return None, False
        elapsed, amount = end - start, row["downloaded"]
    if amount is None or amount <= 0 or elapsed is None or not 0 < elapsed < math.inf:
        return None, False
    return amount / elapsed, row["timed_bytes"] != row["downloaded"]


class DownloadQueue:
    def __init__(self, db_path: Path):
        self._path = db_path
        self.proxy = ProxySettings()
        self._worker: asyncio.Task | None = None
        self._active: asyncio.Task | None = None
        self._progress = {}
        self._closing = False
        self._stop_status = None
        self._state = main.TransferState()

    async def start(self) -> None:
        if self._worker is not None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self._path, timeout=0)
        self._db.row_factory = sqlite3.Row
        try:
            # Two application windows must not start the same scheduled transfer.
            self._db.execute("PRAGMA locking_mode=EXCLUSIVE")
            with self._db:
                self._db.execute("""
                    CREATE TABLE IF NOT EXISTS jobs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT, name TEXT,
                        directory TEXT, streams INTEGER, status TEXT, created_at REAL,
                        scheduled_at REAL, started_at REAL, finished_at REAL,
                        error TEXT DEFAULT '', total INTEGER DEFAULT 0, downloaded INTEGER DEFAULT 0
                    )
                """)
                self._db.execute("CREATE INDEX IF NOT EXISTS by_status ON jobs(status, scheduled_at)")
                columns = {row["name"] for row in self._db.execute("PRAGMA table_info(jobs)")}
                if "checkpoint" not in columns:
                    self._db.execute("ALTER TABLE jobs ADD COLUMN checkpoint TEXT")
                if "active_seconds" not in columns:
                    self._db.execute("ALTER TABLE jobs ADD COLUMN active_seconds REAL DEFAULT 0")
                if "timed_bytes" not in columns:
                    self._db.execute("ALTER TABLE jobs ADD COLUMN timed_bytes INTEGER")
                if "original_url" not in columns:
                    self._db.execute("ALTER TABLE jobs ADD COLUMN original_url TEXT")
                self._db.execute("UPDATE jobs SET status='queued', started_at=NULL WHERE status='running'")
                self._db.execute("""
                    CREATE TABLE IF NOT EXISTS templates (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
                        pattern TEXT NOT NULL, filename TEXT NOT NULL, file_time TEXT NOT NULL,
                        directory TEXT NOT NULL, streams INTEGER NOT NULL
                    )
                """)
                if self._db.execute("PRAGMA user_version").fetchone()[0] < 2:
                    self._db.execute("PRAGMA user_version=2")
        except sqlite3.Error as exc:
            self._db.close()
            if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise RuntimeError("Очередь уже открыта в другом окне программы.") from exc
            raise
        self._wake = asyncio.Event()
        self._closing = False
        self._worker = asyncio.create_task(self._run())

    async def close(self) -> None:
        if self._worker is None:
            return
        self._closing = True
        self._wake.set()
        if self._active and not self._stop_status:
            self._stop("queued")
        try:
            await self._worker
        finally:
            self._db.close()
            self._worker = None

    def _stop(self, status: str):
        self._stop_status = status
        self._state.keep_on_stop = status != "cancelled"
        self._active.cancel()

    def _promote(self) -> None:
        if self._closing or not self._worker or self._worker.done():
            raise RuntimeError("Очередь остановлена. Перезапустите программу.")
        now = time.time()
        if not self._db.execute(
            "SELECT 1 FROM jobs WHERE status='scheduled' AND scheduled_at<=? LIMIT 1", (now,)
        ).fetchone():
            return
        with self._db:
            self._db.execute(
                "UPDATE jobs SET status='queued' WHERE status='scheduled' AND scheduled_at<=?", (now,)
            )
        self._wake.set()

    async def snapshot(self) -> list[dict]:
        self._promote()
        jobs = []
        for row in self._db.execute("SELECT * FROM jobs ORDER BY id"):
            job = dict(row, speed=0, parts=[], phase="", resumable=None)
            job["average_speed"], job["speed_estimated"] = _history_speed(row)
            del job["active_seconds"], job["timed_bytes"], job["original_url"]
            saved = job.pop("checkpoint")
            if job["status"] in {"paused", "queued", "running"} and job["downloaded"]:
                job["resumable"] = bool(saved)
            if job["status"] == "running":
                job.update(self._progress)
            jobs.append(job)
        return jobs

    async def updates(self, revision: int | None) -> dict:
        """Only send progress when the persisted queue has not changed."""
        self._promote()
        if revision == self._db.total_changes:
            return {"revision": revision, "progress": dict(self._progress) if self._active else None}
        jobs = await self.snapshot()
        for job in jobs:
            job["host"] = urlsplit(job.pop("url")).hostname
        return {"revision": self._db.total_changes, "jobs": jobs}

    async def job_url(self, job_id: int) -> str:
        """Only fetch a potentially signed address for an explicit clipboard request."""
        self._promote()
        row = self._db.execute("SELECT COALESCE(original_url, url) FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise ValueError("Загрузка не найдена.")
        return row[0]

    async def templates(self) -> list[dict]:
        return [dict(row) for row in self._db.execute("SELECT * FROM templates ORDER BY id")]

    async def save_template(self, data: dict) -> int:
        template_id = data.get("id")
        title = data.get("title", "")
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 100:
            raise ValueError("Укажите название шаблона до 100 символов.")
        title = title.strip()
        pattern = data.get("pattern", "")
        filename = data.get("filename", "")
        file_time = data.get("file_time", "00:00:00")
        validate_template(pattern, file_time, filename)
        folder = validate_directory(data.get("directory"))
        streams = data.get("streams", 0)
        if type(streams) is not int or not 0 <= streams <= main.MAX_STREAMS_HARD:
            raise ValueError(f"Допустимое число потоков от 0 до {main.MAX_STREAMS_HARD}.")
        for row in self._db.execute("SELECT id, title FROM templates"):
            if row["id"] != template_id and row["title"].casefold() == title.casefold():
                raise ValueError("Шаблон с таким названием уже есть. Выберите другое название.")
        values = (title, pattern.strip(), filename.strip(), file_time, str(folder), streams)
        with self._db:
            if template_id is None:
                return self._db.execute(
                    "INSERT INTO templates(title, pattern, filename, file_time, directory, streams) VALUES (?,?,?,?,?,?)",
                    values,
                ).lastrowid
            if type(template_id) is not int or not self._db.execute(
                "UPDATE templates SET title=?, pattern=?, filename=?, file_time=?, directory=?, streams=? WHERE id=?",
                (*values, template_id),
            ).rowcount:
                raise ValueError("Шаблон не найден.")
        return template_id

    async def delete_template(self, template_id: int) -> None:
        with self._db:
            if type(template_id) is not int or not self._db.execute(
                "DELETE FROM templates WHERE id=?", (template_id,)
            ).rowcount:
                raise ValueError("Шаблон не найден.")

    async def add(self, items: list[dict], directory: str, streams: int,
                  scheduled_at: float | None = None, *, daily: bool = False) -> int:
        self._promote()
        if not isinstance(items, list) or not items:
            raise ValueError("Добавьте хотя бы одну ссылку.")
        if type(streams) is not int or not 0 <= streams <= main.MAX_STREAMS_HARD:
            raise ValueError(f"Допустимое число потоков от 0 до {main.MAX_STREAMS_HARD}.")
        if scheduled_at is not None:
            _check_schedule(scheduled_at)
        folder = validate_directory(directory)
        status = "scheduled" if scheduled_at is not None else "queued"
        urls, names = set(), set()
        for row in self._db.execute(
            "SELECT url, directory, name FROM jobs WHERE status IN ('queued','scheduled','running','paused')"
        ):
            urls.add(_url_key(row["url"]))
            if Path(row["directory"]) == folder:
                names.add(row["name"].casefold())
        created = time.time()
        next_suffix = {}
        added = 0
        with self._db:
            for index, item in enumerate(items):
                url, name = _source(item)
                key = _url_key(url)
                if key in urls:
                    continue
                # Skipped duplicates must not shift later archives to an earlier date.
                when = daily_timestamp(scheduled_at, index) if daily and scheduled_at is not None else scheduled_at
                name = _available(folder, name, names, next_suffix)
                urls.add(key)
                names.add(name.casefold())
                original = item["url"].strip()
                self._db.execute(
                    """INSERT INTO jobs (url, name, directory, streams, status, created_at, scheduled_at, original_url)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (url, name, str(folder), streams, status, created, when,
                     original if original != url else None),
                )
                added += 1
        if not added:
            if len(items) == 1:
                raise ValueError("Эта ссылка уже есть в очереди или расписании.")
            raise ValueError("Все ссылки уже есть в очереди или расписании. Новых заданий нет.")
        self._wake.set()
        return added

    async def cancel_scheduled(self) -> int:
        # A job may have reached its deadline while the dialog was open.
        self._promote()
        with self._db:
            count = self._db.execute(
                "UPDATE jobs SET status='cancelled', finished_at=?, error='' WHERE status='scheduled'",
                (time.time(),),
            ).rowcount
        if count:
            self._wake.set()
        return count

    async def action(self, job_id: int, action: str, scheduled_at: float | None = None) -> None:
        self._promote()
        job = self._db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not job:
            raise ValueError("Загрузка не найдена.")
        status = job["status"]
        if status in _TERMINAL and action == "retry":
            item = {"url": job["original_url"] or job["url"], "name": job["name"]}
            await self.add([item], job["directory"], job["streams"])
            return
        if status == "running" and action in {"pause", "cancel"} and self._active:
            if self._active.done() or self._stop_status:
                raise ValueError("Состояние загрузки уже изменилось.")
            self._stop("paused" if action == "pause" else "cancelled")
            await asyncio.gather(self._active, return_exceptions=True)
            return
        with self._db:
            if status in _TERMINAL and action == "remove":
                self._db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            elif status in {"queued", "scheduled", "paused"} and action == "cancel":
                if job["checkpoint"]:
                    saved = main.Checkpoint(**json.loads(job["checkpoint"]))
                    try:
                        saved.discard(Path(job["directory"]))
                    except OSError as exc:
                        raise ValueError("Не удалось удалить временный файл. Проверьте доступ к папке.") from exc
                self._db.execute(
                    "UPDATE jobs SET status='cancelled', finished_at=?, checkpoint=NULL, error='' WHERE id=?",
                    (time.time(), job_id),
                )
            elif status == "queued" and action == "pause":
                self._db.execute("UPDATE jobs SET status='paused' WHERE id=?", (job_id,))
            elif status == "paused" and action == "resume":
                self._db.execute("UPDATE jobs SET status='queued', error='' WHERE id=?", (job_id,))
            elif status == "scheduled" and action == "start":
                self._db.execute("UPDATE jobs SET status='queued', scheduled_at=NULL WHERE id=?", (job_id,))
            elif status == "scheduled" and action == "reschedule":
                _check_schedule(scheduled_at)
                self._db.execute("UPDATE jobs SET scheduled_at=? WHERE id=?", (scheduled_at, job_id))
            else:
                raise ValueError("Действие недоступно для этой загрузки.")
        self._wake.set()

    async def _run(self) -> None:
        while not self._closing:
            self._wake.clear()
            self._promote()
            job = self._db.execute("""
                SELECT * FROM jobs WHERE status='queued'
                ORDER BY COALESCE(scheduled_at, created_at), id LIMIT 1
            """).fetchone()
            if job:
                await self._execute(job)
                continue
            when = self._db.execute("SELECT MIN(scheduled_at) FROM jobs WHERE status='scheduled'").fetchone()[0]
            # Recheck wall time after sleep or a system clock adjustment.
            timeout = min(30, max(0, when - time.time())) if when else None
            try:
                async with asyncio.timeout(timeout):
                    await self._wake.wait()
            except TimeoutError:
                pass

    async def _execute(self, job: sqlite3.Row) -> None:
        self._progress = {"phase": "probe", "downloaded": job["downloaded"], "total": job["total"]}
        elapsed = job["active_seconds"]
        timed_bytes = job["timed_bytes"] or 0
        started = None
        offset = 0

        def report(progress):
            nonlocal started, offset, elapsed, timed_bytes
            self._progress.update(progress)
            if started is None and progress.get("phase") == "download":
                # The first download report follows the probe and automatic benchmark.
                started = monotonic()
                offset = progress["downloaded"] if job["checkpoint"] else 0
                if not offset:  # Source changed, checkpoint lost or no Range support.
                    elapsed, timed_bytes = 0.0, 0

        self._stop_status = None
        self._state = main.TransferState(proxy=self.proxy)
        status, error = "completed", ""
        try:
            if job["checkpoint"]:
                self._state.checkpoint = main.Checkpoint(**json.loads(job["checkpoint"]))
            folder = Path(job["directory"])
            folder.mkdir(parents=True, exist_ok=True)
            # A different program may have written the file while the job was scheduled.
            name = _available(folder, job["name"], set())
            with self._db:
                self._db.execute(
                    "UPDATE jobs SET status='running', name=?, started_at=? WHERE id=?",
                    (name, time.time(), job["id"]),
                )
            self._active = asyncio.create_task(
                main.transfer(job["url"], folder / name, job["streams"], report, self._state)
            )
            await self._active
        except asyncio.CancelledError:
            status = self._stop_status or "cancelled"
        except Exception as exc:
            # A failed probe on resume leaves the previous checkpoint intact.
            status = "paused" if self._state.checkpoint else "failed"
            error = _error(exc)
        finally:
            if started is not None:
                elapsed += monotonic() - started
                timed_bytes += self._progress["downloaded"] - offset
            self._active = None
        saved = self._state.checkpoint
        if status == "cancelled" and saved:
            try:
                saved.discard(folder)
                saved = None
            except OSError:
                status, error = "paused", "Не удалось удалить временный файл. Проверьте доступ к папке."
        with self._db:
            self._db.execute(
                """UPDATE jobs SET status=?, finished_at=?, error=?, total=?, downloaded=?, checkpoint=?,
                   active_seconds=?, timed_bytes=?,
                   started_at=CASE WHEN ?='queued' THEN NULL ELSE started_at END WHERE id=?""",
                (status, time.time() if status in _TERMINAL else None, error,
                 self._progress["total"], self._progress["downloaded"],
                 json.dumps(asdict(saved)) if saved else None, elapsed, timed_bytes, status, job["id"]),
            )
