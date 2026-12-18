"""HTTP sessions shared by file probes, range transfers and the speed test."""

import asyncio
import ipaddress
import re
from dataclasses import asdict, dataclass, field, replace

import aiohttp
from aiohttp_socks import ProxyConnectionError, ProxyConnector, ProxyError, ProxyTimeoutError
from yarl import URL

import win_native
from system_proxy import system_proxy


def _host(host: str) -> str:
    host = host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    try:
        domain = host.rstrip(".").encode("idna").decode("ascii")
        if len(domain) <= 253 and all(
            re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?", s)
            for s in domain.split(".")
        ):
            return domain.lower()
    except UnicodeError:
        pass
    raise ValueError("Укажите IP-адрес или имя сервера без протокола и порта.")


@dataclass(frozen=True)
class ProxySettings:
    mode: str = "none"
    scheme: str = "http"
    host: str = ""
    port: int = 8080
    username: str = ""
    password_blob: str = field(default="", repr=False)

    def __post_init__(self):
        if self.mode not in ("none", "system", "custom") or self.scheme not in ("http", "https", "socks5"):
            raise ValueError("Выберите режим и тип прокси.")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("Порт прокси должен быть от 1 до 65535.")
        if not all(isinstance(s, str) for s in (self.host, self.username, self.password_blob)):
            raise ValueError("Проверьте параметры прокси.")
        if self.host or self.mode == "custom":
            _host(self.host)
        if re.search(r"[:\x00-\x1f]", self.username) or len(self.username.encode()) > 255:
            raise ValueError("Проверьте логин прокси. Двоеточие в логине недопустимо.")
        if self.password_blob and not self.username:
            raise ValueError("Для авторизации на прокси укажите логин.")

    def public(self):
        data = asdict(self)
        data["has_password"] = bool(data.pop("password_blob"))
        return data

    def edited(self, data: dict):
        mode = data["mode"]
        if mode != "custom":
            return replace(self, mode=mode)
        new = ProxySettings(mode, data["scheme"], _host(data["host"]), data["port"], data["username"].strip())
        password = data.get("password", "")
        if new.scheme == "socks5" and len(password.encode()) > 255:
            raise ValueError("Слишком длинный пароль SOCKS5 (максимум 255 байт).")
        # Never forward an existing password to a newly entered host or login.
        if (not password and not data.get("forget_password")
                and new == replace(self, mode=mode, password_blob="")):
            return replace(new, password_blob=self.password_blob)
        return replace(new, password_blob=win_native.protect_password(password))


class Connection:
    """One immutable proxy selection per operation, including all its redirects."""

    def __init__(self, proxy: ProxySettings):
        self.proxy = proxy
        self._password = win_native.unprotect_password(proxy.password_blob) if proxy.mode == "custom" else ""
        self._routes = {}
        self._lock = asyncio.Lock()

    async def _route(self, request, handler):
        if self.proxy.mode == "system":
            key = str(request.url)
            async with self._lock:
                if key not in self._routes:
                    self._routes[key] = await asyncio.to_thread(system_proxy, key)
                route = self._routes[key]
            if not route:
                return await handler(request)
            try:
                proxy = URL(route)
                if proxy.scheme not in ("http", "https") or not proxy.host or not proxy.port:
                    raise ValueError
                user, password = proxy.user, proxy.password
                server = proxy.with_user(None)
            except ValueError:
                raise RuntimeError("Проверьте системный прокси. Нужен сервер HTTP или HTTPS.") from None
        else:
            server = URL.build(scheme=self.proxy.scheme, host=self.proxy.host, port=self.proxy.port)
            user, password = self.proxy.username, self._password

        # For HTTPS, the credentials belong to the CONNECT request only.
        headers = {}
        if user:
            auth = aiohttp.encode_basic_auth(user, password or "")
            headers["Proxy-Authorization"] = auth
            if not request.is_ssl():
                request.headers["Proxy-Authorization"] = auth
        request.update_proxy(server, None, headers)
        return await handler(request)

    def session(self, streams: int, timeout: aiohttp.ClientTimeout) -> aiohttp.ClientSession:
        limits = dict(limit=streams, limit_per_host=streams, enable_cleanup_closed=True)
        middlewares = ()
        proxy = self.proxy
        if proxy.mode == "custom" and proxy.scheme == "socks5":
            connector = ProxyConnector(host=proxy.host, port=proxy.port, rdns=True,
                                       username=proxy.username or None, password=self._password or None, **limits)
        else:
            connector = aiohttp.TCPConnector(**limits)
            if proxy.mode != "none":
                middlewares = (self._route,)
        return aiohttp.ClientSession(
            connector=connector, timeout=timeout, middlewares=middlewares, trust_env=False,
            headers={"Accept-Encoding": "identity", "User-Agent": "AsyncDownload/1.0"},
            auto_decompress=False,
        )


def proxy_error(exc: Exception) -> str | None:
    if isinstance(exc, aiohttp.ClientResponseError) and exc.status == 407:
        return "Прокси отклонил авторизацию. Проверьте логин и пароль."
    if isinstance(exc, (aiohttp.ClientHttpProxyError, aiohttp.ClientProxyConnectionError,
                        ProxyConnectionError, ProxyError, ProxyTimeoutError)):
        return "Не удалось подключиться через прокси. Проверьте адрес, порт и авторизацию."
    return None
