import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

import main


class CliTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.downloads = self.home / "Downloads"
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.transfer = self.enterContext(patch.object(main, "transfer"))
        self.stdout = self.enterContext(redirect_stdout(StringIO()))
        self.stderr = self.enterContext(redirect_stderr(StringIO()))

    async def test_defaults_keep_signed_query_and_decode_filename(self):
        url = "https://example.test/a%20b.zip?signature=secret%2Fvalue"
        self.assertEqual(await main.main([url + "#part"]), 0)
        self.transfer.assert_awaited_once_with(url, self.downloads / "a b.zip", 0, main.print_progress)
        self.assertNotIn("secret", self.stdout.getvalue())

    async def test_multiple_urls_with_options_skip_duplicates(self):
        first, second = "https://example.test/a.zip", "https://example.test/b.zip"
        args = [first, "--output", str(self.home), first + "#copy", second, "--streams", "4"]
        self.assertEqual(await main.main(args), 0)
        self.assertEqual(self.transfer.await_args_list, [
            call(first, self.home / "a.zip", 4, main.print_progress),
            call(second, self.home / "b.zip", 4, main.print_progress),
        ])

    async def test_single_url_with_custom_filename_avoids_existing_file(self):
        url = "https://example.test/download"
        (self.home / "архив.zip").touch()
        self.assertEqual(await main.main([url, "-o", str(self.home), "--filename", "архив.zip"]), 0)
        self.transfer.assert_awaited_once_with(url, self.home / "архив (1).zip", 0, main.print_progress)

    async def test_template_includes_leap_day_and_last_day(self):
        args = [
            "--template", "https://example.test/{date}/{time}.zip",
            "--start", "2024-02-28", "--end", "2024-03-01", "--time", "04:05:06",
            "--filename", "{YYYY}{MM}{DD}-{HH}{mm}{ss}.zip",
        ]
        self.assertEqual(await main.main(args), 0)
        self.assertEqual(self.transfer.await_args_list, [
            call(f"https://example.test/{day}/04-05-06.zip",
                 self.downloads / f"{day.replace('-', '')}-040506.zip", 0, main.print_progress)
            for day in ("2024-02-28", "2024-02-29", "2024-03-01")
        ])

    async def test_template_defaults_and_distinct_names_for_query_dates(self):
        args = ["--template", "https://example.test/data.zip?d={date}&t={time}",
                "--start", "2024-03-01", "--end", "2024-03-02"]
        self.assertEqual(await main.main(args), 0)
        self.assertEqual(self.transfer.await_args_list, [
            call("https://example.test/data.zip?d=2024-03-01&t=00-00-00",
                 self.downloads / "data.zip", 0, main.print_progress),
            call("https://example.test/data.zip?d=2024-03-02&t=00-00-00",
                 self.downloads / "data (1).zip", 0, main.print_progress),
        ])

    async def test_invalid_args_rejected_before_first_download(self):
        url = "https://example.test/file.zip"
        template = ["--template", "https://example.test/{date}.zip"]
        dates = ["--start", "2024-03-01", "--end", "2024-03-02"]
        for args in (
            [], [url, "--streams", "-1"], [url, "--streams", str(main.MAX_STREAMS_HARD + 1)],
            [url, "--output", str(self.home / "NUL")], [url, "--filename", "../file"],
            [url, "https://example.test/%2E%2E%2Ffile"], [url, "file:///local"],
            [url, "https://example.test/b", "--filename", "b"], [url, *dates],
            template, [url, *template, *dates], [*template, *dates, "--time", "25:00:00"],
            [*template, *dates, "--filename", "..\\{date}.zip"],
        ):
            with self.subTest(args=args):
                with self.assertRaises(SystemExit) as error:
                    await main.main(args)
                self.assertEqual(error.exception.code, 2)
        self.transfer.assert_not_awaited()

    async def test_failure_does_not_skip_next_url_or_log_secret(self):
        url = "https://example.test/a?token=secret"
        self.transfer.side_effect = [RuntimeError(url), None]
        self.assertEqual(await main.main([url, "https://example.test/b"]), 1)
        self.assertEqual(self.transfer.await_count, 2)
        self.assertIn("1 из 2", self.stderr.getvalue())
        self.assertNotIn("secret", self.stderr.getvalue() + self.stdout.getvalue())
