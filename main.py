import asyncio
import math
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import aiohttp

try:
    import resource
except ImportError:
    resource = None

URL = "https://static.secrets.su/example.zip"
OUTPUT = Path("example.zip")

REQUESTED_STREAMS = 0
AUTO_TUNE = True
STREAM_CANDIDATES = [4, 8, 12, 16]

CHUNK_SIZE = 4 * 1024 * 1024
CONNECT_TIMEOUT = 30
SOCK_CONNECT_TIMEOUT = 30
SOCK_READ_TIMEOUT = 300

MAX_RETRIES_PER_PART = 30
PROGRESS_INTERVAL = 1.0

MIN_PART_SIZE = 64 * 1024 * 1024
BENCH_BYTES_PER_STREAM = 16 * 1024 * 1024
MAX_STREAMS_HARD = 64
RESERVED_FDS = 64


@dataclass
class PartProgress:
    index: int
    start: int
    end: int
    downloaded: int = 0
    retries: int = 0
    status: str = "wait"
    last_error: str = ""
    started_at: float = 0.0

    @property
    def size(self) -> int:
        return self.end - self.start + 1

    @property
    def percent(self) -> float:
        if self.size <= 0:
            return 100.0
        return min(100.0, self.downloaded * 100.0 / self.size)

    @property
    def speed(self) -> float:
        if self.started_at <= 0:
            return 0.0
        elapsed = max(time.monotonic() - self.started_at, 1e-6)
        return self.downloaded / elapsed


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


def build_connector(streams: int) -> aiohttp.TCPConnector:
    return aiohttp.TCPConnector(
        limit=streams,
        limit_per_host=streams,
        force_close=True,
        enable_cleanup_closed=True,
        ssl=False,
    )


def build_headers() -> dict[str, str]:
    return {
        "Accept-Encoding": "identity",
        "Connection": "close",
        "User-Agent": "Python/3.12 aiohttp range-downloader",
    }


async def probe(session: aiohttp.ClientSession, url: str) -> tuple[str, int, bool]:
    async with session.head(url, allow_redirects=True) as response:
        response.raise_for_status()
        final_url = str(response.url)
        content_length = response.headers.get("Content-Length")
        accept_ranges = (response.headers.get("Accept-Ranges") or "").lower()

    if content_length and accept_ranges == "bytes":
        return final_url, int(content_length), True

    async with session.get(
            url,
            headers={"Range": "bytes=0-0"},
            allow_redirects=True,
    ) as response:
        final_url = str(response.url)

        if response.status == 206:
            content_range = response.headers.get("Content-Range", "")
            total_size = content_range.rsplit("/", 1)[-1]
            if total_size.isdigit():
                return final_url, int(total_size), True

        response.raise_for_status()
        content_length = response.headers.get("Content-Length")
        if content_length and content_length.isdigit():
            return final_url, int(content_length), False

    raise RuntimeError("Не смог определить размер файла")


async def bench_one(
        session: aiohttp.ClientSession,
        url: str,
        start: int,
        end: int,
) -> int:
    headers = {"Range": f"bytes={start}-{end}"}
    received = 0

    async with session.get(url, headers=headers) as response:
        if response.status != 206:
            raise RuntimeError(f"Ожидал 206, получил {response.status}")

        async for chunk in response.content.iter_chunked(CHUNK_SIZE):
            received += len(chunk)

    expected = end - start + 1
    if received != expected:
        raise RuntimeError(f"bench получил {received}, ожидал {expected}")

    return received


