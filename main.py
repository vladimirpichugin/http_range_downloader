import argparse
import asyncio
import math
import os
import re
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote

import aiohttp
from yarl import URL

from connection import Connection, ProxySettings

try:
    import resource
except ImportError:
    resource = None

STREAM_CANDIDATES = [4, 8, 12, 16]

CHUNK_SIZE = 4 * 1024 * 1024
CONNECT_TIMEOUT = 30
SOCK_CONNECT_TIMEOUT = 30
SOCK_READ_TIMEOUT = 300

MAX_RETRIES_PER_PART = 30
PROGRESS_INTERVAL = 0.5

MIN_PART_SIZE = 64 * 1024 * 1024
BENCH_BYTES_PER_STREAM = 16 * 1024 * 1024
MAX_STREAMS_HARD = 64
RESERVED_FDS = 64


@dataclass(frozen=True)
class Source:
    url: URL
    size: int | None
    ranges: bool
    validator: str | None = None


@dataclass
class PartProgress:
    start: int
    end: int
    downloaded: int = 0
    retries: int = 0
    status: str = "wait"
    started_at: float = 0.0
    initial_bytes: int = 0

    @property
    def size(self) -> int:
        return self.end - self.start + 1

    @property
    def speed(self) -> float:
        if self.started_at <= 0:
            return 0.0
        elapsed = max(time.monotonic() - self.started_at, 1e-6)
        return max(0, self.downloaded - self.initial_bytes) / elapsed


@dataclass(frozen=True)
class Checkpoint:
    """Offsets count actual writes. The length of a preallocated file is not progress."""
    name: str
    size: int
    mtime_ns: int
    device: int
    inode: int
    validator: str | None
    offsets: list[int]

    @classmethod
    def capture(cls, partial: Path, source: Source, parts: list[PartProgress]):
        info = partial.stat()
        offsets = [
            p.downloaded if p.downloaded < p.size or p.status == "done" else 0
            for p in parts
        ]
        return cls(partial.name, info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino,
                   source.validator, offsets)

    def owned_file(self, folder: Path) -> Path | None:
        # A saved job must never reopen or remove an unrelated file at the same path.
        if not re.fullmatch(r"AsyncDownload-[a-zA-Z0-9_]+\.part", self.name):
            return None
        path = folder / self.name
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and (info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino)
                == (self.size, self.mtime_ns, self.device, self.inode)):
            return path
        return None

    def discard(self, folder: Path) -> None:
        partial = self.owned_file(folder)
        if partial:
            partial.unlink(missing_ok=True)

    def restore(self, source: Source) -> list[PartProgress] | None:
        if (not source.ranges or source.size != self.size or self.validator != source.validator
                or not 1 <= len(self.offsets) <= min(MAX_STREAMS_HARD, self.size)):
            return None
        parts = build_parts(self.size, len(self.offsets))
        for part, offset in zip(parts, self.offsets):
            if type(offset) is not int or not 0 <= offset <= part.size:
                return None
            part.downloaded = part.initial_bytes = offset
            if offset == part.size:
                part.status = "done"
        return parts


@dataclass
class TransferState:
    checkpoint: Checkpoint | None = None
    keep_on_stop: bool = False
    proxy: ProxySettings = ProxySettings()


def format_bytes(value: float) -> str:
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    value = float(value)

    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.2f} {unit}"
        value /= 1024

    return f"{value:.2f} TiB"


def format_speed(value: float) -> str:
    return f"{format_bytes(value)}/s"


def format_eta(seconds: float) -> str:
    if not math.isfinite(seconds) or seconds < 0:
        return "--:--:--"

    seconds = int(seconds)
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def get_fd_soft_limit() -> int | None:
    if resource is None:
        return None

    try:
        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    except Exception:
        return None

    if soft < 0:
        return None

    return int(soft)


