import sys
import unittest
from unittest.mock import patch

from download_templates import source, template_items, validate_template


PATTERN = "https://example.test/data/{date}.zip"


class TemplateTests(unittest.TestCase):
    def test_inclusive_leap_day_and_default_time(self):
        pattern = "https://example.test/{date}/{time}.dat"
        with patch.dict(sys.modules, {"_strptime": None}):
            items = template_items(pattern, "2024-02-28", "2024-03-01")
        self.assertEqual(items, [
            {"url": "https://example.test/2024-02-28/00-00-00.dat", "name": ""},
            {"url": "https://example.test/2024-02-29/00-00-00.dat", "name": ""},
            {"url": "https://example.test/2024-03-01/00-00-00.dat", "name": ""},
        ])
        self.assertEqual(source(items[1])[1], "00-00-00.dat")

    def test_split_date_and_time_markers_across_new_year(self):
        pattern = "http://[::1]:8080/{YYYY}/{MM}/get?day={DD}&at={HH}{mm}{ss}"
        filename = "Отчёт {DD}.{MM}.{YYYY} {time} ({HH}-{mm}-{ss}).csv"
        self.assertIsNone(validate_template(pattern, "06:51:09", filename))
        items = template_items(pattern, "2026-12-31", "2027-01-01", "06:51:09", filename)
        self.assertEqual(items, [
            {"url": "http://[::1]:8080/2026/12/get?day=31&at=065109",
             "name": "Отчёт 31.12.2026 06-51-09 (06-51-09).csv"},
            {"url": "http://[::1]:8080/2027/01/get?day=01&at=065109",
             "name": "Отчёт 01.01.2027 06-51-09 (06-51-09).csv"},
        ])

    def test_query_escapes_order_and_fragment_survive_literal_substitution(self):
        pattern = "https://EXAMPLE.test/export?sig=A%2bb+c%3D&d={date}&d={date}&key=%7Bdate%7D#part-{DD}"
        item, = template_items(pattern, "2025-03-04", "2025-03-04", filename="data-{date}.zip")
        self.assertEqual(item, {
            "url": "https://EXAMPLE.test/export?sig=A%2bb+c%3D&d=2025-03-04&d=2025-03-04&key=%7Bdate%7D#part-04",
            "name": "data-2025-03-04.zip",
        })
        self.assertEqual(source(item), (item["url"].split("#")[0], item["name"]))

    def test_calendar_boundaries(self):
        for day in ("0001-01-01", "9999-12-31"):
            with self.subTest(day=day):
                item, = template_items(PATTERN, day, day)
                self.assertEqual(source(item)[1], day + ".zip")

    def test_reject_incomplete_date_in_request_even_with_dated_filename(self):
        for suffix in ("{time}", "{YYYY}/{MM}", "{YYYY}/{mm}/{DD}", "?day={DD}", "#{date}", "%7Bdate%7D"):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                validate_template("https://example.test/data/" + suffix, filename="{date}.txt")

    def test_reject_unknown_or_unbalanced_markers_in_either_field(self):
        for marker in ("{year}", "{Date}", "{ss:02}", "{date.__class__}", "{}", "{", "}", "{{date}}", "{date"):
            with self.subTest(url=marker), self.assertRaises(ValueError):
                validate_template(PATTERN + "?x=" + marker)
            with self.subTest(name=marker), self.assertRaises(ValueError):
                validate_template(PATTERN, filename="file" + marker)

    def test_reject_invalid_addresses_without_exposing_credentials_or_query(self):
        for host in (
            "ftp://example.test", "file://server", "//example.test", "https://", "https://[::1",
            "https://user:secret@example.test", "https://@example.test", "http://example.test:0",
            "https://example.test:65536", "http://example.test:abc", "https://{YYYY}.example.test",
            "https://example.test:{HH}", "https://bad host", "https://example.test\\path",
        ):
            with self.subTest(host=host), self.assertRaises(ValueError) as error:
                validate_template(host + "/{date}?key=secret")
            self.assertNotIn("secret", str(error.exception))

    def test_reject_invalid_windows_names_after_expansion(self):
        for filename in (
            "../{date}.tmp", r"folder\{DD}.dat", "NUL.txt", "LPT1.zip", "{date}.", "a" * 246 + "{date}", None,
        ):
            with self.subTest(filename=filename), self.assertRaises(ValueError):
                validate_template(PATTERN, filename=filename)
        with self.assertRaises(ValueError):
            validate_template("https://example.test/{date}/%2e%2e%5cevil")

    def test_reject_invalid_periods_and_times(self):
        for start, end in (
            ("2024-01-02", "2024-01-01"), ("2023-02-29", "2023-03-01"), ("2024-01-01", "2024-04-31"),
            ("20240101", "2024-01-02"), ("2024-01-01", ""), (None, "2024-01-01"),
        ):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                template_items(PATTERN, start, end)
        for value in ("24:00:00", "12:60:00", "12:34:60", "12:34:56+01:00", "123456", "12:34", None):
            with self.subTest(file_time=value), self.assertRaises(ValueError):
                validate_template(PATTERN, value)
