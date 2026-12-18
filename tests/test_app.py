import asyncio
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import app


REPORT_PATTERN = "https://example.test/exports/report-{date}_{time}.zip"


class DefaultOptionsTests(unittest.TestCase):
    def test_default_destination_and_streams(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(Path, "home", return_value=home):
            self.assertEqual(app.defaults(), {"directory": str(home / "Downloads"), "streams": 0})


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.home / "Папка"
        self.enterContext(patch.object(app, "defaults", return_value={"directory": str(self.folder), "streams": 0}))
        self.folder.mkdir()

        async def hold_transfer(*args, **kwargs):
            await asyncio.Event().wait()

        self.enterContext(patch.object(app.main, "transfer", hold_transfer))

    def tearDown(self):
        if hasattr(self, "desktop"):
            self.desktop.close()

    def start(self):
        desktop = app.Desktop(self.home)
        desktop.start()
        self.desktop = desktop
        return app.Api(desktop)

    def test_scheduled_reports_and_options_survive_restart(self):
        api = self.start()
        self.assertEqual(api.options()["directory"], str(self.folder))
        destination = str(self.folder / "2024")
        api.save(destination, 4)
        first = datetime(datetime.now().year + 1, 12, 31, 6, 51)
        later = first.timestamp()
        count = api.add({
            "template": True, "pattern": REPORT_PATTERN, "start": "2024-02-28", "end": "2024-03-01",
            "file_time": "04:10:55", "scheduled_at": later, "daily": True,
            "directory": destination, "streams": 4,
        })
        self.assertEqual(count, 3)
        self.assertEqual([datetime.fromtimestamp(job["scheduled_at"]) for job in api.jobs()["jobs"]],
                         [first + timedelta(days=i) for i in range(3)])
        api.action(1, "cancel")
        api.action(2, "reschedule", later + 600)
        self.desktop.close()
        api = self.start()
        self.assertEqual(api.options()["streams"], 4)
        self.assertEqual(api.options()["directory"], destination)
        cancelled, leap, last = api.jobs()["jobs"]
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(leap["host"], "example.test")
        self.assertEqual(leap["name"], "report-2024-02-29_04-10-55.zip")
        self.assertEqual(leap["scheduled_at"], later + 600)
        self.assertEqual(datetime.fromtimestamp(last["scheduled_at"]), datetime(first.year + 1, 1, 2, 6, 51))
        self.assertEqual(last["status"], "scheduled")
        self.assertFalse(Path(destination).exists())

    def test_reject_invalid_settings_and_template_period(self):
        api = self.start()
        for directory, streams in [("relative", 0), (str(self.folder), -1), (str(self.folder), 65)]:
            with self.assertRaises(ValueError):
                api.save(directory, streams)
        with self.assertRaises(ValueError):
            app.template_items(REPORT_PATTERN, "2024-07-12", "2024-07-11")
        with self.assertRaises(ValueError):
            app.template_items(REPORT_PATTERN, "invalid", "2024-07-11")
        for invalid in ("24:00:00", "12:60:00", "12:05:60", "12:05:00+03:00", "120500", None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                app.template_items(REPORT_PATTERN, "2024-05-01", "2024-05-02", invalid)
        self.assertFalse((self.home / "settings.json").exists())
        self.assertEqual(api.jobs()["jobs"], [])

    def test_template_range_without_lazy_strptime_import(self):
        api = self.start()
        first = datetime(datetime.now().year + 1, 5, 1, 9, 30)
        # A first use of datetime.strptime in an older running EXE could
        # try to load _strptime from the replacement EXE on disk.
        with patch.dict(sys.modules, {"_strptime": None}):
            count = api.add({
                "template": True, "pattern": REPORT_PATTERN, "start": "2024-05-01", "end": "2024-07-11",
                "file_time": "09:00:00", "scheduled_at": first.timestamp(), "daily": True,
                "directory": str(self.folder), "streams": 0,
            })
        self.assertEqual(count, 72)
        self.desktop.close()
        jobs = self.start().jobs()["jobs"]
        self.assertEqual(len(jobs), 72)
        self.assertEqual(jobs[0]["name"], "report-2024-05-01_09-00-00.zip")
        self.assertEqual(jobs[-1]["name"], "report-2024-07-11_09-00-00.zip")
        for day, job in enumerate(jobs):
            self.assertEqual(job["status"], "scheduled", job["name"])
            self.assertEqual(datetime.fromtimestamp(job["scheduled_at"]), first + timedelta(days=day), job["name"])
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_schedule_all_reports_at_one_time(self):
        api = self.start()
        later = datetime(datetime.now().year + 1, 12, 31, 6, 51).timestamp()
        count = api.add({
            "template": True, "pattern": REPORT_PATTERN, "start": "2024-12-30", "end": "2025-01-01",
            "file_time": "09:00:00", "scheduled_at": later, "daily": False,
            "directory": str(self.folder), "streams": 0,
        })
        self.assertEqual(count, 3)
        self.assertEqual([(job["status"], job["scheduled_at"]) for job in api.jobs()["jobs"]],
                         [("scheduled", later)] * 3)

    def test_adding_templates_table_preserves_existing_jobs_and_times(self):
        later = time.time() + 86400
        api = self.start()
        for index in range(4):
            api.add(dict(url=f"https://example.test/report-{index}.csv", streams=2,
                         directory=str(self.folder), scheduled_at=later))
        api.action(3, "reschedule", later + 600)
        api.action(4, "cancel")
        before = api.jobs()["jobs"]
        self.desktop.close()
        # Reproduce an existing installation without a templates table.
        with closing(sqlite3.connect(self.home / "downloads.sqlite3")) as db:
            db.execute("DROP TABLE templates")
        api = self.start()
        self.assertEqual(api.templates(), [])
        self.assertEqual(api.jobs()["jobs"], before)

    def test_template_edits_and_deletion_leave_scheduled_jobs_unchanged(self):
        api = self.start()
        record = dict(title="Отчёты", pattern=REPORT_PATTERN, filename="export-{date}.zip",
                      file_time="11:15:00", directory=str(self.folder), streams=3)
        template_id = api.save_template(record)
        self.assertIsInstance(template_id, int)
        self.desktop.close()
        api = self.start()
        saved, = api.templates()
        self.assertEqual(saved["id"], template_id)
        for key, value in record.items():
            self.assertEqual(saved[key], value, key)
        api.add(dict(saved, template=True, start="2024-04-01", end="2024-04-02",
                     scheduled_at=time.time() + 86400, daily=True))
        jobs = api.jobs()["jobs"]
        self.assertEqual([job["name"] for job in jobs], ["export-2024-04-01.zip", "export-2024-04-02.zip"])
        updated = dict(saved, title="Таблицы", pattern="https://example.test/data/{date}.csv",
                       filename="", file_time="09:30:00", directory=str(self.folder / "data"), streams=1)
        self.assertEqual(api.save_template(updated), template_id)
        edited, = api.templates()
        for key in ("id", *record):
            self.assertEqual(edited[key], updated[key], key)
        self.assertEqual(api.jobs()["jobs"], jobs)
        api.delete_template(template_id)
        self.desktop.close()
        api = self.start()
        self.assertEqual(api.templates(), [])
        self.assertEqual(api.jobs()["jobs"], jobs)

    def test_duplicate_titles_do_not_overwrite_templates(self):
        api = self.start()
        expense = dict(title="Расходы", pattern=REPORT_PATTERN, filename="",
                       file_time="12:30:00", directory=str(self.folder), streams=0)
        api.save_template(expense)
        other_id = api.save_template(dict(expense, title="Доходы", streams=1))
        before = api.templates()
        for title in ("Расходы", "  РАСХОДЫ  "):
            with self.subTest(title=title), self.assertRaises(ValueError):
                api.save_template(dict(expense, title=title, streams=4))
        with self.assertRaises(ValueError):
            api.save_template(dict(expense, id=other_id, streams=2))
        self.assertEqual(api.templates(), before)

    def test_preview_expands_first_day_without_saving_or_queueing(self):
        api = self.start()
        data = dict(pattern=REPORT_PATTERN, start="2024-02-29", file_time="11:15:00")
        self.assertEqual(api.preview_template(data), {
            "url": "https://example.test/exports/report-2024-02-29_11-15-00.zip",
            "name": "report-2024-02-29_11-15-00.zip",
        })
        self.assertTrue(api.preview_template(dict(data, filename="{unknown}.zip"))["error"])
        self.assertEqual(api.templates(), [])
        self.assertEqual(api.jobs()["jobs"], [])

    def test_reports_without_start_time_enter_queue_immediately(self):
        api = self.start()
        api.add({
            "template": True, "pattern": REPORT_PATTERN, "start": "2024-12-30", "end": "2025-01-01",
            "file_time": "09:00:00", "daily": True,
            "directory": str(self.folder), "streams": 0,
        })
        jobs = api.jobs()["jobs"]
        self.assertEqual(len(jobs), 3)
        for job in jobs:
            self.assertIn(job["status"], ("queued", "running"))
            self.assertIsNone(job["scheduled_at"])

    def test_proxy_settings_survive_restart_without_exposing_password(self):
        api = self.start()
        folder = str(self.folder)
        self.assertEqual(api.options()["proxy"]["mode"], "none")
        proxy = dict(mode="custom", scheme="socks5", host="LOCALHOST", port=1080, username="user")
        with patch.object(app.win_native, "protect_password", return_value="encrypted") as protect:
            options = api.save(folder, 3, dict(proxy, password="example-pass"))
            protect.assert_called_once_with("example-pass")
        self.assertNotIn("example-pass", (self.home / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(options["proxy"], dict(proxy, host="localhost", has_password=True))
        api.save(folder, 4, {"mode": "system"})
        self.desktop.close()
        api = self.start()
        self.assertEqual(api.options()["proxy"]["mode"], "system")
        api.save(folder, 4, proxy)
        self.assertEqual(self.desktop.queue.proxy.password_blob, "encrypted")
        self.assertFalse(api.save(folder, 4, dict(proxy, forget_password=True))["proxy"]["has_password"])
        with patch.object(app.win_native, "protect_password", return_value="encrypted"):
            api.save(folder, 4, dict(proxy, password="example-pass"))
        self.assertFalse(api.save(folder, 4, dict(proxy, host="other.test"))["proxy"]["has_password"])

    def test_invalid_proxy_does_not_change_settings(self):
        api = self.start()
        proxy = dict(mode="custom", scheme="http", host="localhost", port=8080, username="")
        for change in (dict(host=""), dict(host="http://localhost"), dict(host="user@host"),
                       dict(port=0), dict(port=65536), dict(mode="other"), dict(scheme="ftp")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                api.save(str(self.folder), 2, dict(proxy, **change))
        self.assertFalse((self.home / "settings.json").exists())
        self.assertEqual(api.options()["proxy"]["mode"], "none")

    def test_click_copies_original_url_without_exposing_query_in_list(self):
        api = self.start()
        url = "https://example.test/a%20b.bin?key=private%2Btest#part"
        api.add(dict(url=url, streams=0, directory=str(self.folder), scheduled_at=time.time() + 3600))
        job = api.jobs()["jobs"][0]
        self.assertNotIn("private", str(job))
        with patch.object(app.win_native, "copy_text") as copy:
            api.copy_url(job["id"])
            copy.assert_called_once_with(url)