async def benchmark_stream_count(
        url: str,
        total_size: int,
        candidates: list[int],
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

        timeout = build_timeout()
        connector = build_connector(streams)

        async with aiohttp.ClientSession(
                timeout=timeout,
                headers=build_headers(),
                auto_decompress=False,
                connector=connector,
        ) as session:
            tasks = []
            cursor = 0

            for _ in range(streams):
                start = cursor
                end = start + bench_part - 1
                tasks.append(asyncio.create_task(bench_one(session, url, start, end)))
                cursor = end + 1

            started_at = time.monotonic()

            try:
                results = await asyncio.gather(*tasks)
            except Exception:
                break

            elapsed = max(time.monotonic() - started_at, 1e-6)
            speed = sum(results) / elapsed
            good_results.append((streams, speed))

    if not good_results:
        return 4

    good_results.sort(key=lambda item: item[1], reverse=True)
    return good_results[0][0]


def build_parts(total_size: int, streams: int) -> list[PartProgress]:
    part_size = total_size // streams
    parts: list[PartProgress] = []
    start = 0

    for index in range(streams):
        end = total_size - 1 if index == streams - 1 else start + part_size - 1
        parts.append(PartProgress(index=index, start=start, end=end))
        start = end + 1

    return parts


async def download_range(
        session: aiohttp.ClientSession,
        url: str,
        output_path: Path,
        part: PartProgress,
) -> None:
    if part.started_at == 0.0:
        part.started_at = time.monotonic()

    while part.downloaded < part.size:
        current_start = part.start + part.downloaded
        headers = {"Range": f"bytes={current_start}-{part.end}"}

        try:
            part.status = "connect"

            async with session.get(url, headers=headers) as response:
                if response.status != 206:
                    raise RuntimeError(f"Ожидал 206, получил {response.status}")

                part.status = "work"
                part.last_error = ""

                with open(output_path, "r+b", buffering=0) as file:
                    file.seek(current_start)

                    async for chunk in response.content.iter_chunked(CHUNK_SIZE):
                        file.write(chunk)
                        part.downloaded += len(chunk)

                        if part.status != "work":
                            part.status = "work"

                        if part.last_error:
                            part.last_error = ""

            if part.downloaded >= part.size:
                part.status = "done"
                part.last_error = ""
                return

        except Exception as exc:
            part.retries += 1
            part.status = f"retry#{part.retries}"
            part.last_error = str(exc)

            if part.retries > MAX_RETRIES_PER_PART:
                part.status = "failed"
                raise RuntimeError(
                    f"Поток {part.index} превысил лимит retry: {part.last_error}"
                ) from exc

            await asyncio.sleep(min(10, 2 ** min(part.retries - 1, 3)))

    part.status = "done"
    part.last_error = ""


async def download_single(
        session: aiohttp.ClientSession,
        url: str,
        output_path: Path,
) -> None:
    async with session.get(url) as response:
        response.raise_for_status()

        with open(output_path, "wb", buffering=0) as file:
            async for chunk in response.content.iter_chunked(CHUNK_SIZE):
                file.write(chunk)


def render_progress(parts: list[PartProgress], total_size: int, started_at: float) -> str:
    total_downloaded = sum(part.downloaded for part in parts)
    total_percent = 100.0 if total_size <= 0 else total_downloaded * 100.0 / total_size

    elapsed = max(time.monotonic() - started_at, 1e-6)
    total_speed = total_downloaded / elapsed
    remaining = max(0, total_size - total_downloaded)
    eta = remaining / total_speed if total_speed > 0 else float("inf")

    lines = [
        f"Общий прогресс: {total_percent:6.2f}% | "
        f"{format_bytes(total_downloaded)} / {format_bytes(total_size)} | "
        f"{format_speed(total_speed)} | ETA {format_eta(eta)}"
    ]

    for part in parts:
        status = part.status
        if part.last_error:
            status = f"{status} | {part.last_error}"

        lines.append(
            f"[{part.index:02d}] "
            f"{part.percent:6.2f}% | "
            f"{format_bytes(part.downloaded)} / {format_bytes(part.size)} | "
            f"{format_speed(part.speed)} | "
            f"{status}"
        )

    return "\n".join(lines)


async def progress_reporter(
        parts: list[PartProgress],
        total_size: int,
        stop_event: asyncio.Event,
) -> None:
    started_at = time.monotonic()

    while not stop_event.is_set():
        text = render_progress(parts, total_size, started_at)

        if sys.stdout.isatty():
            print("\033[2J\033[H", end="")
        else:
            print("-" * 80)

        print(text, flush=True)

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=PROGRESS_INTERVAL)
        except asyncio.TimeoutError:
            pass

    text = render_progress(parts, total_size, started_at)

    if sys.stdout.isatty():
        print("\033[2J\033[H", end="")
    else:
        print("-" * 80)

    print(text, flush=True)


async def main() -> None:
    timeout = build_timeout()

    async with aiohttp.ClientSession(
            timeout=timeout,
            headers=build_headers(),
            auto_decompress=False,
            connector=build_connector(MAX_STREAMS_HARD),
    ) as session:
        final_url, total_size, can_range = await probe(session, URL)

    print(f"URL: {final_url}")
    print(f"Размер файла: {format_bytes(total_size)} ({total_size} bytes)")
    print(f"Range support: {'yes' if can_range else 'no'}")
    print(f"fd_soft_limit: {get_fd_soft_limit()}")
    print(f"local_stream_cap: {get_local_stream_cap()}")
    print(f"size_stream_cap: {get_size_stream_cap(total_size)}")
    print(f"reasonable_stream_cap: {get_reasonable_stream_cap(total_size)}")

    if not can_range:
        async with aiohttp.ClientSession(
                timeout=timeout,
                headers=build_headers(),
                auto_decompress=False,
                connector=build_connector(1),
        ) as session:
            await download_single(session, final_url, OUTPUT)
        print("Готово. Сервер без Range, скачал в 1 поток.")
        return

    if AUTO_TUNE:
        selected_streams = await benchmark_stream_count(
            final_url,
            total_size,
            STREAM_CANDIDATES,
        )
    elif REQUESTED_STREAMS > 0:
        selected_streams = min(REQUESTED_STREAMS, get_reasonable_stream_cap(total_size))
    else:
        selected_streams = min(8, get_reasonable_stream_cap(total_size))

    print(f"selected_streams: {selected_streams}")

    parts = build_parts(total_size, selected_streams)

    with open(OUTPUT, "wb") as file:
        file.truncate(total_size)

    stop_event = asyncio.Event()

    async with aiohttp.ClientSession(
            timeout=timeout,
            headers=build_headers(),
            auto_decompress=False,
            connector=build_connector(selected_streams),
    ) as session:
        reporter_task = asyncio.create_task(
            progress_reporter(parts, total_size, stop_event)
        )

        try:
            tasks = [
                asyncio.create_task(download_range(session, final_url, OUTPUT, part))
                for part in parts
            ]
            await asyncio.gather(*tasks)
        finally:
            stop_event.set()
            await reporter_task

    print(f"Готово: {OUTPUT} ({total_size} bytes)")


if __name__ == "__main__":
    asyncio.run(main())
