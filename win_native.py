"""Windows services used by the desktop bridge. No DLL loads at import time."""

import base64
import ctypes as ct
import sys
import time
from ctypes import wintypes as wt


class _Blob(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("data", ct.c_void_p)]


def _require_windows():
    if sys.platform != "win32":
        raise RuntimeError("Эта функция доступна только в Windows.")


def _dpapi(data: bytes, *, decrypt: bool) -> bytes:
    _require_windows()
    crypt = ct.WinDLL("crypt32")
    kernel = ct.WinDLL("kernel32")
    kernel.LocalFree.argtypes = [wt.HLOCAL]
    kernel.LocalFree.restype = wt.HLOCAL
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    # Both functions accept NULL for the optional description and prompt.
    operation.argtypes = [ct.POINTER(_Blob), ct.c_void_p, ct.POINTER(_Blob),
                          ct.c_void_p, ct.c_void_p, wt.DWORD, ct.POINTER(_Blob)]
    operation.restype = wt.BOOL
    buffer = ct.create_string_buffer(data)
    source = _Blob(len(data), ct.addressof(buffer))
    result = _Blob()
    try:
        # CRYPTPROTECT_UI_FORBIDDEN, without CRYPTPROTECT_LOCAL_MACHINE.
        if not operation(ct.byref(source), None, None, None, None, 1, ct.byref(result)):
            if decrypt:
                raise RuntimeError("Не удалось прочитать пароль прокси. Введите его заново.")
            raise RuntimeError("Windows не удалось защитить пароль прокси.")
        return ct.string_at(result.data, result.size)
    finally:
        ct.memset(buffer, 0, len(data))
        if result.data:
            ct.memset(result.data, 0, result.size)
            kernel.LocalFree(result.data)


def protect_password(password: str) -> str:
    if password == "":
        return ""
    encrypted = _dpapi(password.encode("utf-8"), decrypt=False)
    return base64.b64encode(encrypted).decode("ascii")


def unprotect_password(blob: str) -> str:
    if blob == "":
        return ""
    try:
        encrypted = base64.b64decode(blob, validate=True)
        return _dpapi(encrypted, decrypt=True).decode("utf-8")
    except (TypeError, ValueError):
        raise RuntimeError("Не удалось прочитать пароль прокси. Введите его заново.") from None


def _clipboard_api():
    _require_windows()
    kernel = ct.WinDLL("kernel32")
    user = ct.WinDLL("user32")
    kernel.GlobalAlloc.argtypes = [wt.UINT, ct.c_size_t]
    kernel.GlobalAlloc.restype = wt.HGLOBAL
    kernel.GlobalLock.argtypes = [wt.HGLOBAL]
    kernel.GlobalLock.restype = ct.c_void_p
    kernel.GlobalUnlock.argtypes = [wt.HGLOBAL]
    kernel.GlobalFree.argtypes = [wt.HGLOBAL]
    kernel.GlobalFree.restype = wt.HGLOBAL
    user.CreateWindowExW.argtypes = [
        wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ct.c_int, ct.c_int, ct.c_int,
        ct.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, ct.c_void_p,
    ]
    user.CreateWindowExW.restype = wt.HWND
    user.DestroyWindow.argtypes = [wt.HWND]
    user.OpenClipboard.argtypes = [wt.HWND]
    user.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    user.SetClipboardData.restype = wt.HANDLE
    return kernel, user


def copy_text(value: str) -> None:
    """Set CF_UNICODETEXT. WebView bridge workers have no active window of their own."""
    kernel, user = _clipboard_api()
    if "\0" in value:
        raise RuntimeError("Ссылка содержит недопустимый символ.")
    data = (value + "\0").encode("utf-16-le")
    failure = "Не удалось скопировать ссылку в буфер обмена."
    # HWND_MESSAGE creates a private invisible owner for EmptyClipboard.
    owner = user.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, -3, None, None, None)
    if not owner:
        raise RuntimeError(failure)
    handle = None
    try:
        handle = kernel.GlobalAlloc(2, len(data))  # GMEM_MOVEABLE
        if not handle:
            raise RuntimeError(failure)
        address = kernel.GlobalLock(handle)
        if not address:
            raise RuntimeError(failure)
        try:
            ct.memmove(address, data, len(data))
        finally:
            kernel.GlobalUnlock(handle)

        for _ in range(10):
            if user.OpenClipboard(owner):
                break
            time.sleep(0.03)
        else:
            raise RuntimeError("Буфер обмена занят. Повторите копирование.")
        try:
            if not user.EmptyClipboard() or not user.SetClipboardData(13, handle):
                raise RuntimeError(failure)
            handle = None  # Ownership has passed to Windows.
        finally:
            user.CloseClipboard()
    finally:
        if handle:
            kernel.GlobalFree(handle)
        user.DestroyWindow(owner)
