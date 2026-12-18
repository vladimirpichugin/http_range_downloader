"""Resolve the current user's proxy for one HTTP(S) destination, off the UI thread."""

import ctypes as ct
import re
import sys
from ctypes.wintypes import BOOL, DWORD, LPCWSTR, LPVOID
from functools import cache
from urllib.parse import SplitResult, urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment


_BAD_PROXY = "Проверьте адрес и порт системного прокси. Поддерживаются HTTP и HTTPS."
_BAD_PAC = "Не удалось получить настройки прокси из сценария PAC. Проверьте параметры сети Windows."
_NO_PROXY, _NAMED_PROXY = 1, 3
_AUTO_DETECT, _CONFIG_URL = 1, 2
_AUTODETECTION_FAILED = 12180


# Use pointers for strings allocated by WinHTTP so that the original pointers
# remain available to GlobalFree after copying the text.
class _Config(ct.Structure):
    _fields_ = [("auto", BOOL), ("pac", LPVOID), ("proxy", LPVOID), ("bypass", LPVOID)]


class _AutoOptions(ct.Structure):
    _fields_ = [("flags", DWORD), ("detect", DWORD), ("pac", LPCWSTR),
                ("reserved", LPVOID), ("reserved2", DWORD), ("auto_logon", BOOL)]


class _ProxyInfo(ct.Structure):
    _fields_ = [("access", DWORD), ("proxy", LPVOID), ("bypass", LPVOID)]


@cache
def _api():
    http = ct.WinDLL("winhttp", use_last_error=True)
    http.WinHttpGetIEProxyConfigForCurrentUser.argtypes = [ct.POINTER(_Config)]
    http.WinHttpOpen.argtypes = [LPCWSTR, DWORD, LPCWSTR, LPCWSTR, DWORD]
    http.WinHttpOpen.restype = LPVOID
    http.WinHttpCloseHandle.argtypes = [LPVOID]
    http.WinHttpGetProxyForUrl.argtypes = [LPVOID, LPCWSTR, ct.POINTER(_AutoOptions), ct.POINTER(_ProxyInfo)]
    free = ct.WinDLL("kernel32").GlobalFree
    free.argtypes = [LPVOID]
    free.restype = LPVOID
    return http, free


def _windows_config() -> tuple[bool, str, str, str]:
    http, free = _api()
    config = _Config()
    if not http.WinHttpGetIEProxyConfigForCurrentUser(ct.byref(config)):
        if ct.get_last_error() == 2:  # ERROR_FILE_NOT_FOUND: no per-user configuration.
            return False, "", "", ""
        raise RuntimeError("Не удалось прочитать системные настройки прокси Windows.")
    strings = (config.pac, config.proxy, config.bypass)
    try:
        return bool(config.auto), *(ct.wstring_at(p) if p else "" for p in strings)
    finally:
        for pointer in strings:
            if pointer:
                free(pointer)


def _automatic(url: str, pac: str) -> tuple[str, str] | None:
    """Return proxy and bypass lists. Only absent WPAD configuration allows fallback."""
    http, free = _api()
    session = http.WinHttpOpen("Async Download", _NO_PROXY, None, None, 0)
    if not session:
        raise RuntimeError(_BAD_PAC)
    # Ask WinHTTP to discover the script through DHCP and DNS only if Windows
    # auto-discovery is enabled and no explicit PAC URL was supplied.
    options = _AutoOptions(_CONFIG_URL, 0, pac) if pac else _AutoOptions(_AUTO_DETECT, 3)
    info = _ProxyInfo()
    try:
        if not http.WinHttpGetProxyForUrl(session, url, ct.byref(options), ct.byref(info)):
            if not pac and ct.get_last_error() == _AUTODETECTION_FAILED:
                return None
            raise RuntimeError(_BAD_PAC)
        if info.access == _NO_PROXY:
            return "", ""
        if info.access != _NAMED_PROXY or not info.proxy:
            raise RuntimeError(_BAD_PAC)
        names = ct.wstring_at(info.proxy)
        if not names.strip():
            raise RuntimeError(_BAD_PAC)
        return names, ct.wstring_at(info.bypass) if info.bypass else ""
    finally:
        for pointer in (info.proxy, info.bypass):
            if pointer:
                free(pointer)
        http.WinHttpCloseHandle(session)


def _proxy_url(value: str) -> str:
    if "://" not in value:
        value = "http://" + value
    parsed = urlsplit(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.port == 0 or parsed.netloc.endswith(":") or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment or re.search(r"[\s\\\x00-\x1f]", value)):
        raise RuntimeError(_BAD_PROXY)
    return value.rstrip("/")


def _windows_proxy(target: SplitResult, proxies: str, bypass: str) -> str | None:
    host = target.hostname
    port = target.port or (443 if target.scheme == "https" else 80)
    authority = f"[{host}]" if ":" in host else host
    for mask in re.findall(r"[^;\s]+", bypass.lower()):
        if mask == "<local>" and "." not in host and ":" not in host:
            return None
        pattern = re.escape(mask).replace(r"\*", ".*").replace(r"\?", ".")
        if any(re.fullmatch(pattern, item) for item in (host, authority, f"{authority}:{port}")):
            return None

    choices = {}
    for item in re.findall(r"[^;\s]+", proxies):
        scheme, sep, server = item.partition("=")
        if not sep:
            scheme, server = "", item
        elif scheme.lower() not in ("http", "https", "ftp", "socks") or not server:
            raise RuntimeError(_BAD_PROXY)
        choices.setdefault(scheme.lower(), server)
    selected = choices.get(target.scheme, choices.get(""))
    if selected:
        return _proxy_url(selected)
    if not choices or "socks" in choices:
        raise RuntimeError(_BAD_PROXY)
    return None  # The user has configured a proxy only for other protocols.


def system_proxy(url: str) -> str | None:
    """Prefer Windows settings for the active connection, then *_PROXY variables."""
    try:
        target = urlsplit(url)
        if target.scheme not in ("http", "https") or not target.hostname:
            raise ValueError
        if sys.platform == "win32":
            auto, pac, proxies, bypass = _windows_config()
            if pac or auto:
                result = _automatic(url, pac)
                if result is not None:
                    return _windows_proxy(target, *result) if result[0] else None
            if proxies:
                return _windows_proxy(target, proxies, bypass)

        env = getproxies_environment()
        value = env.get(target.scheme) or env.get("all")
        if value and not proxy_bypass_environment(target.netloc, env):
            return _proxy_url(value)
        return None
    except (OSError, ValueError):
        # A URL or an environment proxy may include credentials.
        raise RuntimeError(_BAD_PROXY) from None
