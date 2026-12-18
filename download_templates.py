"""Expand date-based download templates and validate individual download sources."""

import re
from datetime import date, time
from urllib.parse import unquote, urlsplit


_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", re.I)
_MARKER = re.compile(r"\{(date|time|YYYY|MM|DD|HH|mm|ss)\}")


def check_name(name: str) -> None:
    if (
        not name or name.endswith((".", " "))
        or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
        or _DEVICE.fullmatch(name.partition(".")[0].rstrip())
        or len(name.encode("utf-16-le")) > 510
    ):
        raise ValueError("Недопустимое имя файла или папки. Проверьте длину и символы.")


def source(item: dict) -> tuple[str, str]:
    """Return the request URL and the explicit or inferred Windows filename."""
    if not isinstance(item, dict) or not isinstance(item.get("url"), str):
        raise ValueError("Укажите ссылку для скачивания.")
    url = item["url"].strip()
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.port == 0
            or re.search(r"[\\\s\x00-\x1f\x7f]", url)
        ):
            raise ValueError
    except ValueError:
        raise ValueError("Проверьте ссылку. Нужен адрес HTTP или HTTPS без логина и пароля.") from None
    name = item.get("name", "")
    if not isinstance(name, str):
        raise ValueError("Проверьте имя файла.")
    name = name or unquote(parsed.path.rsplit("/", 1)[-1]) or "download.bin"
    check_name(name)
    return parsed._replace(fragment="").geturl(), name


def _item(pattern: str, day: date, file_time: str, filename: str) -> dict:
    iso = day.isoformat()
    fields = {
        "date": iso, "YYYY": iso[:4], "MM": iso[5:7], "DD": iso[8:],
        "time": file_time.replace(":", "-"), "HH": file_time[:2], "mm": file_time[3:5], "ss": file_time[6:],
    }

    def expand(text: str) -> str:
        return _MARKER.sub(lambda match: fields[match[1]], text)

    # Keep signed queries and the original fragment intact for copying.
    item = {"url": expand(pattern), "name": expand(filename)}
    source(item)
    return item


def validate_template(pattern: str, file_time: str = "00:00:00", filename: str = "") -> None:
    """Validate a saved template without requiring a download period."""
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError("Укажите шаблон ссылки.")
    if not isinstance(filename, str):
        raise ValueError("Проверьте шаблон имени файла.")
    for text in (pattern, filename):
        if re.search(r"[{}]", _MARKER.sub("", text)):
            raise ValueError("Неизвестный маркер или лишняя фигурная скобка в шаблоне.")
    try:
        parsed = urlsplit(pattern.strip())
    except ValueError:
        raise ValueError("Проверьте адрес сервера в шаблоне ссылки.") from None
    if "{" in parsed.netloc:
        raise ValueError("Адрес сервера и порт должны быть указаны без маркеров.")
    # Fragments do not reach the server, so a date there cannot distinguish files.
    markers = set(_MARKER.findall(parsed.path + "?" + parsed.query))
    if "date" not in markers and not {"YYYY", "MM", "DD"} <= markers:
        raise ValueError("Добавьте в путь или параметры ссылки {date} либо все три маркера {YYYY}, {MM}, {DD}.")
    try:
        if len(file_time) != 8 or time.fromisoformat(file_time).isoformat() != file_time:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Укажите время файла в формате ЧЧ:ММ:СС.") from None
    _item(pattern.strip(), date.min, file_time, filename)


def template_items(pattern: str, start: str, end: str,
                   file_time: str = "00:00:00", filename: str = "") -> list[dict]:
    """Create one item per calendar day, including both ends of the interval."""
    validate_template(pattern, file_time, filename)
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if first.isoformat() != start or last.isoformat() != end:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Проверьте даты начала и конца периода.") from None
    if last < first:
        raise ValueError("Конец периода должен быть не раньше начала.")
    pattern = pattern.strip()
    return [_item(pattern, date.fromordinal(day), file_time, filename)
            for day in range(first.toordinal(), last.toordinal() + 1)]
