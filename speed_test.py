"""A bounded download-only connection check, independent of the file queue."""

import asyncio
import statistics
import time

import aiohttp

from connection import Connection, ProxySettings, proxy_error

ENDPOINT = "https://speed.cloudflare.com/__down"
STREAMS = 4
SAMPLE_BYTES = 4 * 1024 * 1024
SAMPLE_SECONDS = 10


class SpeedTest:
    def __init__(self):
        self._task = None
        self._result = {"status": "idle"}

    async def command(self, action: str, proxy: ProxySettings) -> dict:
        if action == "start":
            if not self._task or self._task.done():
                self._result = dict(status="running", mode=proxy.mode, received=0,
                                    limit=SAMPLE_BYTES * STREAMS, seconds=SAMPLE_SECONDS,
                                    latency=None, speed=0, elapsed=0, samples=[])
                self._task = asyncio.create_task(self._run(proxy))
        elif action == "cancel":
            await self.close()
        elif action != "status":
            raise ValueError("Неизвестная команда проверки скорости.")
        return {**self._result, "samples": list(self._result.get("samples", ()))}

    async def close(self):
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._result["status"] = "cancelled"

    async def _run(self, proxy: ProxySettings):
        try:
            async with asyncio.timeout(30):
                async with Connection(proxy).session(
                    STREAMS, aiohttp.ClientTimeout(total=None, connect=8, sock_read=8)
                ) as session:
                    await self._measure(session)
        except Exception as exc:
            while isinstance(exc, ExceptionGroup):
                exc = exc.exceptions[0]
            message = proxy_error(exc)
            if not message:
                if isinstance(exc, TimeoutError):
                    message = "Сервер не ответил вовремя. Проверьте соединение и повторите тест."
                elif isinstance(exc, aiohttp.ClientResponseError):
                    message = f"Сервис проверки вернул ошибку HTTP {exc.status}."
                elif isinstance(exc, RuntimeError) and "://" not in str(exc):
                    message = str(exc)
                else:
                    message = "Не удалось связаться с Cloudflare. Проверьте интернет и настройки прокси."
            self._result.update(status="error", error=message)
        else:
            self._result.update(status="done", finished_at=time.time())

    async def _measure(self, session: aiohttp.ClientSession):
        result = self._result

        nonce = time.time_ns()

        def request(size):
            return session.get(ENDPOINT, params={"bytes": size, "cache": nonce},
                               headers={"Cache-Control": "no-store"}, allow_redirects=False)

        def validate(response, expected):
            response.raise_for_status()
            if (response.status != 200 or response.content_type == "text/html"
                    or response.content_length not in (None, expected)):
                raise RuntimeError("Вместо тестовых данных получен неожиданный ответ сервера.")

        # Resolve the route and warm up DNS, TLS and the connection before timing.
        durations = []
        for _ in range(4):
            start = time.monotonic()
            async with request(0) as response:
                validate(response, 0)
                if await response.content.read(1):
                    raise RuntimeError("Ошибка проверки задержки. Повторите тест.")
            durations.append((time.monotonic() - start) * 1000)
        result["latency"] = statistics.median(durations[1:])

        def update():
            result["elapsed"] = time.monotonic() - started
            result["speed"] = result["received"] / max(result["elapsed"], 0.001)
            samples = result["samples"]
            if (not samples or result["elapsed"] - samples[-1][0] >= 0.12
                    or result["received"] - samples[-1][1] >= 512 * 1024):
                samples.append((result["elapsed"], result["received"], result["speed"]))

        async def sample():
            received = 0
            async with request(SAMPLE_BYTES) as response:
                validate(response, SAMPLE_BYTES)
                async for chunk in response.content.iter_chunked(128 * 1024):
                    received += len(chunk)
                    if received > SAMPLE_BYTES:
                        raise RuntimeError("Получен неверный объём тестовых данных.")
                    result["received"] += len(chunk)
                    update()
            if received != SAMPLE_BYTES:
                raise RuntimeError("Соединение прервалось во время измерения.")

        started = time.monotonic()
        try:
            async with asyncio.timeout(SAMPLE_SECONDS):
                async with asyncio.TaskGroup() as group:
                    for _ in range(STREAMS):
                        group.create_task(sample())
        except TimeoutError:
            if not result["received"]:
                raise
        update()
