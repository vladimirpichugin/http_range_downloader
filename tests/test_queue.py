import asyncio
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from download_queue import DownloadQueue


FIRST = {"url": "https://example.test/a.zip"}
SECOND = {"url": "https://example.test/b.zip"}


class DownloadQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = root / "Загрузки"
        self.path = root / "state" / "downloads.db"
        self.queue = DownloadQueue(self.path)
        self.starts = []
        self.gate = asyncio.Event()

        async def transfer(url, output, streams, report, state):
            self.starts.append(output)
            report(dict(phase="download", total=2, downloaded=1, speed=12, parts=[{"size": 2}]))
            await self.gate.wait()
            with output.open("xb") as file:
                file.write(b"ok")
            report(dict(total=2, downloaded=2))

        self.enterContext(patch("download_queue.main.transfer", transfer, create=True))
        await self.queue.start()
        self.addAsyncCleanup(self.queue.close)

    async def add(self, *items, when=None):
        return await self.queue.add(list(items), str(self.directory), 0, when)

    async def wait_for(self, *statuses):
        async with asyncio.timeout(3):
            while True:
                jobs = await self.queue.snapshot()
                if [j["status"] for j in jobs] == list(statuses):
                    return jobs
                await asyncio.sleep(0.01)

    async def test_series_with_dates_in_query_skips_names_on_disk(self):
        self.directory.mkdir()
        (self.directory / "data (2).csv").write_bytes(b"existing")
        items = [{"url": f"https://example.test/data.csv?day={day}"} for day in range(50)]
        await self.add(*items, when=time.time() + 3600)
        names = [job["name"] for job in await self.queue.snapshot()]
        expected = ["data.csv", "data (1).csv"] + [f"data ({n}).csv" for n in range(3, 51)]
        self.assertEqual(names, expected)

    async def test_ui_gets_progress_without_resending_history_or_signed_links(self):
        original = "https://example.test/a.zip?key=private%2Fvalue#section"
        await self.add({"url": original})
        await self.wait_for("running")
        initial = await self.queue.updates(None)
        self.assertEqual(initial["jobs"][0]["host"], "example.test")
        self.assertNotIn("private", str(initial))
        self.assertNotIn("section", str(initial))
        self.assertEqual(await self.queue.job_url(1), original)
        with self.assertRaises(ValueError):
            await self.add({"url": original.split("#")[0]})
        update = await self.queue.updates(initial["revision"])
        self.assertNotIn("jobs", update)
        self.assertEqual(update["progress"]["speed"], 12)
        self.gate.set()
        await self.wait_for("completed")
        done = await self.queue.updates(initial["revision"])
        self.assertEqual(done["jobs"][0]["status"], "completed")
        self.assertIsNone((await self.queue.updates(done["revision"]))["progress"])
        await self.queue.action(1, "retry")
        await self.wait_for("completed", "completed")
        await self.queue.action(1, "remove")
        self.assertEqual(await self.queue.job_url(2), original)
        with self.assertRaisesRegex(ValueError, "не найдена"):
            await self.queue.job_url(1)

    async def test_speed_excludes_probe_benchmark_and_queue_time(self):
        async def transfer(url, output, streams, report, state):
            report(dict(phase="probe", downloaded=0))
            clock.return_value = 10
            report(dict(phase="benchmark", downloaded=0))
            clock.return_value = 100
            report(dict(phase="download", downloaded=0))
            clock.return_value = 102
            report(dict(phase="download", downloaded=10, speed=5))
            clock.return_value = 104
            report(dict(phase="download", downloaded=100, speed=45))

        with patch("download_queue.monotonic", return_value=0) as clock, patch("download_queue.main.transfer", transfer):
            await self.add(FIRST)
            job, = await self.wait_for("completed")
        self.assertEqual(job["average_speed"], 25)
        self.assertFalse(job["speed_estimated"])
        await self.queue.close()
        await self.queue.start()
        self.assertEqual((await self.queue.updates(None))["jobs"][0]["average_speed"], 25)

    async def test_legacy_speed_is_estimated_only_with_valid_timestamps(self):
        await self.queue.close()
        db = sqlite3.connect(self.path)
        try:
            with db:
                db.execute("ALTER TABLE jobs DROP COLUMN timed_bytes")
                db.execute("ALTER TABLE jobs DROP COLUMN active_seconds")
                db.execute("ALTER TABLE jobs DROP COLUMN original_url")
                db.executemany(
                    """INSERT INTO jobs (url, status, downloaded, started_at, finished_at)
                       VALUES ('https://example.test/legacy', 'completed', 1024, ?, ?)""",
                    [(10, 14), (10, 10), (10, 9), (None, 11), (10, None)],
                )
        finally:
            db.close()
        await self.queue.start()
        legacy, *unknown = (await self.queue.updates(None))["jobs"]
        self.assertEqual(legacy["average_speed"], 256)
        self.assertTrue(legacy["speed_estimated"])
        self.assertEqual(await self.queue.job_url(1), "https://example.test/legacy")
        for job in unknown:
            self.assertIsNone(job["average_speed"])
            self.assertFalse(job["speed_estimated"])

    async def test_pause_skips_waiting_and_running_jobs(self):
        third = {"url": "https://example.test/third.bin"}
        await self.add(FIRST, SECOND, third)
        first, second, _ = await self.wait_for("running", "queued", "queued")
        await self.queue.action(second["id"], "pause")
        await self.queue.action(first["id"], "pause")
        await self.wait_for("paused", "paused", "running")
        self.assertEqual([p.name for p in self.starts], ["a.zip", "third.bin"])
        await self.queue.action(second["id"], "resume")
        await self.wait_for("paused", "queued", "running")
        self.gate.set()
        await self.wait_for("paused", "completed", "completed")
        self.assertEqual(self.starts[-1].name, "b.zip")

    async def test_old_queue_upgrades_without_losing_history_or_schedule(self):
        self.gate.set()
        await self.add(FIRST)
        await self.wait_for("completed")
        await self.add(SECOND, when=time.time() + 3600)
        previous = await self.wait_for("completed", "scheduled")
        await self.queue.close()
        db = sqlite3.connect(self.path)
        try:
            db.execute("ALTER TABLE jobs DROP COLUMN checkpoint")
        finally:
            db.close()
        await self.queue.start()
        self.assertEqual(await self.queue.snapshot(), previous)

    async def test_cancel_retry_remove_and_persist(self):
        await self.add(FIRST, SECOND)
        first, _ = await self.wait_for("running", "queued")
        self.assertEqual(self.starts, [self.directory / "a.zip"])
        self.assertEqual(first["speed"], 12)
        self.assertEqual(first["parts"], [{"size": 2}])
        await self.queue.action(first["id"], "cancel")
        await self.wait_for("cancelled", "running")
        await self.queue.action(first["id"], "retry")
        self.gate.set()
        _, second, retry = await self.wait_for("cancelled", "completed", "completed")
        self.assertEqual(self.starts, [self.directory / f"{letter}.zip" for letter in "aba"])
        self.assertEqual(retry["downloaded"], 2)
        self.assertEqual(retry["speed"], 0)
        await self.queue.action(second["id"], "remove")
        self.assertEqual((self.directory / "b.zip").read_bytes(), b"ok")
        await self.queue.close()
        await self.queue.start()
        _, restored = await self.wait_for("cancelled", "completed")
        self.assertEqual(restored, retry)

    async def test_schedule_actions_and_deadline(self):
        await self.add(FIRST, SECOND, {"url": "https://example.test/c"}, when=time.time() + 3600)
        one, two, three = await self.wait_for("scheduled", "scheduled", "scheduled")
        await self.queue.action(one["id"], "cancel")
        await self.queue.action(three["id"], "start")
        await self.wait_for("cancelled", "scheduled", "running")
        self.assertEqual(self.starts, [self.directory / "c"])
        await self.queue.action(two["id"], "reschedule", time.time() + 0.1)
        self.gate.set()
        _, finished, _ = await self.wait_for("cancelled", "completed", "completed")
        self.assertGreaterEqual(finished["started_at"], finished["scheduled_at"])
        self.assertEqual(self.starts[-1], self.directory / "b.zip")

    async def test_cancel_scheduled_only_affects_future_jobs(self):
        self.gate.set()
        await self.add(FIRST)
        await self.wait_for("completed")
        self.gate.clear()
        await self.add(SECOND, {"url": "https://example.test/queued"}, {"url": "https://example.test/paused"})
        *_, waiting = await self.wait_for("completed", "running", "queued", "queued")
        await self.queue.action(waiting["id"], "pause")
        await self.add({"url": "https://example.test/today"}, when=time.time() + 3600)
        await self.add({"url": "https://example.test/tomorrow"}, when=time.time() + 86400)
        before = await self.wait_for("completed", "running", "queued", "paused", "scheduled", "scheduled")

        self.assertEqual(await self.queue.cancel_scheduled(), 2)
        after = await self.wait_for("completed", "running", "queued", "paused", "cancelled", "cancelled")
        self.assertEqual(after[:4], before[:4])
        for original, job in zip(before[4:], after[4:]):
            self.assertEqual(job["id"], original["id"])
            self.assertGreaterEqual(job["finished_at"], original["created_at"])
            self.assertLess(job["finished_at"], original["scheduled_at"])
        self.assertEqual(await self.queue.cancel_scheduled(), 0)
        self.assertEqual(await self.queue.snapshot(), after)

    async def test_cancel_scheduled_preserves_history_and_allows_rescheduling_after_restart(self):
        when = time.time() + 3600
        await self.add(FIRST, SECOND, when=when)
        self.assertEqual(await self.queue.cancel_scheduled(), 2)
        history = await self.wait_for("cancelled", "cancelled")
        await self.queue.close()
        await self.queue.start()
        self.assertEqual(await self.queue.snapshot(), history)
        self.assertEqual(await self.add(FIRST, when=when), 1)
        await self.wait_for("cancelled", "cancelled", "scheduled")
        self.assertFalse(self.starts)

    async def test_interrupted_and_overdue_jobs_restart(self):
        await self.add(FIRST)
        await self.wait_for("running")
        await self.add(SECOND, when=time.time() + 3600)
        await self.queue.close()
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT status FROM jobs WHERE id=1").fetchone()[0], "queued")
            # Simulate a process crash and missed deadline.
            db.execute("UPDATE jobs SET status='running' WHERE id=1")
            db.execute("UPDATE jobs SET scheduled_at=? WHERE id=2", (time.time() - 3,))
        db.close()
        self.gate.set()
        await self.queue.start()
        await self.wait_for("completed", "completed")
        self.assertCountEqual([path.name for path in self.starts], ["a.zip", "a.zip", "b.zip"])

    async def test_distinct_names_for_existing_and_pending_files(self):
        self.directory.mkdir()
        original = self.directory / "a.zip"
        original.write_bytes(b"existing")
        await self.add(FIRST, dict(SECOND, name="a.zip"), when=time.time() + 3600)
        first, second = await self.queue.snapshot()
        self.assertEqual([first["name"], second["name"]], ["a (1).zip", "a (2).zip"])
        with self.assertRaises(ValueError):
            await self.add(FIRST)
        self.gate.set()
        await self.queue.action(first["id"], "start")
        first, _ = await self.wait_for("completed", "scheduled")
        self.assertEqual(original.read_bytes(), b"existing")
        self.assertEqual((self.directory / first["name"]).read_bytes(), b"ok")

    async def test_unfinished_urls_are_unique_across_folders_names_and_schedules(self):
        third = {"url": "https://example.test/third.bin"}
        fourth = {"url": "http://example.test/fourth.bin"}
        await self.add(FIRST, SECOND, third)
        _, _, waiting = await self.wait_for("running", "queued", "queued")
        await self.queue.action(waiting["id"], "pause")
        await self.add(fourth, when=time.time() + 3600)
        before = await self.wait_for("running", "queued", "paused", "scheduled")
        other = str(self.directory / "another")
        duplicates = [
            {"url": "https://EXAMPLE.test:443/a.zip#fragment", "name": "renamed.zip"},
            SECOND, third, {"url": "http://Example.test:80/fourth.bin"},
        ]
        with self.assertRaises(ValueError):
            await self.queue.add(duplicates, other, 1, time.time() + 7200)
        with self.assertRaises(ValueError):
            await self.queue.add([duplicates[-1]], other, 1)
        self.assertEqual(await self.queue.snapshot(), before)

    async def test_mixed_batch_skips_duplicates_but_preserves_distinct_queries(self):
        when = time.time() + 3600
        await self.add(SECOND, when=when)
        variant = {"url": "https://EXAMPLE.test:443/a.zip#fragment", "name": "other.zip"}
        one = {"url": FIRST["url"] + "?version=1"}
        two = {"url": FIRST["url"] + "?version=2"}
        added = await self.add(FIRST, SECOND, variant, one, one, two, when=when)
        self.assertEqual(added, 3)
        rows = await self.queue.snapshot()
        self.assertEqual([row["url"] for row in rows], [item["url"] for item in (SECOND, FIRST, one, two)])
        self.assertEqual(rows[1]["name"], "a.zip")

    async def test_daily_schedule_keeps_original_day_when_middle_url_already_exists(self):
        start = (datetime.now() + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        old_time = (start + timedelta(days=7)).timestamp()
        await self.add(SECOND, when=old_time)
        third = {"url": "https://example.test/c.zip"}
        added = await self.queue.add([FIRST, SECOND, third], str(self.directory), 0, start.timestamp(), daily=True)
        self.assertEqual(added, 2)
        scheduled = {row["url"]: row["scheduled_at"] for row in await self.queue.snapshot()}
        self.assertEqual(scheduled, {
            FIRST["url"]: start.timestamp(),
            SECOND["url"]: old_time,
            third["url"]: (start + timedelta(days=2)).timestamp(),
        })

    async def test_completed_and_cancelled_urls_can_be_added_again(self):
        self.gate.set()
        await self.add(FIRST)
        await self.wait_for("completed")
        when = time.time() + 3600
        await self.add(SECOND, when=when)
        _, second = await self.queue.snapshot()
        await self.queue.action(second["id"], "cancel")
        self.assertEqual(await self.add(FIRST, SECOND, when=when), 2)
        await self.wait_for("completed", "cancelled", "scheduled", "scheduled")

    async def test_reject_unsafe_names_and_urls_atomically(self):
        for name in ("..", "../evil", "folder\\file", "file:stream", "NUL.txt", "a.", "com1", "x?"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                await self.add(FIRST, dict(SECOND, name=name))
        for url in (
            "file:///x", "https://", "https://user:pw@example.test", "https://example.test:99999",
            "https://example.test/%2e%2e%5cevil",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                await self.add(FIRST, {"url": url})
        with self.assertRaises(ValueError):
            await self.add(FIRST, when=time.time() - 1)
        with self.assertRaises(ValueError):
            await self.queue.add([FIRST], str(self.directory / ".." / "elsewhere"), 4)
        with self.assertRaises(ValueError):
            await self.queue.add([FIRST], str(self.directory), 65)
        self.assertEqual(await self.queue.snapshot(), [])

    async def test_failure_does_not_expose_signed_url_or_stop_next_job(self):
        async def fail(url, *_):
            raise RuntimeError(f"server failed for {url}")

        with patch("download_queue.main.transfer", fail):
            await self.add({"url": "https://example.test/bad.zip?key=private"})
            failed, = await self.wait_for("failed")
            self.assertTrue(failed["error"])
            self.assertNotIn("private", failed["error"])
        self.gate.set()
        await self.add(SECOND)
        await self.wait_for("failed", "completed")

    async def test_second_instance_cannot_take_over_live_jobs(self):
        second = DownloadQueue(self.path)
        self.addAsyncCleanup(second.close)
        with self.assertRaisesRegex(RuntimeError, "другом окне"):
            await second.start()