def get_local_stream_cap() -> int:
    fd_soft_limit = get_fd_soft_limit()
    if fd_soft_limit is None:
        return MAX_STREAMS_HARD

    return max(1, min(MAX_STREAMS_HARD, (fd_soft_limit - RESERVED_FDS) // 2))


def get_size_stream_cap(total_size: int) -> int:
    return max(1, min(MAX_STREAMS_HARD, total_size // MIN_PART_SIZE))


def get_reasonable_stream_cap(total_size: int) -> int:
    return max(1, min(get_local_stream_cap(), get_size_stream_cap(total_size), MAX_STREAMS_HARD))


def build_timeout() -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(
        total=None,
        connect=CONNECT_TIMEOUT,
        sock_connect=SOCK_CONNECT_TIMEOUT,
        sock_read=SOCK_READ_TIMEOUT,
    )


def request_url(value: str) -> URL:
    if re.search(r"[\s\x00-\x1f\x7f]", value):
        raise ValueError("Ссылка содержит пробелы или управляющие символы.")
    url = URL(value)
    if "%" not in value:
        return url
    # Keep IDNA and host normalization, but preserve existing escapes in signed targets.
    raw = URL(value, encoded=True)
    if re.search(r"%(?![0-9a-fA-F]{2})", raw.raw_path_qs):
        return url
    safe = "/!$&'()*+,;=:@%"
    return URL.build(scheme=url.scheme, authority=url.raw_authority,
                     path=quote(raw.raw_path, safe=safe),
                     query_string=quote(raw.raw_query_string, safe=safe + "?"), encoded=True)


async def probe(session: aiohttp.ClientSession, url: str) -> Source:
    target = request_url(url)
    # A connection can break before the first response, before part retries apply.
    for delay in (0.5, 1, 2):
        try:
            return await _probe_once(session, target)
        except aiohttp.ClientConnectorError:
            raise
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError):
            await asyncio.sleep(delay)
    return await _probe_once(session, target)


async def _probe_once(session: aiohttp.ClientSession, url: URL) -> Source:
    # A real range request also works for servers that reject HEAD or misreport Accept-Ranges.
    async with session.get(url, headers={"Range": "bytes=0-0"}) as response:
        final_url = response.url
        if response.status in (400, 416):
            # Some servers reject Range entirely, and empty files have no byte 0.
            return Source(final_url, None, False)
        response.raise_for_status()
        if response.status == 206:
            match = re.fullmatch(r"bytes 0-0/([1-9][0-9]*)", response.headers.get("Content-Range", ""), re.I)
            if not match:
                raise RuntimeError("Сервер вернул неверный диапазон при проверке файла.")
            tag = response.headers.get("ETag", "")
            validator = tag if tag.startswith('"') else response.headers.get("Last-Modified")
            return Source(final_url, int(match[1]), True, validator)
        if response.status != 200:
            raise RuntimeError(f"Вместо файла сервер вернул HTTP {response.status}.")
        return Source(final_url, response.content_length, False)


async def bench_one(
        session: aiohttp.ClientSession,
        url: URL,
        start: int,
        end: int,
) -> None:
    headers = {"Range": f"bytes={start}-{end}"}
    received = 0

    async with session.get(url, headers=headers) as response:
        if response.status != 206:
            raise RuntimeError(f"Ожидал 206, получил {response.status}")

        async for chunk in response.content.iter_chunked(CHUNK_SIZE):
            received += len(chunk)

    expected = end - start + 1
    if received != expected:
        raise RuntimeError(f"Получено {received} байт вместо {expected}.")


async def benchmark_stream_count(
        url: URL,
        total_size: int,
        candidates: list[int],
        connection: Connection,
) -> int:
    good_results: list[tuple[int, float]] = []

    for streams in candidates:
        if streams < 1:
            continue

        if streams > get_reasonable_stream_cap(total_size):
            continue

        bench_part = min(BENCH_BYTES_PER_STREAM, max(1, total_size // streams))
        required = bench_part * streams

        if required > total_size:
            continue

        async with connection.session(streams, build_timeout()) as session:
            started_at = time.monotonic()
            try:
                async with asyncio.TaskGroup() as group:
                    for index in range(streams):
                        start = index * bench_part
                        group.create_task(bench_one(session, url, start, start + bench_part - 1))
            except ExceptionGroup:
                break

            elapsed = max(time.monotonic() - started_at, 1e-6)
            speed = required / elapsed
            good_results.append((streams, speed))

    if not good_results:
        return min(4, get_reasonable_stream_cap(total_size))

    good_results.sort(key=lambda item: item[1], reverse=True)
    return good_results[0][0]


def build_parts(total_size: int, streams: int) -> list[PartProgress]:
    part_size = total_size // streams
    parts: list[PartProgress] = []
    start = 0

    for index in range(streams):
        end = total_size - 1 if index == streams - 1 else start + part_size - 1
        parts.append(PartProgress(start=start, end=end))
        start = end + 1

    return parts


async def download_part(
        session: aiohttp.ClientSession,
        source: Source,
        output_path: Path,
        part: PartProgress,
) -> None:
    part.started_at = time.monotonic()
    while True:
        headers = {}
        if source.ranges:
            start = part.start + part.downloaded
            headers["Range"] = f"bytes={start}-{part.end}"
            if source.validator:
                headers["If-Range"] = source.validator
        else:
            # Without ranges a retry must restart from the beginning.
            part.downloaded = 0

        try:
            part.status = "connect"
            async with session.get(source.url, headers=headers) as response:
                response.raise_for_status()
                if source.ranges:
                    expected = f"bytes {start}-{part.end}/{source.size}"
                    actual = response.headers.get("Content-Range", "").lower()
                    if response.status != 206 or actual != expected:
                        raise RuntimeError("Файл изменился или сервер вернул неверный диапазон.")
                elif response.status != 200:
                    raise RuntimeError(f"Вместо файла сервер вернул HTTP {response.status}.")

                length = response.content_length
                if source.size is None:
                    part.end = (length or 0) - 1
                elif length is not None and length != part.size - part.downloaded:
                    raise RuntimeError("Размер ответа не совпадает с запрошенным размером.")

                part.status = "work"
                known_size = source.size is not None or length is not None
                with output_path.open("r+b" if source.ranges else "wb", buffering=0) as file:
                    file.seek(part.start + part.downloaded)
                    async for chunk in response.content.iter_chunked(CHUNK_SIZE):
                        if known_size and part.downloaded + len(chunk) > part.size:
                            raise RuntimeError("Сервер прислал больше данных, чем ожидалось.")
                        if file.write(chunk) != len(chunk):
                            raise OSError("Не удалось записать все данные на диск.")
                        part.downloaded += len(chunk)

                if not known_size:
                    part.end = part.downloaded - 1
                if part.downloaded != part.size:
                    raise aiohttp.ClientPayloadError("Получен неполный файл.")
                part.status = "done"
                return

        except aiohttp.ClientSSLError:
            raise
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError,
                aiohttp.ClientResponseError, TimeoutError) as exc:
            if isinstance(exc, aiohttp.ClientResponseError) and exc.status not in (408, 429, 500, 502, 503, 504):
                raise
            if part.retries >= MAX_RETRIES_PER_PART:
                part.status = "failed"
                raise RuntimeError(f"Обрыв соединения. Исчерпаны все попытки ({part.retries}).") from exc
            part.retries += 1
            part.status = f"retry#{part.retries}"
            # If the server failed while closing a full segment, fetch that segment again.
            if part.downloaded == part.size:
                part.downloaded = 0
            await asyncio.sleep(2 ** min(part.retries - 1, 3))


async def download_parts(
        session: aiohttp.ClientSession,
        source: Source,
        partial: Path,
        parts: list[PartProgress],
        report: Callable[[dict], None],
) -> None:
    last_time = time.monotonic()
    last_bytes = sum(p.downloaded for p in parts)
    tasks = [asyncio.create_task(download_part(session, source, partial, part))
             for part in parts if part.status != "done"]
    try:
        pending = tasks
        while pending:
            done, pending = await asyncio.wait(
                pending, timeout=PROGRESS_INTERVAL, return_when=asyncio.FIRST_EXCEPTION
            )
            for task in done:
                task.result()
            now = time.monotonic()
            downloaded = sum(part.downloaded for part in parts)
            report({
                "phase": "download",
                "total": sum(part.size for part in parts),
                "downloaded": downloaded,
                "speed": max(0, downloaded - last_bytes) / max(now - last_time, 1e-6),
                "parts": [
                    {"downloaded": p.downloaded, "size": p.size, "status": p.status,
                     "retries": p.retries, "speed": p.speed}
                    for p in parts
                ],
            })
            last_bytes, last_time = downloaded, now
    finally:
        # Close every writer before deleting the temporary file, including on Windows.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # A cancellation or failure can land between progress notifications.
        downloaded = sum(p.downloaded for p in parts)
        if downloaded != last_bytes:
            report({"phase": "download", "total": sum(p.size for p in parts),
                    "downloaded": downloaded, "speed": 0, "parts": []})


async def transfer(url: str, output: Path, streams: int, report: Callable[[dict], None],
                   state: TransferState | None = None) -> None:
    """Download to a new file, reporting snapshots on the caller's event loop."""
    if not 0 <= streams <= MAX_STREAMS_HARD:
        raise ValueError(f"Укажите от 1 до {MAX_STREAMS_HARD} потоков или 0 для автоподбора.")
    if output.exists():
        raise FileExistsError(f"Файл уже существует: {output.name}")
    output.parent.mkdir(parents=True, exist_ok=True)
    state = state or TransferState()
    saved = state.checkpoint
    report({"phase": "probe", "total": saved.size if saved else 0, "speed": 0, "parts": [],
            "downloaded": sum(saved.offsets) if saved else 0, "resumable": True if saved else None})
    partial = None
    parts = None
    try:
        connection = Connection(state.proxy)
        async with connection.session(MAX_STREAMS_HARD, build_timeout()) as session:
            source = await probe(session, url)
            total = source.size or 0
            if saved:
                previous = saved.owned_file(output.parent)
                if previous:
                    parts = saved.restore(source)
                    if parts:
                        partial = previous
                    else:
                        previous.unlink()
                state.checkpoint = None
            if not parts:
                cap = get_reasonable_stream_cap(total) if source.ranges else 1
                if streams == 0 and cap >= min(STREAM_CANDIDATES):
                    report({"phase": "benchmark", "total": total, "downloaded": 0, "speed": 0, "parts": []})
                    streams = await benchmark_stream_count(source.url, total, STREAM_CANDIDATES, connection)
                parts = build_parts(total, min(cap, streams or 4))
                with NamedTemporaryFile(dir=output.parent, prefix="AsyncDownload-", suffix=".part",
                                        delete=False) as file:
                    partial = Path(file.name)
                    if source.ranges:
                        file.truncate(total)
            report({"phase": "download", "resumable": source.ranges, "total": total,
                    "downloaded": sum(p.downloaded for p in parts), "speed": 0, "parts": []})
            await download_parts(session, source, partial, parts, report)

        if partial.stat().st_size != sum(part.size for part in parts):
            raise RuntimeError("Размер скачанного файла не совпадает с ожидаемым.")

        # POSIX rename can overwrite a file created while we were downloading.
        if os.name == "nt":
            partial.rename(output)
        else:
            os.link(partial, output)
    except asyncio.CancelledError:
        # download_parts has stopped all writers before this point. Use exact offsets,
        # including bytes received since the last periodic progress notification.
        if state.keep_on_stop and partial and parts:
            downloaded = sum(p.downloaded for p in parts)
            if source.ranges and downloaded:
                state.checkpoint = Checkpoint.capture(partial, source, parts)
                downloaded = sum(state.checkpoint.offsets)
                partial = None
            report({"phase": "download", "total": sum(p.size for p in parts),
                    "downloaded": downloaded, "speed": 0, "parts": [], "resumable": source.ranges})
        raise
    finally:
        if partial:
            partial.unlink(missing_ok=True)


def print_progress(snapshot: dict) -> None:
    if snapshot["phase"] == "probe":
        print("Проверка файла…")
        return
    if snapshot["phase"] == "benchmark":
        print("Подбор количества потоков…")
        return

    total = snapshot["total"]
    downloaded = snapshot["downloaded"]
    speed = snapshot["speed"]
    percent = f"{downloaded * 100 / total:6.2f}%" if total else "—"
    eta = (total - downloaded) / speed if speed and total else float("inf")
    lines = [
        f"Общий прогресс: {percent} | "
        f"{format_bytes(downloaded)} / {format_bytes(total) if total else '—'} | "
        f"{format_speed(speed)} | ETA {format_eta(eta)}"
    ]
    for index, part in enumerate(snapshot["parts"]):
        size = part["size"]
        percent = f"{part['downloaded'] * 100 / size:6.2f}%" if size else "—"
        lines.append(
            f"[{index:02d}] {percent} | "
            f"{format_bytes(part['downloaded'])} / {format_bytes(size) if size else '—'} | "
            f"{format_speed(part['speed'])} | {part['status']}"
        )
    print("\033[2J\033[H" if sys.stdout.isatty() else "-" * 80 + "\n", end="")
    print("\n".join(lines), flush=True)


def _cli_items(args: argparse.Namespace) -> list[dict]:
    if args.template is not None:
        if args.urls or not args.start or not args.end:
            raise ValueError("Для серии укажите --template, --start и --end без отдельных URL.")
        from download_templates import template_items

        file_time = args.time if args.time is not None else "00:00:00"
        return template_items(args.template, args.start, args.end, file_time, args.filename)
    if not args.urls:
        raise ValueError("Укажите хотя бы один URL или шаблон --template с диапазоном дат.")
    if args.start is not None or args.end is not None or args.time is not None:
        raise ValueError("Параметры --start, --end и --time требуют --template.")
    if args.filename and len(args.urls) > 1:
        raise ValueError("Параметр --filename подходит для одного URL или серии по шаблону.")
    return [{"url": url, "name": args.filename} for url in args.urls]


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Скачивает файлы по ссылкам или по шаблону за каждый день выбранного периода.",
        allow_abbrev=False,
    )
    parser.add_argument("urls", metavar="URL", nargs="*", help="одна или несколько ссылок HTTP или HTTPS")
    parser.add_argument("-o", "--output", metavar="DIR", type=Path, default=Path.home() / "Downloads",
                        help="папка для файлов (по умолчанию ~/Downloads)")
    parser.add_argument("--streams", metavar="N", type=int, default=0,
                        help=f"от 1 до {MAX_STREAMS_HARD} потоков, по умолчанию 0 для автоподбора")
    parser.add_argument("--filename", metavar="NAME", default="",
                        help="имя файла для одной ссылки или шаблон имени для серии")
    series = parser.add_argument_group("Серия по датам")
    series.add_argument("--template", metavar="URL_PATTERN",
                        help="шаблон ссылки с полями {date}, {time}, {YYYY}, {MM}, {DD}, {HH}, {mm}, {ss}")
    series.add_argument("--start", metavar="YYYY-MM-DD", help="первый день серии")
    series.add_argument("--end", metavar="YYYY-MM-DD", help="последний день включительно")
    series.add_argument("--time", metavar="HH:MM:SS", help="время в шаблоне (по умолчанию 00:00:00)")
    args = parser.parse_intermixed_args(argv)
    if not 0 <= args.streams <= MAX_STREAMS_HARD:
        parser.error(f"Укажите от 1 до {MAX_STREAMS_HARD} потоков или 0 для автоподбора.")

    from download_queue import _available, _error, _source, _url_key, validate_directory

    try:
        directory = validate_directory(str(args.output.expanduser().absolute()))
        jobs = []
        names, urls = set(), set()
        next_suffix = {}
        for item in _cli_items(args):
            url, name = _source(item)
            key = _url_key(url)
            if key in urls:
                continue
            urls.add(key)
            name = _available(directory, name, names, next_suffix)
            names.add(name.casefold())
            jobs.append((url, name))
    except (ValueError, RuntimeError) as exc:
        parser.error(str(exc))

    failures = 0
    for index, (url, filename) in enumerate(jobs, start=1):
        output = directory / filename
        print(f"\n=== [{index}/{len(jobs)}] {filename} ===")
        try:
            await transfer(url, output, args.streams, print_progress)
        except Exception as exc:
            failures += 1
            print(f"Ошибка загрузки {filename}. {_error(exc)}", file=sys.stderr)
        else:
            print(f"Готово. Файл сохранён в {output}")

    if failures:
        print(f"\nНе удалось скачать {failures} из {len(jobs)} файлов.", file=sys.stderr)
        return 1

    print(f"\nВсе файлы скачаны ({len(jobs)}).")
    return 0


if __name__ == "__main__":
    # Redirected streams may use a Windows code page without Cyrillic.
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    # Avoid Windows Proactor socket shutdown errors when closing concurrent connections.
    raise SystemExit(asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop))
