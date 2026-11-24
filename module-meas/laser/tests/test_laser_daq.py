"""Offline regression tests. No test opens a hardware connection."""

import argparse
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import dy_laser_self_trigger_standalone_v12 as reference
from laser_daq.acquisition import acquire
from laser_daq.analysis import AnalysisPool
from laser_daq.cli import parser_for, plan, position_range
from laser_daq.config import Point, Settings
from laser_daq.output import OutputWorker
from laser_daq.scan import run_scan
from laser_daq.session import HardwareSession
from laser_daq.root_writer import RootEventWriter


BASELINE = str(Path(__file__).resolve().parents[1] /
    "results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml")


def settings(**kwargs):
    return Settings(baseline_yaml=BASELINE, **kwargs)


def payload(records, index=0):
    hitmap = reference.empty_hitmap()
    hitmap[4][15] = len(records)
    return {"summary": {"chunk": index, "raw32_words": 6 * len(records),
            "decoded_words": 3 * len(records), "headers": len(records), "data": len(records),
            "trailers": len(records), "selected_pixel_hits": len(records), "unknown": 0,
            "bad_chunk": False, "hitmap_16x16": hitmap},
            "event_records": records, "raw32": None, "decoded": None,
            "raw32_for_dat": None, "decoded_words": None}


