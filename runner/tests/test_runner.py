"""Run from runner/: python -m unittest discover -s tests -t ."""

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from apscheduler.triggers.cron import CronTrigger

from runner import chat, config, engine, service, store
from runner.jobs import JOBS, TIME_ZONE, Job

MONTHLY = CronTrigger(day=1, hour=2, timezone=TIME_ZONE)


def make(function, **extra):
    options = {"trigger": MONTHLY, "timeout": 20} | extra
    return Job(name=function, entry=f"tests.fake_jobs:{function}", **options)


def wait_for(condition, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.05)
    return False


class RunnerTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name) / "data"
        self.settings = Path(folder.name) / "settings"
        self.data.mkdir()
        self.settings.mkdir()
        self.sent = []
        for patch in (
            mock.patch.dict(
                os.environ,
                RUNNER_DATA_DIR=str(self.data),
                RUNNER_SETTINGS_DIR=str(self.settings),
            ),
            mock.patch.object(engine, "RETRY_DELAY", 0),
            mock.patch.object(
                chat, "send", side_effect=lambda _, text: self.sent.append(text) or True
            ),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def write_settings(self, text):
        (self.settings / ".env").write_text(text, encoding="utf-8")

    def run_job(self, job, stop=None):
        store.init([job.name])
        return engine.run_job(job, stop)

    def statuses(self):
        return [row["status"] for row in reversed(store.recent_runs())]

    def test_preview_is_the_default(self):
        self.assertEqual(self.run_job(make("ok")), "success")
        row = store.recent_runs()[0]
        self.assertEqual(row["mode"], "preview")
        self.assertIn("preview=True", row["detail"])

    def test_live_only_when_named(self):
        self.write_settings("RUNNER_LIVE_JOBS=other, ok\n")
        self.run_job(make("ok"))
        self.assertIn("preview=False", store.recent_runs()[0]["detail"])

    def test_job_receives_only_declared_settings(self):
        self.write_settings("WANTED=a$b${c}\nOTHER=hidden\n")
        self.run_job(make("ok", needs=("WANTED",)))
        detail = store.recent_runs()[0]["detail"]
        self.assertIn('{"WANTED": "a$b${c}"}', detail)
        self.assertNotIn("WANTED", os.environ)

    def test_missing_setting_fails_by_name(self):
        self.assertEqual(self.run_job(make("ok", needs=("WANTED",))), "failed")
        self.assertIn("missing settings: WANTED", self.sent[0])

    def test_one_retry_then_success(self):
        self.assertEqual(self.run_job(make("fail_once")), "success")
        self.assertEqual(self.statuses(), ["failed", "success"])
        self.assertEqual(self.sent, [])

    def test_one_message_per_failure_streak(self):
        job = make("fail")
        self.run_job(job)
        self.run_job(job)
        self.assertEqual(self.statuses(), ["failed"] * 4)
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("secret-in-output", self.sent[0])

        good = Job("fail", "tests.fake_jobs:ok", MONTHLY, 20)
        self.run_job(good)
        self.run_job(job)
        self.assertEqual(len(self.sent), 2)

    def test_unsent_failure_message_is_tried_again(self):
        job = make("fail")
        with mock.patch.object(chat, "send", return_value=False):
            self.run_job(job)
        self.run_job(job)
        self.assertEqual(len(self.sent), 1)

    def test_summary_is_announced_when_asked(self):
        self.run_job(make("ok", announce=True))
        self.assertIn("ok [preview] finished", self.sent[0])

    def test_time_limit(self):
        self.assertEqual(self.run_job(make("slow", timeout=1)), "failed")
        self.assertIn("timed out after 1 seconds", self.sent[0])

    def test_never_two_copies(self):
        job, stop = make("slow"), threading.Event()
        first = threading.Thread(target=self.run_job, args=(job, stop))
        first.start()
        try:
            self.assertTrue(wait_for((self.data / "jobs/slow/started").exists))
            self.assertEqual(self.run_job(job), "busy")
        finally:
            stop.set()
            first.join()
        self.assertEqual(self.statuses(), ["interrupted", "busy"])
        self.assertEqual(self.sent, [])

    @unittest.skipIf(os.name == "nt", "process groups are POSIX only")
    def test_time_limit_stops_what_the_job_started(self):
        self.run_job(make("leaves_process", timeout=3))
        pid = int((self.data / "jobs/leaves_process/pid").read_text())

        def gone():
            try:
                return Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z"
            except FileNotFoundError:
                return True

        self.assertTrue(wait_for(gone))

    def test_overdue(self):
        job = make("ok")

        def at(*parts):
            return datetime(*parts, tzinfo=timezone.utc)

        # Due 2027-02-01 02:00 New York, which is 07:00 UTC.
        ran_on_time = at(2027, 1, 1, 7, 0, 0)
        self.assertFalse(service.is_overdue(job, ran_on_time, at(2027, 2, 1, 6, 59)))
        self.assertTrue(service.is_overdue(job, ran_on_time, at(2027, 2, 1, 7, 1)))

    def test_restart_catches_up_only_a_missed_run(self):
        missed, current = make("ok"), make("slow")
        store.init(["ok", "slow"])
        with store._db() as con:
            con.execute(
                "UPDATE job_state SET last_success_at = ? WHERE job = 'ok'",
                (store._text(store.now() - timedelta(days=40)),),
            )
        scheduler = service.build_scheduler([missed, current], threading.Event())
        scheduler.start()
        try:
            self.assertTrue(wait_for(lambda: self.statuses() == ["success"]))
            self.assertTrue(wait_for(service.healthy))
            # The normal schedule continues after the catch-up.
            self.assertGreater(scheduler.get_job("ok").next_run_time, store.now())
        finally:
            scheduler.shutdown()
        self.assertFalse(service.is_overdue(missed, store.baseline("ok"), store.now()))

    def test_abandoned_runs_are_closed(self):
        store.init(["ok"])
        store.start_run("ok", 1, "preview")
        self.assertEqual(store.close_abandoned_runs(), 1)
        self.assertEqual(self.statuses(), ["interrupted"])

    def test_old_runs_and_logs_are_pruned(self):
        self.run_job(make("ok"))
        log = self.data / "logs/1.log"
        self.assertTrue(log.exists())
        with store._db() as con:
            con.execute("UPDATE runs SET started_at = '2020-01-01'")
        self.run_job(make("ok"))
        self.assertFalse(log.exists())
        self.assertEqual(len(store.recent_runs()), 1)

    def test_health_without_or_with_old_heartbeat(self):
        self.assertFalse(service.healthy())
        (self.data / "heartbeat").write_text("1000")
        self.assertFalse(service.healthy())

    def test_job_list(self):
        self.assertEqual(len({job.name for job in JOBS}), len(JOBS))
        for job in JOBS:
            self.assertEqual(self.run_job(job), "success")

    @unittest.skipIf(os.name == "nt", "SIGTERM is POSIX only")
    def test_service_stops_cleanly(self):
        process = subprocess.Popen([sys.executable, "-m", "runner", "serve"])
        self.assertTrue(wait_for(service.healthy))
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(15), 0)


class ChatTest(unittest.TestCase):
    def test_refuses_other_hosts_and_missing_url(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            self.assertFalse(chat.send({}, "x"))
            self.assertFalse(chat.send({config.CHAT_WEBHOOK: "https://example.com/x"}, "x"))
            urlopen.assert_not_called()

    def test_error_does_not_log_the_url(self):
        settings = {config.CHAT_WEBHOOK: "https://chat.googleapis.com/v1/x?key=SECRET"}
        with mock.patch("urllib.request.urlopen", side_effect=OSError("SECRET")):
            with self.assertLogs(chat.log, "ERROR") as logs:
                self.assertFalse(chat.send(settings, "x"))
        self.assertNotIn("SECRET", "".join(logs.output))


if __name__ == "__main__":
    unittest.main()
