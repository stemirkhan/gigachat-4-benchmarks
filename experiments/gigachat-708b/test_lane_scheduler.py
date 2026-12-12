import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import parallel_series as scheduler


GIGA, GO = scheduler.series.MODELS


def condition(model, repeat=1, *, family="ticket_history", agent="pi", case_id=None):
    return dict(model=model, family=family, case_id=case_id or family, agent=agent, reasoning=True, repeat=repeat)


def environments(count):
    return {model: [{"STUDIO_SANDBOX_NETWORK": f"test-{model_index}-{index}"} for index in range(count)]
            for model_index, model in enumerate((GIGA, GO))}


class IndependentLanes(unittest.TestCase):
    def run_scheduler(self, worker, pending, *, count=1, go=None, serial=False, progress=None, later=()):
        progress = {} if progress is None else progress
        ledger = []
        modes = {(model, True): {} for model in (GIGA, GO)}
        with tempfile.TemporaryDirectory() as out, ThreadPoolExecutor(count * 2) as pool:
            with patch.object(scheduler, "worker", worker), patch.object(scheduler.series, "append", side_effect=lambda run, row: ledger.append(row)):
                scheduler.submit_lanes(pool, environments(count), pending, progress, Path(out), modes, False, go,
                                       serial=serial, later_file_tasks=later)
        return ledger

    @staticmethod
    def complete(settings, **fields):
        return Path(f"/tmp/test-{settings['model'].replace('/', '-')}-{settings['family']}-{settings['agent']}-{settings['repeat']}"), dict(
            settings, status="finished", visible_final=True, session_verified=True, agent_started=True, **fields)

    def test_idle_slot_completes_future_file_work_without_switching_the_bi_snapshot(self):
        extra_launched = threading.Event()
        bi_recorded = threading.Event()
        original_record = scheduler.record_job

        def worker(settings, parent, mode, env):
            if settings["family"] == "bi":
                self.assertTrue(extra_launched.wait(2))
            else:
                extra_launched.set()
                self.assertTrue(bi_recorded.wait(2))
            return self.complete(settings)

        def record(job, row, *args):
            result = original_record(job, row, *args)
            if row["family"] == "bi":
                bi_recorded.set()
            return result

        bi = condition(GIGA, 3, family="bi", case_id="case-01")
        upcoming = [condition(GO, rep, family="frontend") for rep in (4, 5)]
        with patch.object(scheduler, "record_job", side_effect=record):
            ledger = self.run_scheduler(worker, [bi], later=upcoming)
        self.assertEqual({scheduler.series.key(r) for r in ledger},
                         {scheduler.series.key(bi), scheduler.series.key(upcoming[0])})

    def test_next_bi_slice_and_duplicate_file_assignments_cannot_be_pulled_forward(self):
        case = condition(GIGA, 3, family="bi", case_id="case-01")
        file_task = condition(GO, 3)
        for later in ([condition(GO, 3, family="bi", case_id="case-02")], [file_task, file_task]):
            with self.assertRaisesRegex(ValueError, "distinct later file-based"):
                self.run_scheduler(None, [case], later=later)

    def test_slow_peer_does_not_hold_free_line(self):
        fast_second = threading.Event()
        started = {GIGA: [], GO: []}

        def worker(settings, parent, mode, env):
            model, repeat = settings["model"], settings["repeat"]
            started[model].append(repeat)
            if model == GO and repeat == 1:
                self.assertTrue(fast_second.wait(3), "faster model was kept waiting at a pair barrier")
            if model == GIGA and repeat == 2:
                fast_second.set()
            return self.complete(settings)

        rows = [condition(model, repeat) for repeat in (1, 2) for model in (GIGA, GO)]
        ledger = self.run_scheduler(worker, rows)
        self.assertEqual(started, {GIGA: [1, 2], GO: [1, 2]})
        self.assertEqual(len(ledger), 4)

    def test_three_slots_per_model_fill_independently(self):
        barrier = threading.Barrier(6, timeout=3)
        networks = set()
        lock = threading.Lock()

        def worker(settings, parent, mode, env):
            self.assertEqual(settings["parallelism"], 6)
            with lock:
                networks.add(env["STUDIO_SANDBOX_NETWORK"])
            barrier.wait()
            return self.complete(settings)

        rows = [condition(model, agent=agent) for model in (GIGA, GO) for agent in ("pi", "dsh", "opencode")]
        ledger = self.run_scheduler(worker, rows, count=3)
        self.assertEqual(len(networks), 6)
        self.assertEqual(len(ledger), 6)

    def test_error_drains_peer_before_leaving_without_launching_more(self):
        peer_started = threading.Event()
        peer_release = threading.Event()
        started = []
        ledger = []
        progress = {}
        modes = {(model, True): {} for model in (GIGA, GO)}

        def worker(settings, parent, mode, env):
            started.append((settings["model"], settings["repeat"]))
            if settings["model"] == GIGA:
                self.assertTrue(peer_started.wait(3))
                raise RuntimeError("test infrastructure failure")
            peer_started.set()
            self.assertTrue(peer_release.wait(3))
            return self.complete(settings)

        rows = [condition(model, repeat) for repeat in (1, 2) for model in (GIGA, GO)]
        real_record_job = scheduler.record_job

        def record_job(*args):
            try:
                return real_record_job(*args)
            finally:
                if args[1]["model"] == GIGA:
                    peer_release.set()

        with tempfile.TemporaryDirectory() as out, ThreadPoolExecutor(2) as pool:
            with patch.object(scheduler, "worker", worker), patch.object(scheduler, "record_job", record_job), patch.object(
                    scheduler.series, "append", side_effect=lambda run, row: ledger.append(row)):
                with self.assertRaisesRegex(RuntimeError, "after all current episodes returned"):
                    scheduler.submit_lanes(pool, environments(1), rows, progress, Path(out), modes, False)
        self.assertEqual(set(started), {(GIGA, 1), (GO, 1)})
        self.assertEqual([row["model"] for row in ledger], [GO])
        self.assertIn(scheduler.series.key(rows[1]), progress)

    def test_waiting_for_go_allowance_does_not_hold_giga(self):
        giga_complete = threading.Event()

        class GoClient:
            def usage(self):
                return {"blocked": not giga_complete.is_set()}

        def worker(settings, parent, mode, env):
            if settings["model"] == GIGA and settings["repeat"] == 2:
                giga_complete.set()
            if settings["model"] == GO:
                self.assertTrue(giga_complete.is_set())
            return self.complete(settings)

        with patch.object(scheduler.series, "quota_blocked", side_effect=lambda meters: meters["blocked"]), patch.object(
                scheduler, "QUOTA_POLL_SECONDS", 0.02):
            ledger = self.run_scheduler(worker, [condition(GIGA), condition(GO), condition(GIGA, 2)], go=GoClient())
        self.assertEqual(len(ledger), 3)

    def test_temporary_go_meter_failure_does_not_abort_gigachat(self):
        giga_complete = threading.Event()

        class GoClient:
            def usage(self):
                if not giga_complete.is_set():
                    raise TimeoutError("temporary quota endpoint outage")
                return {"blocked": False}

        def worker(settings, parent, mode, env):
            if settings["model"] == GIGA and settings["repeat"] == 2:
                giga_complete.set()
            if settings["model"] == GO:
                self.assertTrue(giga_complete.is_set())
            return self.complete(settings)

        with patch.object(scheduler.series, "quota_blocked", side_effect=lambda meters: meters["blocked"]), patch.object(
                scheduler, "QUOTA_POLL_SECONDS", 0.02):
            ledger = self.run_scheduler(worker, [condition(GIGA), condition(GO), condition(GIGA, 2)], go=GoClient())
        self.assertEqual(len(ledger), 3)

    def check_disk_backpressure(self, *, recovers):
        waiting = threading.Event()
        pressure = threading.Event()
        started, ledger = [], []
        progress = {}
        modes = {(model, True): {} for model in (GIGA, GO)}
        rows = [condition(GIGA), condition(GO)]
        reserve = scheduler.ARCHIVE_RESERVE_BYTES
        launch = scheduler.launch
        record_event = scheduler.record_disk_event

        def worker(settings, parent, mode, env):
            started.append(settings["model"])
            if settings["model"] == GIGA:
                self.assertTrue(waiting.wait(3), "disk pressure did not defer the next task")
                if recovers:
                    pressure.clear()
            return self.complete(settings)

        def invoke(*args):
            job = launch(*args)
            if args[2]["model"] == GIGA:
                pressure.set()
            return job

        def disk_usage(path):
            return SimpleNamespace(free=reserve - 1 if pressure.is_set() else reserve + 1)

        def disk_event(*args):
            record_event(*args)
            if args[1] == "waiting_for_active":
                waiting.set()

        with tempfile.TemporaryDirectory() as out, ThreadPoolExecutor(2) as pool:
            run = Path(out)
            with patch.object(scheduler, "worker", worker), patch.object(scheduler, "launch", invoke), patch.object(
                    scheduler.shutil, "disk_usage", disk_usage), patch.object(scheduler, "record_disk_event", disk_event), patch.object(
                    scheduler.series, "append", side_effect=lambda run, row: ledger.append(row)):
                if recovers:
                    scheduler.submit_lanes(pool, environments(1), rows, progress, run, modes, False)
                else:
                    with self.assertRaises(RuntimeError) as raised:
                        scheduler.submit_lanes(pool, environments(1), rows, progress, run, modes, False)
                    self.assertIn("Archive reserve unavailable after all active episodes returned", str(raised.exception.__cause__))
            events = [json.loads(line) for line in (run / "scheduler-events.jsonl").read_text().splitlines()]
        self.assertEqual(events[0]["state"], "waiting_for_active")
        self.assertEqual(events[0]["active_episodes"], 1)
        self.assertEqual(events[0]["queued_conditions"], 1)
        self.assertEqual(started, [GIGA, GO] if recovers else [GIGA])
        self.assertEqual([row["model"] for row in ledger], started)
        self.assertEqual(events[-1]["state"], "recovered" if recovers else "insufficient_after_drain")
        self.assertEqual(events[-1]["active_episodes"], 0)

    def test_disk_pressure_defers_launch_until_active_export_frees_space(self):
        self.check_disk_backpressure(recovers=True)

    def test_disk_pressure_records_diagnosis_after_all_episodes_return(self):
        self.check_disk_backpressure(recovers=False)

    def test_repeated_provider_error_defers_only_its_condition(self):
        failures = []
        started = []
        ledger = []
        progress = {}
        modes = {(model, True): {} for model in (GIGA, GO)}
        rows = [condition(GIGA), condition(GO), condition(GIGA, 2)]

        def worker(settings, parent, mode, env):
            self.assertIsNone(parent)
            identity = settings["model"], settings["repeat"]
            started.append(identity)
            if identity == (GIGA, 1):
                attempt, result = self.complete(settings, http_error_responses=1)
                failures.append(time.monotonic())
                return attempt.with_name(f"{attempt.name}-{len(failures)}"), result
            return self.complete(settings)

        with tempfile.TemporaryDirectory() as out, ThreadPoolExecutor(2) as pool:
            run = Path(out)
            with patch.object(scheduler, "worker", worker), patch.object(scheduler, "PROVIDER_RETRY_SECONDS", 0.02), patch.object(
                    scheduler.series, "append", side_effect=lambda run, row: ledger.append(row)):
                scheduler.submit_lanes(pool, environments(1), rows, progress, run, modes, False)
            events = [json.loads(line) for line in (run / "scheduler-events.jsonl").read_text().splitlines()]
            self.assertEqual(scheduler.deferred_conditions(run), {events[-1]["attempt"]})
        self.assertEqual([x for x in started if x[0] == GIGA], [(GIGA, 1), (GIGA, 2), (GIGA, 1), (GIGA, 1)])
        self.assertIn((GO, 1), started)
        self.assertEqual(len(ledger), 5)
        self.assertEqual([e["state"] for e in events], ["scheduled", "scheduled", "deferred"])
        self.assertGreaterEqual(failures[1] - failures[0], 0.02)
        self.assertGreaterEqual(failures[2] - failures[1], 0.04)
        records = progress[scheduler.series.key(rows[0])]
        self.assertEqual([r["kind"] for r in records], ["fresh", "technical_rerun", "technical_rerun"])
        self.assertEqual([r["replaces_technical_attempt"] for r in records[1:]], [r["attempt"] for r in records[:-1]])

    def test_http_failure_does_not_override_unverified_archive(self):
        def worker(settings, parent, mode, env):
            path, result = self.complete(settings, http_error_responses=1)
            return path, {**result, "session_verified": False}

        with self.assertRaises(RuntimeError) as raised:
            self.run_scheduler(worker, [condition(GIGA)])
        self.assertIn("Native session archive unavailable", str(raised.exception.__cause__))

    def test_swe_is_serial_even_with_multiple_slots(self):
        completed = []

        def worker(settings, parent, mode, env):
            self.assertEqual(settings["parallelism"], 1)
            completed.append(settings["repeat"])
            return self.complete(settings)

        rows = [condition(GIGA, 1, family="swe"), condition(GIGA, 2, family="swe")]
        self.run_scheduler(worker, rows, count=3, serial=True)
        self.assertEqual(completed, [1, 2])

    def test_phases_preserve_bi_fixture_and_mix_final_practical_families(self):
        rows = scheduler.series.plan()
        phases = list(scheduler.bundles(rows))
        self.assertEqual({row["case_id"] for row in phases[0]}, {"case-01"})
        self.assertEqual({row["case_id"] for row in phases[1]}, {"case-02"})
        self.assertEqual({row["family"] for row in phases[2]}, {"bi", "ticket_history", "frontend"})
        self.assertEqual({row["case_id"] for row in phases[2] if row["family"] == "bi"}, {"case-03"})
        for model in (GIGA, GO):
            first = [row for row in phases[2] if row["model"] == model and row["reasoning"]][:3]
            self.assertEqual({row["family"] for row in first}, {"bi", "ticket_history", "frontend"})
            self.assertEqual({row["agent"] for row in first}, {"pi", "opencode", "dsh"})
        excluded, *swe = phases[3:]
        self.assertTrue(all(row["case_id"] not in scheduler.series.SWE_PROMPTS for row in excluded))
        self.assertEqual(len(swe), 2)
        for wave in swe:
            self.assertEqual({row["model"] for row in wave}, {GIGA, GO})
            self.assertEqual({row["case_id"] for row in wave}, set(scheduler.series.SWE_PROMPTS))
            self.assertTrue(all(row["agent"] == "opencode" and row["repeat"] == 1 and row["reasoning"] is True for row in wave))
        self.assertEqual(swe[0][0]["case_id"], swe[1][1]["case_id"])
        self.assertEqual(swe[0][1]["case_id"], swe[1][0]["case_id"])
        self.assertCountEqual([scheduler.series.key(row) for group in phases for row in group],
                              [scheduler.series.key(row) for row in rows])

    def test_swe_waves_join_both_workers_before_swapping_tasks(self):
        rows = [r for r in scheduler.series.plan() if r["family"] == "swe" and r["case_id"] in scheduler.series.SWE_PROMPTS]
        waves = list(scheduler.swe_waves(rows))
        wave_number = {scheduler.series.key(row): index for index, wave in enumerate(waves) for row in wave}
        barrier = threading.Barrier(2, timeout=3)
        recorded = []

        def worker(settings, parent, mode, env):
            index = wave_number[scheduler.series.key(settings)]
            if index == 1:
                self.assertEqual(len(recorded), 2)
                self.assertTrue(all(wave_number[scheduler.series.key(row)] == 0 for row in recorded))
            self.assertEqual(settings["parallelism"], 2)
            self.assertTrue(env["STUDIO_SANDBOX_NETWORK"].endswith("-0"))
            barrier.wait()
            return self.complete(settings)

        with tempfile.TemporaryDirectory() as out, ThreadPoolExecutor(6) as pool:
            run = Path(out)
            modes = {(model, True): {} for model in (GIGA, GO)}
            progress = {}
            with patch.object(scheduler, "worker", worker), patch.object(scheduler.series, "append", side_effect=lambda run, row: recorded.append(row)):
                for wave in waves:
                    scheduler.submit_swe_wave(pool, environments(3), wave, progress, run, modes, False, None, 2)
            events = [json.loads(line) for line in (run / "scheduler-events.jsonl").read_text().splitlines()]
        self.assertEqual(len(recorded), 4)
        self.assertEqual([event["parallelism"] for event in events], [2, 2])

    def test_swe_memory_policy_records_fallback_and_unlimited_capacity(self):
        with tempfile.TemporaryDirectory() as out:
            run = Path(out)
            for value, expected in ((str(8 * 1024**3), 1), (str(scheduler.SWE_PAIR_MIN_MEMORY), 2), ("max", 2)):
                with patch.object(scheduler, "swe_memory_limit", return_value=value):
                    self.assertEqual(scheduler.swe_policy(run), expected)
                policy = json.loads((run / "swe-policy.json").read_text())
                self.assertEqual(policy["parallel_swe"], expected)
                self.assertEqual(policy["memory_max"], value)

    def test_single_remaining_swe_condition_uses_serial_width(self):
        def worker(settings, parent, mode, env):
            self.assertEqual(settings["parallelism"], 1)
            return self.complete(settings)

        row = condition(GIGA, family="swe", agent="opencode")
        with tempfile.TemporaryDirectory() as out, ThreadPoolExecutor(6) as pool:
            run = Path(out)
            with patch.object(scheduler, "worker", worker), patch.object(scheduler.series, "append"):
                scheduler.submit_swe_wave(pool, environments(3), [row], {}, run, {(GIGA, True): {}}, False, None, 2)
            event = json.loads((run / "scheduler-events.jsonl").read_text())
        self.assertEqual(event["parallelism"], 1)


if __name__ == "__main__":
    unittest.main()