def records(count):
    result = []
    for i in range(count):
        record = reference.empty_event_record(i, i // 2)
        record.update(l1counter=i % 256, nheaders=1, ntrailers=1, row=[4], col=[15],
                      nhits=1, selected_pixel_hit=1, toa_code=[100+i], tot_code=[90+i],
                      cal_code=[180], bcid=[i % 3564], raw=[2**40 + i])
        # Exercise jagged multi-hit fields, empty vectors, and uint64 raw words.
        if i % 3 == 0:
            record["row"] += [4]
            record["col"] += [15]
            record["toa_code"] += [80+i]
            record["tot_code"] += [90+i]
            record["cal_code"] += [181]
            record["nhits"] = 2
        result.append(record)
    return result


class PlanningTests(unittest.TestCase):
    def test_safety_at_points_ranges_and_api(self):
        for value in (100, 101, -1, float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                Point(value, 90)
        self.assertEqual(Point(60, 90).position_mm, 60)  # inside the 100 mm NRT100 travel
        for tune in (-1, 101, 90.01, float("nan")):
            with self.subTest(tune=tune), self.assertRaises(argparse.ArgumentTypeError):
                Point(49.5, tune)
        self.assertEqual(position_range(49.4, 49.7, .1), [49.4, 49.5, 49.6])
        self.assertEqual(position_range(49.7, 49.4, -.1), [49.7, 49.6, 49.5])
        for args in ((99.9, 100, .1), (49, 50, -.1), (49, 50, float("nan"))):
            with self.assertRaises(Exception):
                position_range(*args)

    def test_dry_plan_uses_explicit_settings_and_saved_position(self):
        parser = parser_for("tune scan")
        args = parser.parse_args(["--output-dir", "/tmp/nonexistent_laser_plan_476284",
            "--baseline-yaml", BASELINE, "--row", "4", "--col", "15", "--values", "90", "89"])
        with tempfile.TemporaryDirectory() as directory:
            pixels = Path(directory) / "pixel_positions.json"
            pixels.write_text(json.dumps({"pixels": {"r4c15": {
                "measured_at": "2026-09-24T12:00:00-05:00",
                "position_y_mm": {"TOT1": 49.54214525980231}}}}))
            history = Path(directory) / "homing.json"
            history.write_text(json.dumps({"channels": {"1": {
                "homed_at": "2026-09-23T12:01:00-05:00"}}}))
            args.pixel_positions = str(pixels)
            with patch("laser_homing.HOMING_FILE", history):
                config, points = plan(args, "tune scan")
        self.assertEqual(config.max_events, 20000)
        self.assertIsNone(config.duration)
        self.assertAlmostEqual(points[0].position_mm, 49.54214525980231)
        self.assertEqual([point.tune for point in points], [90, 89])

    def test_unsafe_later_point_never_opens_session(self):
        factory = Mock()
        bad = Mock(position_mm=100, tune=90)
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(Exception):
                run_scan(settings(), [Point(49.5, 90), bad], Path(temp)/"scan",
                         session_factory=factory, analysis=False)
        factory.assert_not_called()


class TuneZTests(unittest.TestCase):
    def test_tune_scan_can_hold_z(self):
        with tempfile.TemporaryDirectory() as directory:
            argv = ["--baseline-yaml", BASELINE, "--output-dir", f"{directory}/scan", "--row", "0",
                    "--position", "38.33", "--values", "96.5", "96.4"]
            args = parser_for("tune scan").parse_args(argv + ["--z", "9.925"])
            _, points = plan(args, "tune scan")
            self.assertEqual([(p.tune, p.z_mm) for p in points], [(96.5, 9.925), (96.4, 9.925)])
            _, points = plan(parser_for("tune scan").parse_args(argv), "tune scan")
            self.assertTrue(all(p.z_mm is None for p in points))
            with self.assertRaises(Exception):
                plan(parser_for("tune scan").parse_args(argv + ["--z", "51"]), "tune scan")


class OutputTests(unittest.TestCase):
    def test_uint64_raw_and_empty_jagged_vectors(self):
        import awkward as ak
        import uproot

        data = records(2)
        data[0]["raw"] = [2**64 - 1]
        data[0]["unknown_raw"] = [2**63]
        data[1]["raw"] = []
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/"unsigned.root"
            writer = RootEventWriter(path, include_raw=True)
            writer.extend(data)
            writer.close()
            with uproot.open(path, handler=uproot.source.file.MemmapSource) as root:
                arrays = root["Events"].arrays(["raw", "unknown_raw"])
                self.assertEqual(ak.to_list(arrays["raw"]), [[2**64 - 1], []])
                self.assertEqual(ak.to_list(arrays["unknown_raw"]), [[2**63], []])

    def test_batched_root_matches_reference_and_flushes_tail(self):
        import awkward as ak
        import uproot

        data = records(11)
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            baseline = reference.RootEventWriter(directory / "reference.root", include_raw=True)
            worker = OutputWorker(directory, settings(batch_records=5, flush_interval=60,
                                                       root_include_raw=True, writer_queue_size=2))
            for i in range(0, len(data), 2):
                batch = data[i:i+2]
                baseline.extend(batch)
                worker.submit(payload(batch, i // 2))
            baseline.close()
            metrics = worker.close()
            self.assertEqual(metrics["records"], 11)
            self.assertEqual(metrics["batches"], 3)
            self.assertFalse(worker.thread.is_alive())
            self.assertFalse((directory / "events.partial.root").exists())
            # Explicit local handler avoids the sandbox's fsspec async-thread stall.
            with uproot.open(directory/"reference.root", handler=uproot.source.file.MemmapSource) as left, \
                 uproot.open(directory/"events.root", handler=uproot.source.file.MemmapSource) as right:
                self.assertEqual(left["Events"].typenames(), right["Events"].typenames())
                self.assertEqual(ak.to_list(left["Events"].arrays()), ak.to_list(right["Events"].arrays()))
                self.assertLess(right["Events"]["event"].num_baskets, left["Events"]["event"].num_baskets)
            summaries = [json.loads(line) for line in (directory/"chunks.jsonl").read_text().splitlines()]
            self.assertEqual(len(summaries), 6)
            self.assertNotIn("hitmap_16x16", summaries[0])
            self.assertEqual(summaries[0]["pixel_hits"], [{"row": 4, "col": 15, "count": 2}])

    def test_empty_root_is_readable(self):
        import uproot

        with tempfile.TemporaryDirectory() as temp:
            worker = OutputWorker(temp, settings())
            self.assertEqual(worker.close()["records"], 0)
            with uproot.open(Path(temp)/"events.root", handler=uproot.source.file.MemmapSource) as root:
                self.assertEqual(root["Events"].num_entries, 0)

    def test_worker_failure_reaches_caller_and_does_not_publish(self):
        failed = threading.Event()

        class BrokenWriter:
            def __init__(self, path, **kwargs):
                Path(path).touch()

            def extend(self, records):
                failed.set()
                raise OSError("disk full")

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as temp:
            worker = OutputWorker(temp, settings(batch_records=1), writer_factory=BrokenWriter)
            try:
                worker.submit(payload(records(1)))
            except RuntimeError:
                pass  # either submit or the next check observes the worker failure
            self.assertTrue(failed.wait(2))
            worker.thread.join(2)
            with self.assertRaisesRegex(RuntimeError, "Output worker failed"):
                worker.close()
            self.assertFalse((Path(temp)/"events.root").exists())

    def test_open_failure_reaches_caller(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(RuntimeError, "Output worker failed"):
                OutputWorker(temp, settings(), writer_factory=Mock(side_effect=OSError("open failed")))

    def test_queue_backpressure_times_out_without_dropping_accepted_payloads(self):
        entered, release = threading.Event(), threading.Event()
        accepted = []

        class SlowWriter:
            def __init__(self, path, **kwargs):
                Path(path).touch()

            def extend(self, batch):
                entered.set()
                if not release.wait(2):
                    raise TimeoutError("test writer release missing")
                accepted.extend(batch)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as temp:
            worker = OutputWorker(temp, settings(batch_records=1, writer_queue_size=1,
                writer_queue_timeout=.01), writer_factory=SlowWriter)
            try:
                worker.submit(payload(records(1)))
                self.assertTrue(entered.wait(1))
                worker.submit(payload(records(1)))
                with self.assertRaisesRegex(TimeoutError, "queue stayed full"):
                    worker.submit(payload(records(1)))
            finally:
                release.set()
                worker.close()
            self.assertEqual(len(accepted), 2)

    def test_close_drains_a_full_queue_even_after_submit_timeout_budget(self):
        entered, release = threading.Event(), threading.Event()
        accepted = []

        class SlowWriter:
            def __init__(self, path, **kwargs):
                Path(path).touch()

            def extend(self, batch):
                entered.set()
                if not release.wait(2):
                    raise TimeoutError("test writer release missing")
                accepted.extend(batch)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as temp:
            worker = OutputWorker(temp, settings(batch_records=1, writer_queue_size=1,
                writer_queue_timeout=.01), writer_factory=SlowWriter)
            worker.submit(payload(records(1)))
            self.assertTrue(entered.wait(1))
            worker.submit(payload(records(1)))
            release_timer = threading.Timer(.1, release.set)
            release_timer.start()
            try:
                self.assertEqual(worker.close()["records"], 2)
            finally:
                release.set()
                release_timer.join()
            self.assertFalse(worker.thread.is_alive())
            self.assertEqual(len(accepted), 2)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeSession:
    def __init__(self, clock, rate=10, read_cost=0):
        self.clock, self.rate, self.read_cost = clock, rate, read_cost
        self.running = False
        self.calls = []
        self.count_queries = 0

    def reset(self):
        self.calls.append("reset")

    def ensure_ready(self):
        pass

    def start(self):
        self.running = True
        self.calls.append("start")

    def stop(self):
        self.running = False
        self.calls.append("stop")

    def event_count(self):
        self.count_queries += 1
        return int(self.clock.now * self.rate)

    def status(self):
        return {"event_cnt": int(self.clock.now * self.rate), "rx_fifo": 0, "trig_enable": int(self.running)}

    def lost_words(self):
        return 0

    def read_chunk(self, index):
        self.calls.append("read" if self.running else "drain")
        self.clock.sleep(self.read_cost)
        chunk = payload(records(1) if self.rate else [], index)
        return chunk["summary"], chunk


class FakeWriter:
    def __init__(self, directory, settings):
        self.closed = False

    def check(self):
        pass

    def submit(self, payload):
        pass

    def close(self):
        self.closed = True
        return {"records": 0}


class AcquisitionTests(unittest.TestCase):
    def test_stale_word_arriving_during_readiness_is_drained_before_start(self):
        class StaleSession(FakeSession):
            def __init__(self, clock):
                super().__init__(clock)
                self.stale = True

            def status(self):
                state = super().status()
                state["rx_fifo"] = int(self.stale)
                return state

            def settle_fifo(self):
                assert not self.running
                self.stale = False
                self.pre_run_discarded_raw32_words = 250

            def start(self):
                assert not self.stale
                super().start()

        session = StaleSession(FakeClock())
        result = self.run_acquisition(settings(max_events=None, duration=.1), session)
        self.assertTrue(result["complete"])
        self.assertEqual(result["pre_run_discarded_raw32_words"], 250)
        self.assertEqual(result["start_status"]["rx_fifo"], 0)

    def test_duration_scan_accepts_valid_empty_events_outside_the_beam(self):
        session = FakeSession(FakeClock(), rate=10)
        chunk = payload([])
        chunk["summary"].update(raw32_words=4, decoded_words=2, headers=1, trailers=1,
                                data=0, selected_pixel_hits=0, unknown=0)
        session.read_chunk = Mock(return_value=(chunk["summary"], chunk))
        result = self.run_acquisition(settings(max_events=None, duration=.1), session)
        self.assertTrue(result["complete"])
        self.assertGreaterEqual(result["nonempty_chunks"], 10)
        self.assertEqual(result["totals"]["selected_pixel_hits"], 0)

    def test_unknown_words_still_fail_decode_guard(self):
        session = FakeSession(FakeClock(), rate=10)
        chunk = payload([])
        chunk["summary"].update(raw32_words=4, decoded_words=2, headers=0, trailers=0,
                                data=0, selected_pixel_hits=0, unknown=2)
        session.read_chunk = Mock(return_value=(chunk["summary"], chunk))
        with self.assertRaisesRegex(RuntimeError, "no data or valid event framing"):
            self.run_acquisition(settings(max_events=None, duration=.1), session)
        self.assertFalse(session.running)

    def test_late_fifo_word_is_drained_before_point_is_accepted(self):
        class LateWordSession(FakeSession):
            def __init__(self, clock):
                super().__init__(clock)
                self.started = False
                self.final_checks = 0

            def start(self):
                super().start()
                self.started = True

            def status(self):
                result = super().status()
                if self.started and not self.running:
                    self.final_checks += 1
                    # A delayed word arrives after the first empty readback.
                    result["rx_fifo"] = int(self.final_checks == 2)
                return result

        session = LateWordSession(FakeClock())
        result = self.run_acquisition(settings(max_events=None, duration=.1), session)
        self.assertTrue(result["complete"])
        self.assertEqual(session.calls.count("drain"), 2)
        self.assertEqual(result["final_status"]["rx_fifo"], 0)
        self.assertFalse(session.running)

    def run_acquisition(self, config, session, **kwargs):
        with tempfile.TemporaryDirectory() as temp:
            return acquire(session, config, temp, clock=session.clock, writer_factory=FakeWriter, **kwargs)

    def test_event_target_independent_of_loop_speed(self):
        for read_cost in (0, .03):
            clock = FakeClock()
            session = FakeSession(clock, read_cost=read_cost)
            result = self.run_acquisition(settings(max_events=10, timeout=2), session)
            self.assertEqual(result["stop_reason"], "event_target")
            self.assertGreaterEqual(result["final_status"]["event_cnt"], 10)
            self.assertLess(clock.now, 1.2)
            self.assertEqual(session.calls[-2:], ["stop", "drain"])

    def test_timeout_saves_incomplete_summary_and_stops(self):
        session = FakeSession(FakeClock(), rate=0)
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(RuntimeError, "incomplete.*timeout"):
                acquire(session, settings(timeout=.2), temp, clock=session.clock, writer_factory=FakeWriter)
            summary = json.loads((Path(temp)/"summary.json").read_text())["result"]
            self.assertFalse(summary["complete"])
            self.assertEqual(summary["stop_reason"], "timeout")
        self.assertFalse(session.running)

    def test_duration_idle_backoff_and_counter_throttle(self):
        session = FakeSession(FakeClock(), rate=0)
        result = self.run_acquisition(settings(max_events=None, duration=.2), session)
        self.assertEqual(result["stop_reason"], "duration")
        self.assertAlmostEqual(result["trigger_seconds"], .2)
        self.assertLess(session.calls.count("read"), 30)  # naive 2 ms loop would poll 100 times
        self.assertLess(session.count_queries, 8)

    def test_read_error_stops_and_closes_writer(self):
        session = FakeSession(FakeClock())
        session.read_chunk = Mock(side_effect=OSError("read failed"))
        writer = FakeWriter(None, None)
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(OSError, "read failed"):
                acquire(session, settings(), temp, clock=session.clock,
                        writer_factory=lambda *a: writer)
            self.assertTrue(writer.closed)
            self.assertFalse(session.running)

    def test_background_analysis_failure_stops_acquisition(self):
        session = FakeSession(FakeClock())
        check = Mock(side_effect=RuntimeError("analysis failed"))
        with self.assertRaisesRegex(RuntimeError, "analysis failed"):
            self.run_acquisition(settings(), session, check_external=check)
        self.assertFalse(session.running)

    def test_lost_words_fail_run(self):
        session = FakeSession(FakeClock())
        session.lost_words = Mock(side_effect=[0, 3])
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            self.run_acquisition(settings(max_events=None, duration=.1), session)

    def test_counter_without_selected_data_does_not_report_success(self):
        session = FakeSession(FakeClock())
        chunk = payload([])
        session.read_chunk = Mock(return_value=(chunk["summary"], chunk))
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            self.run_acquisition(settings(max_events=1), session)


class SessionTests(unittest.TestCase):
    def test_reset_drains_stale_words_with_triggers_stopped_before_start(self):
        session = HardwareSession(settings())
        session.kcu, session.rb, session.fifo = Mock(), Mock(), Mock()
        session.fifo.get_occupancy.side_effect = [0, 1, 0, 0]
        session.fifo.read_block.return_value.value.return_value = [0] * 250
        with patch("laser_daq.session.reference.reset_event_counter"), \
                patch("laser_daq.session.reference.read_node", return_value=0), \
                patch("laser_daq.session.time.sleep"):
            session.reset()
        session.rb.self_trig_stop.assert_called_once()
        session.rb.self_trig_start.assert_not_called()
        session.fifo.read_block.assert_called_once_with(250, dispatch=True)
        self.assertEqual(session.pre_run_discarded_raw32_words, 250)

    def test_unsafe_api_target_rejected_before_any_device_calls(self):
        session = HardwareSession(settings())
        session.stop = Mock()
        session._open_stage = Mock()
        with self.assertRaises(Exception):
            session.prepare(Mock(position_mm=100, tune=90), "/tmp")
        session.stop.assert_not_called()
        session._open_stage.assert_not_called()

    def test_repeated_point_does_not_move_and_reuses_connections(self):
        session = HardwareSession(settings())
        session.kcu = Mock()
        session.rb = Mock()
        session.stage = Mock()
        session.stage.get_position.return_value = 49.5
        session.stage.get_status.return_value = ["homed", "enabled"]
        session.laser = Mock()
        session.df_factory = Mock()
        session.ensure_ready = Mock()
        with patch("laser_daq.session.reference.read_node", return_value=0), \
             patch.object(session, "_open_laser"), \
             patch("laser_daq.session.pilas.apply_tune") as tune:
            session.prepare(Point(49.5, 90), "/tmp")
            session.prepare(Point(49.5, 89), "/tmp")
            self.assertEqual(tune.call_count, 2)
        session.stage.move_to.assert_not_called()
        session.laser.open.assert_not_called()

    def test_keep_out_corner_blocks_session_move(self):
        session = HardwareSession(settings())
        session.kcu = session.rb = Mock()
        session.stage = Mock()
        session.stage.get_position.side_effect = lambda channel: {1: 49.5, 2: 60.0}[channel]
        session.stage.get_status.return_value = ["homed", "enabled"]
        session.stage.get_velocity_parameters.return_value = Mock(max_velocity=109936640)
        with patch("laser_daq.session.reference.read_node", return_value=0), \
             patch.object(session, "_open_laser"):
            with self.assertRaisesRegex(ValueError, "keep-out corner"):
                session.prepare(Point(92, 90), "/tmp")
        session.stage.move_to.assert_not_called()

    def test_unhomed_stage_never_moves(self):
        session = HardwareSession(settings())
        session.kcu = session.rb = Mock()
        session.stage = Mock()
        session.stage.get_position.return_value = 49.5
        session.stage.get_status.return_value = ["enabled"]
        with patch("laser_daq.session.reference.read_node", return_value=0), \
             patch.object(session, "_open_laser"):
            with self.assertRaisesRegex(RuntimeError, "homed"):
                session.prepare(Point(49.6, 90), "/tmp")
        session.stage.move_to.assert_not_called()

    def test_unhomed_disabled_or_moving_x_stage_blocks_y_motion_and_start(self):
        for x_status, message in ((["enabled"], "X stage .channel 2. is not currently homed"),
                                  (["homed", "tracking"], "X stage .channel 2. is not enabled"),
                                  (["homed", "enabled", "moving_fw"], "channel 2 must already be homed and stationary")):
            session = HardwareSession(settings())
            session.kcu = session.rb = Mock()
            session.labjack = Mock()
            session.stage = Mock()
            session.stage.get_position.return_value = 49.5
            session.stage.get_status.side_effect = lambda channel: (
                ["homed", "enabled"] if channel == 1 else x_status)
            with patch("laser_daq.session.reference.read_node", return_value=0), \
                 patch.object(session, "_open_laser"):
                with self.assertRaisesRegex(RuntimeError, message):
                    session.prepare(Point(49.6, 90), "/tmp")
                with self.assertRaisesRegex(RuntimeError, message):
                    session.start()
            session.stage.move_to.assert_not_called()
            session.rb.self_trig_start.assert_not_called()

    def test_stage_connection_refuses_slow_velocity_on_either_channel(self):
        from types import SimpleNamespace
        from laser_homing import MAX_VELOCITY_RAW
        for slow in (1, 2):
            stage = Mock()
            stage.get_velocity_parameters.side_effect = lambda channel, scale: SimpleNamespace(
                max_velocity=1280 if channel == slow else MAX_VELOCITY_RAW)
            devices = SimpleNamespace(Thorlabs=SimpleNamespace(KinesisMotor=Mock(return_value=stage)))
            session = HardwareSession(settings())
            with patch.dict("sys.modules", {"pylablib.devices": devices}):
                with self.assertRaisesRegex(RuntimeError, f"channel {slow}. max velocity"):
                    session.current_position()
            self.assertIsNone(session.stage)
            stage.close.assert_called_once()
            stage.move_to.assert_not_called()

    def test_submicron_requested_step_is_not_skipped(self):
        session = HardwareSession(settings())
        session.kcu = session.rb = Mock()
        session.stage = Mock()
        # Y before, then X and Y for the keep-out check, then Y after the move.
        session.stage.get_position.side_effect = [49.5, 10.0, 49.5, 49.5001]
        session.stage.get_status.return_value = ["homed", "enabled"]
        session.laser = Mock()
        session.df_factory = Mock()
        session.ensure_ready = Mock()
        with patch("laser_daq.session.reference.read_node", return_value=0), \
             patch.object(session, "_open_laser"), \
             patch("laser_daq.session.pilas.apply_tune"):
            session.prepare(Point(49.5001, 90), "/tmp")
        session.stage.move_to.assert_called_once_with(49.5001, channel=1)


class ScanTests(unittest.TestCase):
    def test_one_session_multiple_points_and_analysis_join(self):
        with tempfile.TemporaryDirectory() as temp:
            fake = Mock(setup_seconds=1)
            fake.prepare.return_value = {"position_mm": 49.5, "tune": 90}
            factory = Mock()
            factory.return_value.__enter__ = Mock(return_value=fake)
            factory.return_value.__exit__ = Mock(return_value=False)
            acquire_point = Mock(return_value={"quality_flagged": False, "final_status": {"event_cnt": 20}})
            jobs = Mock()
            result = run_scan(settings(), [Point(49.5, 90), Point(49.5, 89)], Path(temp)/"scan",
                session_factory=factory, acquire_point=acquire_point, analysis_factory=lambda **k: jobs)
            self.assertTrue(result["complete"])
            factory.assert_called_once()
            self.assertEqual(fake.prepare.call_count, 2)
            self.assertEqual(acquire_point.call_count, 2)
            self.assertEqual(jobs.submit.call_count, 2)
            jobs.close.assert_called_once()

    def test_analysis_pool_bounds_work_and_reports_failure(self):
        completed = []
        pool = AnalysisPool(max_pending=1, worker=lambda directory, row, col: completed.append(directory))
        pool.submit("first", 4, 15)
        pool.submit("second", 4, 15)
        pool.close()
        self.assertEqual(completed, ["first", "second"])
        pool = AnalysisPool(worker=Mock(side_effect=RuntimeError("analysis error")))
        pool.submit("bad", 4, 15)
        with self.assertRaisesRegex(RuntimeError, "analysis error"):
            pool.close()


if __name__ == "__main__":
    unittest.main()
