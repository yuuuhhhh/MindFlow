"""Fake-clock state tests with actual isolated CSVs; no real BLE or media decoding."""
import asyncio
import copy
import csv
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from app.configuration import DATA_SCHEMA_VERSION, EXPERIMENT_PROTOCOL_ID
from app.controller import Controller, CLOCK_SYNC_POLICY, ExperimentError
from app.device import RealDevice
from app.protocol import encode_frame
from experiment_fixture import FakeClock, make_experiment_root, write_json

OWNER = "controller-owner"
OBSERVER = "controller-observer"


class ControllerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mindflow-controller-")
        self.root = Path(self.temporary.name)
        make_experiment_root(self.root)
        self.clock = FakeClock()
        self.controller = Controller(self.root, simulate=True, clock=self.clock)
        await self.controller.initialize()
        self.sequence = self.requests = self.event_index = 0
        self.controller.on_status("connected", "test injected connection")
        self.feed()
        await self.prepare_browser()

    async def asyncTearDown(self):
        await self.controller.close()
        self.temporary.cleanup()

    def feed(self):
        self.controller.on_data(encode_frame(self.sequence, 100 + self.sequence, -200 - self.sequence))
        self.sequence = (self.sequence + 1) % 256

    def body(self, **kwargs):
        result = {"client_id": OWNER}
        if self.controller.session:
            result["session_id"] = self.controller.session["session_id"]
        return dict(result, **kwargs)

    async def prepare_browser(self):
        await self.controller.action("browser_probe", self.body(videos=[
            {"video_id": v["video_id"], "playable": True, "duration_seconds": v["duration_seconds"]}
            for v in self.controller.catalog]))
        await self.sync()

    async def sync(self):
        if not hasattr(self, 'sync_offset_ns'):
            self.sync_offset_ns = self.clock() - 1_000_000_000
        await self.controller.action("sync", self.body(
            client_midpoint_ms=(self.clock()-self.sync_offset_ns)/1e6,
            server_monotonic_ns=self.clock(), rtt_ms=4))

    def identity(self, **kwargs):
        return dict(dict(subject_id="001", participant_name="测试被试", round=1,
                         high_video_id="V01", low_video_id="V02"), **kwargs)

    async def start(self, **kwargs):
        self.requests += 1
        self.feed()
        await self.sync()
        body = self.body(**self.identity(**kwargs), request_id=f"start-request-{self.requests:04}",
                         audio_confirmed=True)
        preview = await self.controller.action("preflight", body)
        body["plan_id"] = preview["plan_id"]
        return await self.controller.action("start", body), body

    async def advance(self, seconds, *, with_data=True, heartbeat=True, auto_sync=True, auto_accept_baseline=True):
        remaining = seconds
        while remaining > 1e-8:
            step = min(.25, remaining)
            self.clock.advance(step)
            remaining -= step
            if with_data and self.controller.session.get('stage') == 'baseline':
                # A quarter-second tick carries a batch at the configured sample rate.
                frames = []
                for _ in range(round(step * self.controller.settings['nominal_sample_rate'])):
                    raw = (self.sequence % 32 - 16) * 20
                    frames.append(encode_frame(self.sequence, raw, -raw))
                    self.sequence = (self.sequence + 1) % 256
                if frames:
                    self.controller.on_data(b"".join(frames))
            elif with_data:
                self.feed()
            if heartbeat and self.controller.recording:
                await self.controller.action("heartbeat", self.body())
            if auto_sync and self.controller.recording:
                sync = self.controller.syncs.get(OWNER)
                if sync is not None and self.clock()-sync['updated_ns'] >= 30e9:
                    await self.sync()
            await self.controller.tick()
            if auto_accept_baseline and self.controller.recording and self.controller.session['stage'] == 'baseline_review':
                await self.accept_baseline()
            await asyncio.sleep(0)

    def baseline_body(self, **extra):
        attempt = self.controller.session['current_baseline_attempt']
        return self.body(block_id=self.controller.session['current_block']['block_id'],
            baseline_attempt_id=attempt['baseline_attempt_id'],
            request_id='baseline-request-' + str(self.requests) + '-' + attempt['baseline_attempt_id'], **extra)

    async def accept_baseline(self):
        return await self.controller.action('baseline_accept', self.baseline_body())

    def presentation(self, **extra):
        self.event_index += 1
        block = self.controller.session.get("current_block")
        trial = self.controller.session.get("current_trial")
        result = self.body(block_id=block["block_id"] if block else None,
                           client_event_id=f"event-{self.event_index:06}",
                           client_performance_ms=(self.clock()-self.sync_offset_ns)/1e6)
        if trial:
            result["trial_id"] = trial["trial_id"]
        result.update(extra)
        return result

    def media_body(self, kind, position, **extra):
        return self.presentation(event_type=kind, media_position_ms=position*1000,
                                 playback_rate=1, **extra)

    async def media(self, kind, position, **extra):
        body = self.media_body(kind, position, **extra)
        await self.controller.action("media", body)
        return body

    async def show_probe(self):
        body = self.presentation()
        await self.controller.action("probe_onset", body)
        return body

    async def rate(self, attention=3, effort=5):
        trial = self.controller.session["current_trial"]
        body = self.body(block_id=self.controller.session["current_block"]["block_id"],
                         trial_id=trial["trial_id"], attention_score=attention,
                         effort_score=effort, request_id=f"rate-{trial['trial_id']}")
        await self.controller.action("rating", body)
        return body

    async def watch_trial(self, attention=3, effort=5):
        trial = self.controller.session["current_trial"]
        start, end = trial["planned_start_seconds"], trial["planned_end_seconds"]
        await self.media("playing", start)
        position = start
        while end-position > 1e-8:
            step = min(.5, end-position)
            await self.advance(step)
            position += step
            if end-position > 1e-8:
                await self.media("progress", position)
        await self.media("ended" if trial["segment_index"] == 10 else "boundary", end)
        self.assertEqual(self.controller.session["stage"], "probe")
        await self.show_probe()
        return await self.rate(attention, effort)

    async def finish_video(self):
        self.assertEqual(self.controller.session["stage"], "video_ready")
        for segment in range(1, 11):
            self.assertEqual(self.controller.session["current_trial"]["segment_index"], segment)
            await self.watch_trial(1+(segment % 7), 1+((segment+2) % 7))
        self.assertEqual(self.controller.session["stage"], "quiz")
        for index in range(4):
            question = self.controller.state()["session"]["current_question"]
            await self.controller.action("question_onset", self.presentation(question_id=question["question_id"]))
            block = self.controller.session["current_block"]
            answer = block["quiz"]["questions"][index]
            self.last_quiz_answer = self.body(
                block_id=block["block_id"], question_id=answer["question_id"],
                response_option_id=answer["correct_option_id"], request_id=f"quiz-{block['block_id']}-{index}")
            await self.controller.action("quiz_answer", self.last_quiz_answer)

    async def test_single_video_makeup_completes_and_verifies(self):
        for condition in ("H", "L"):
            with self.subTest(condition=condition):
                await self.start(acquisition_mode="single_video_makeup",
                                 makeup_video_id="V02", makeup_condition=condition)
                self.assertEqual(len(self.controller.session["blocks"]), 1)
                self.assertEqual(self.controller.session["current_block"]["condition"], condition)
                await self.advance(30)
                await self.finish_video()
                self.assertEqual(self.controller.session["status"], "completed")
                directory = Path(self.controller.session["output_directory"])
                snapshot = json.loads((directory / "config.json").read_text(encoding="utf-8"))
                self.assertEqual(snapshot["summary"]["questionnaires_submitted"], 10)
                self.assertEqual(snapshot["summary"]["quiz_answers_submitted"], 4)
                self.assertEqual(snapshot["summary"]["baselines_completed"], 1)
                self.assertEqual(snapshot["acquisition_mode"], "single_video_makeup")
                self.assertEqual(snapshot["makeup_video_id"], "V02")
                with (directory / "labels.csv").open(encoding="utf-8", newline="") as stream:
                    kinds = [row["event_type"] for row in csv.DictReader(stream)]
                self.assertNotIn("REST_START", kinds)
                await self.controller.action("quiz_answer", self.last_quiz_answer)
                self.assertEqual(self.controller.session["summary"]["quiz_answers_submitted"], 4)

    async def test_single_video_makeup_validates_selection_and_plan(self):
        for extra in (dict(acquisition_mode="unknown"),
                      dict(acquisition_mode="single_video_makeup", makeup_video_id="V02", makeup_condition="X"),
                      dict(acquisition_mode="single_video_makeup", makeup_video_id="missing", makeup_condition="H")):
            with self.assertRaises(ValueError):
                await self.controller.action("preflight", self.body(**self.identity(**extra)))
        body = self.body(**self.identity(acquisition_mode="single_video_makeup",
                         makeup_video_id="V02", makeup_condition="H"),
                         request_id="makeup-plan-test", audio_confirmed=True)
        preview = await self.controller.action("preflight", body)
        body.update(plan_id=preview["plan_id"], makeup_condition="L")
        with self.assertRaises(ExperimentError):
            await self.controller.action("start", body)

    async def continue_rest(self):
        body = self.body(rest_id=self.controller.session["rest_id"], request_id="rest-continue-request")
        await self.controller.action("rest_continue", body)
        return body

    async def complete_round(self, timer_rest=False):
        await self.advance(30)
        await self.finish_video()
        self.assertEqual(self.controller.session["stage"], "inter_video_rest")
        if timer_rest:
            await self.advance(180)
        else:
            await self.continue_rest()
        self.assertEqual(self.controller.session["stage"], "baseline")
        await self.advance(30)
        await self.finish_video()
        self.assertEqual(self.controller.session["status"], "completed")

    def read_outputs(self, directory=None):
        directory = Path(directory or self.controller.session["output_directory"])
        with (directory/"eeg_raw.csv").open(encoding="utf-8", newline="") as file:
            eeg = list(csv.DictReader(file))
        with (directory/"labels.csv").open(encoding="utf-8", newline="") as file:
            labels = list(csv.DictReader(file))
        config = json.loads((directory/"config.json").read_text(encoding="utf-8"))
        return eeg, labels, config

    async def flush(self):
        await asyncio.to_thread(self.controller.recorder.barrier)

    async def reach_probe(self):
        await self.start()
        await self.advance(30)
        trial = self.controller.session["current_trial"]
        await self.media("playing", 0)
        await self.advance(trial["planned_end_seconds"])
        await self.media("boundary", trial["planned_end_seconds"])

    async def test_four_parity_round_orders_complete_with_auditable_three_files(self):
        for subject, rnd, order in [("001",1,["H","L"]),("001",2,["L","H"]),
                                    ("002",1,["L","H"]),("002",2,["H","L"])]:
            with self.subTest(subject=subject, round=rnd):
                await self.start(subject_id=subject, round=rnd)
                self.assertEqual([b["condition"] for b in self.controller.session["blocks"]], order)
                await self.complete_round(timer_rest=(subject=="002" and rnd==2))
                eeg, labels, config = self.read_outputs()
                self.assertEqual(config["schema_version"], DATA_SCHEMA_VERSION)
                self.assertEqual(config["experiment_protocol_id"], EXPERIMENT_PROTOCOL_ID)
                self.assertEqual(config["participant_name"], "测试被试")
                self.assertEqual(config["sequence_group"], "A" if subject=="001" else "B")
                self.assertEqual(config["subject_id"], subject)
                self.assertEqual(config["round"], rnd)
                directory = Path(self.controller.session["output_directory"])
                self.assertEqual({p.name for p in directory.iterdir()},
                                 {"eeg_raw.csv","labels.csv","config.json"})
                self.assertGreater(len(eeg), 0)
                self.assertEqual([int(r["sample_row_index"]) for r in eeg], list(range(len(eeg))))
                for row in eeg:
                    for ch in (0, 1):
                        self.assertAlmostEqual(float(row[f"channel_{ch}_uv"]),
                                               int(row[f"channel_{ch}_raw"]) * 0.0240405)
                counts = {"BASELINE_START":2,"BASELINE_END":2,"TRIAL_START":20,"TRIAL_END":20,
                          "PROBE_ONSET":20,"RATING_SUBMITTED":20,"QUESTION_ONSET":8,
                          "QUIZ_ANSWER_SUBMITTED":8,"REST_START":1,"REST_END":1}
                for kind, expected in counts.items():
                    self.assertEqual(sum(r["event_type"]==kind for r in labels), expected, kind)
                ratings = [r for r in labels if r["event_type"]=="RATING_SUBMITTED"]
                self.assertEqual(len({r["trial_id"] for r in ratings}), 20)
                self.assertTrue(all(1<=int(r["attention_score"])<=7 and 1<=int(r["effort_score"])<=7
                                    for r in ratings))
                self.assertTrue(all(r["round"]==str(rnd) and r["subject_id"]==subject for r in labels+eeg))
                self.assertNotIn("response_time_ms", labels[0])
                self.assertNotIn("probe_rt_ms", labels[0])
                self.assertNotIn("day", config)
                starts = [r for r in labels if r["event_type"]=="BASELINE_START"]
                ends = [r for r in labels if r["event_type"]=="BASELINE_END"]
                self.assertTrue(all(int(b["event_monotonic_ns"])-int(a["event_monotonic_ns"])>=30e9
                                    for a,b in zip(starts,ends)))

    async def test_no_cross_round_topic_exclusion(self):
        await self.start(round=1)
        await self.complete_round()
        await self.start(round=2)
        self.assertEqual(self.controller.session["round"], 2)

    async def test_numeric_identity_and_forged_group(self):
        for bad in ("person-1","-1","1.5","","１２","../1"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                await self.controller.action("preflight", self.body(**self.identity(subject_id=bad)))
        for subject, group in (("0","B"),("010","B"),("9"*64,"A")):
            result = await self.controller.action("preflight", self.body(**self.identity(subject_id=subject)))
            self.assertEqual(result["sequence_group"], group)
        with self.assertRaises(ValueError):
            await self.controller.action("preflight", self.body(**self.identity(), sequence_group="B"))

    async def test_invalid_round_name_and_duplicate_selection(self):
        for extra in ({"round":0},{"round":3},{"round":True},{"round":"1"},
                      {"participant_name":""},{"low_video_id":"V01"}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                await self.controller.action("preflight", self.body(**self.identity(**extra)))

    async def test_empty_material_library_opens_but_cannot_start_experiment(self):
        await self.controller.close()
        make_experiment_root(self.root, video_count=0)
        self.controller = Controller(self.root, simulate=True, clock=self.clock)
        await self.controller.initialize()
        self.assertEqual(self.controller.catalog, [])
        self.assertTrue(self.controller.state()["preflight_errors"])
        with self.assertRaises(ValueError):
            await self.controller.action("preflight", self.body(**self.identity()))
        self.assertIsNone(self.controller.session)

    async def check_unit_conversion(self, enabled):
        await self.controller.close()
        settings = dict(self.controller.settings, uv_verified=enabled)
        write_json(self.root / "config/settings.json", settings)
        self.controller = Controller(self.root, simulate=True, clock=self.clock)
        await self.controller.initialize()
        self.controller.on_status("connected", "unit conversion injected connection")
        self.feed()
        await self.prepare_browser()
        await self.start()
        cases = [(1000, -1000), (-1000, 1000), (0, 0), (8388607, -8388608)]
        for ch0, ch1 in cases:
            self.controller.on_data(encode_frame(self.sequence, ch0, ch1))
            self.sequence = (self.sequence + 1) % 256
        wave = self.controller.waveform(after_sequence=0)
        self.assertEqual(wave["unit"], "µV" if enabled else "ADC counts")
        self.assertEqual(len(wave["samples"]), len(cases))
        for sample, values in zip(wave["samples"], cases):
            for ch, raw in enumerate(values):
                self.assertAlmostEqual(sample[f"channel_{ch}"], raw * (0.0240405 if enabled else 1))
        await self.controller.action("abort", self.body())
        eeg, _, config = self.read_outputs()
        self.assertEqual(len(eeg), len(cases))
        self.assertEqual(config["plan_settings"]["uv_verified"], enabled)
        self.assertAlmostEqual(config["plan_settings"]["uv_scale"], 0.0240405)
        self.assertEqual(config["plan_settings"]["verification_notes"]["uv_scale"],
                         settings["verification_notes"]["uv_scale"])
        for row, values in zip(eeg, cases):
            for ch, raw in enumerate(values):
                self.assertEqual(int(row[f"channel_{ch}_raw"]), raw)
                if enabled:
                    self.assertAlmostEqual(float(row[f"channel_{ch}_uv"]), raw * 0.0240405)
                else:
                    self.assertEqual(row[f"channel_{ch}_uv"], "")

    async def test_uv_conversion_waveform_csv_and_snapshot(self):
        await self.check_unit_conversion(True)

    async def test_disabled_uv_preserves_adc_waveform_and_blank_csv(self):
        await self.check_unit_conversion(False)

    async def test_baseline_and_waveform_are_stage_limited(self):
        self.assertFalse(self.controller.waveform(after_sequence=0))
        await self.start()
        self.feed()
        wave = self.controller.waveform(after_sequence=0)
        self.assertTrue(wave and wave["samples"])
        self.assertEqual(wave["session_id"], self.controller.session["session_id"])
        self.assertIn("channel_0", wave["samples"][0])
        self.assertIn("channel_1", wave["samples"][0])
        await self.advance(29.75)
        self.assertEqual(self.controller.session["stage"], "baseline")
        await self.advance(.25)
        self.assertEqual(self.controller.session["stage"], "video_ready")
        self.assertFalse(self.controller.waveform(after_sequence=0))

    async def test_operator_can_accept_baseline_with_quality_warnings(self):
        await self.start()
        for _ in range(120):
            self.clock.advance(.25)
            self.feed()
            await self.controller.action("heartbeat", self.body())
            await self.controller.tick()
        attempt = self.controller.session["current_baseline_attempt"]
        self.assertFalse(attempt["qc"]["passed"])
        await self.accept_baseline()
        self.assertEqual(attempt["status"], "accepted")
        self.assertFalse(attempt["qc"]["passed"])
        self.assertEqual(self.controller.session["stage"], "video_ready")

    async def test_baseline_review_freezes_wave_and_keeps_raw_review_rows(self):
        await self.start()
        await self.advance(30, auto_accept_baseline=False)
        self.assertEqual(self.controller.session['stage'], 'baseline_review')
        attempt = copy.deepcopy(self.controller.session['current_baseline_attempt'])
        wave = self.controller.waveform()
        self.assertTrue(wave['frozen'])
        self.assertEqual(wave['elapsed_seconds'], 30)
        self.assertTrue(all(0 <= p['time_seconds'] < 30 for p in wave['samples']))
        count = self.controller.row_index
        await self.advance(2, auto_accept_baseline=False)
        self.assertGreater(self.controller.row_index, count)
        self.assertEqual(self.controller.waveform()['samples'], wave['samples'])
        await self.flush()
        eeg, _, _ = self.read_outputs()
        baseline = [row for row in eeg if row['stage'] == 'baseline']
        review = [row for row in eeg if row['stage'] == 'baseline_review']
        self.assertEqual(len(baseline), attempt['end_sample_row_index_exclusive']-attempt['start_sample_row_index'])
        self.assertTrue(review)
        self.assertTrue(all(int(row['received_monotonic_ns']) >= attempt['ended_monotonic_ns'] for row in review))
        self.assertTrue(all(row['baseline_attempt_id'] == attempt['baseline_attempt_id'] for row in baseline+review))
        await self.accept_baseline()
        self.assertEqual(self.controller.session['stage'], 'video_ready')
        self.assertIsNone(self.controller.waveform())

    async def test_baseline_restart_midway_and_after_review_is_audited_and_idempotent(self):
        await self.start()
        with self.assertRaises(ExperimentError):
            await self.accept_baseline()
        await self.advance(5, auto_accept_baseline=False)
        old = self.controller.session['current_baseline_attempt']['baseline_attempt_id']
        request = self.baseline_body(reason='调整佩戴后重新静息')
        result = await self.controller.action('baseline_restart', request)
        self.assertEqual(await self.controller.action('baseline_restart', request), result)
        self.assertEqual(len(self.controller.session['current_block']['baseline_attempts']), 2)
        with self.assertRaises(ExperimentError):
            await self.controller.action('baseline_restart', dict(request, request_id='new-stale-request'))
        with self.assertRaises(ExperimentError):
            await self.controller.action('baseline_restart', dict(request, reason='changed reason'))
        with self.assertRaises(ExperimentError):
            await self.controller.action('baseline_restart', dict(self.baseline_body(reason=''), client_id=OBSERVER))
        await self.advance(30, auto_accept_baseline=False)
        await self.controller.action('baseline_restart', self.baseline_body(reason='检查缓慢漂移'))
        await self.advance(30, auto_accept_baseline=False)
        await self.accept_baseline()
        await self.finish_video()
        await self.continue_rest()
        await self.advance(30)
        await self.finish_video()
        self.assertEqual(self.controller.session['status'], 'completed', self.controller.session['reason'])
        eeg, labels, config = self.read_outputs()
        attempts = config['blocks'][0]['baseline_attempts']
        self.assertEqual([a['status'] for a in attempts], ['superseded', 'superseded', 'accepted'])
        self.assertEqual([a['duration_seconds'] for a in attempts], [5, 30, 30])
        self.assertEqual(config['blocks'][0]['accepted_baseline_attempt_id'], attempts[-1]['baseline_attempt_id'])
        self.assertEqual(attempts[0]['baseline_attempt_id'], old)
        self.assertEqual(sum(row['event_type'] == 'BLOCK_START' for row in labels), 2)
        self.assertEqual(sum(row['event_type'] == 'BASELINE_RESTART' for row in labels), 2)
        self.assertEqual(sum(row['event_type'] == 'BASELINE_START' for row in labels), 4)
        self.assertEqual(sum(row['event_type'] == 'BASELINE_END' for row in labels), 4)
        self.assertEqual([int(row['sample_row_index']) for row in eeg], list(range(len(eeg))))
        for attempt in attempts:
            rows = eeg[attempt['start_sample_row_index']:attempt['end_sample_row_index_exclusive']]
            self.assertTrue(rows)
            self.assertTrue(all(row['stage'] == 'baseline' and row['baseline_attempt_id'] == attempt['baseline_attempt_id'] for row in rows))

    async def test_abort_closes_collecting_baseline_attempt(self):
        await self.start()
        await self.advance(2)
        await self.controller.action('abort', self.body())
        eeg, labels, config = self.read_outputs()
        attempt = config['blocks'][0]['baseline_attempts'][0]
        self.assertEqual(attempt['status'], 'interrupted')
        self.assertEqual(attempt['duration_seconds'], 2)
        self.assertEqual(attempt['end_sample_row_index_exclusive'], len(eeg))
        self.assertEqual(sum(row['event_type'] == 'BASELINE_END' for row in labels), 1)

    async def test_batched_wave_times_are_estimated_but_receipt_values_unchanged(self):
        await self.start()
        self.clock.advance(.1)
        frames = b''.join(encode_frame((self.sequence+i)%256, 100+i, -100-i) for i in range(10))
        self.controller.on_data(frames)
        self.sequence = (self.sequence+10)%256
        wave = self.controller.waveform()
        times = [row['time_seconds'] for row in wave['samples']]
        self.assertEqual(len(times), 10)
        self.assertTrue(all(a < b for a, b in zip(times, times[1:])))
        self.assertAlmostEqual(times[-1]-times[0], 9/250)
        self.assertEqual(len({row['received_monotonic_ns'] for row in wave['samples']}), 1)

    async def test_transient_warning_before_gap_survives_restart_audit(self):
        await self.start()
        # A brief jump followed by a lost frame before the next one-second tick
        # must not disappear when continuity-aware metrics reset their window.
        for raw in (0, 20000):
            self.clock.advance(.004)
            self.controller.on_data(encode_frame(self.sequence, raw, -raw))
            self.sequence = (self.sequence + 1) % 256
        self.sequence = (self.sequence + 1) % 256
        self.clock.advance(.004)
        self.controller.on_data(encode_frame(self.sequence, 0, 0))
        self.sequence = (self.sequence + 1) % 256
        self.assertTrue(any(item['code'] == 'jump' for item in self.controller.session['current_baseline_attempt']['warning_history']))
        await self.controller.action('baseline_restart', self.baseline_body(reason='瞬时突跳后检查佩戴'))
        await self.controller.action('abort', self.body())
        _, labels, config = self.read_outputs()
        previous = config['blocks'][0]['baseline_attempts'][0]
        self.assertTrue(any(item['code'] == 'jump' for item in previous['warning_history']))
        self.assertTrue(any(row['event_type'] == 'BASELINE_QUALITY_BEFORE_GAP' for row in labels))
        self.assertEqual(config['blocks'][0]['baseline_attempts'][1]['warning_history'], [])

    async def test_late_tick_ends_baseline_at_deadline_without_backward_warning_times(self):
        await self.start()
        await self.advance(29.75, auto_accept_baseline=False)
        self.clock.advance(.5)
        await self.controller.action('heartbeat', self.body())
        await self.controller.tick()
        attempt = self.controller.session['current_baseline_attempt']
        self.assertEqual(self.controller.session['stage'], 'baseline_review')
        self.assertEqual(attempt['duration_seconds'], 30)
        self.assertTrue(all(item['first_seen_monotonic_ns'] <= item['last_seen_monotonic_ns'] <= attempt['ended_monotonic_ns']
                            for item in attempt['warning_history']))

    async def test_visible_between_tick_warnings_are_in_same_state_and_saved_on_restart(self):
        await self.start()
        # Deliberately never call tick while producing a flat run then a jump.
        # Polling the state must be enough to journal a displayed warning.
        for raw in [0] * 253 + [20000]:
            self.clock.advance(.004)
            self.controller.on_data(encode_frame(self.sequence, raw, -raw))
            self.sequence = (self.sequence+1) % 256
        displayed = self.controller.state()['session']
        visible_codes = {w['code'] for ch in displayed['signal_quality']['channels'] for w in ch['warnings']}
        history_codes = {w['code'] for w in displayed['current_baseline_attempt']['warning_history']}
        self.assertTrue({'flat', 'jump'} <= visible_codes)
        self.assertTrue(visible_codes <= history_codes)
        self.assertTrue(history_codes <= {w['code'] for w in displayed['current_block']['baseline_attempts'][0]['warning_history']})
        # A following gap clears the detector window; it must not erase what
        # the preceding state already reported to the participant.
        self.sequence = (self.sequence+1) % 256
        self.clock.advance(.004)
        self.controller.on_data(encode_frame(self.sequence, 0, 0))
        self.sequence = (self.sequence+1) % 256
        await self.controller.action('baseline_restart', self.baseline_body(reason='检查界面提示的突跳和平直'))
        await self.controller.action('abort', self.body())
        _, _, config = self.read_outputs()
        saved = config['blocks'][0]['baseline_attempts'][0]['warning_history']
        self.assertTrue(visible_codes <= {w['code'] for w in saved})

    async def test_state_warning_times_stop_at_deadline_and_review_history_is_frozen(self):
        await self.start()
        await self.advance(29.75, auto_accept_baseline=False)
        self.clock.advance(.5)
        self.controller.state()
        await self.controller.action('heartbeat', self.body())
        await self.controller.tick()
        first = copy.deepcopy(self.controller.state()['session']['current_baseline_attempt'])
        await self.advance(.5, auto_accept_baseline=False)
        second = self.controller.state()['session']['current_baseline_attempt']
        self.assertEqual(first['warning_history'], second['warning_history'])
        self.assertTrue(all(w['last_seen_monotonic_ns'] <= first['ended_monotonic_ns']
                            for w in first['warning_history']))

    async def test_initial_snapshot_has_clock_identity_before_first_formal_frame(self):
        await self.start()
        _,_,config = self.read_outputs()
        self.assertIn("started_monotonic_ns", config)
        self.assertEqual(config["participant_name"], "测试被试")
        self.assertEqual(config["sequence_group"], "A")
        self.assertEqual(config["current_stage"], "baseline")
        self.assertEqual(config["timing"]["host_clock"]["name"], "injected_test_clock")

    async def test_default_high_resolution_clock_is_preserved_in_snapshot(self):
        await self.controller.close()
        self.controller = Controller(self.root, simulate=True)
        self.assertIs(self.controller.clock, time.perf_counter_ns)
        self.clock = self.controller.clock
        await self.controller.initialize()
        self.controller.on_status("connected", "test injected connection; no BLE")
        self.feed()
        await self.prepare_browser()
        await self.start()
        _, _, config = self.read_outputs()
        info = time.get_clock_info("perf_counter")
        metadata = config["timing"]["host_clock"]
        self.assertEqual(metadata["name"], "time.perf_counter_ns")
        self.assertEqual(metadata["implementation"], info.implementation)
        self.assertEqual(metadata["resolution_seconds"], info.resolution)
        self.assertTrue(metadata["monotonic"])
        self.assertEqual(self.controller.quality.snapshot(self.clock())["data_status"], "waiting")

    async def test_probe_waiting_not_buffering_and_presentation_required(self):
        await self.reach_probe()
        with self.assertRaises(ValueError):
            await self.rate()
        await self.show_probe()
        await self.advance(20)
        self.assertTrue(self.controller.recording)
        self.assertEqual(self.controller.session["stage"], "probe")
        await self.rate()
        self.assertEqual(self.controller.session["stage"], "video_ready")

    async def test_invalid_and_duplicate_ratings(self):
        await self.reach_probe()
        onset = await self.show_probe()
        await self.controller.action("probe_onset", onset)
        for invalid in (0,8,True,3.5,"4"):
            with self.subTest(score=invalid), self.assertRaises(ValueError):
                await self.rate(attention=invalid)
        rating = await self.rate()
        await self.controller.action("rating", rating)
        with self.assertRaises(ValueError):
            await self.controller.action("rating", dict(rating, effort_score=1))
        await self.flush()
        _,labels,_ = self.read_outputs()
        self.assertEqual(sum(r["event_type"]=="RATING_SUBMITTED" for r in labels), 1)
        self.assertEqual(sum(r["event_type"]=="PROBE_ONSET" for r in labels), 1)

    async def test_quiz_requires_presentation_and_has_no_answer_timeout(self):
        await self.start()
        await self.advance(30)
        for _ in range(10):
            await self.watch_trial()
        question = self.controller.state()["session"]["current_question"]
        body = self.body(block_id=self.controller.session["current_block"]["block_id"],
                         question_id=question["question_id"], response_option_id="A", request_id="quiz-first-request")
        with self.assertRaises(ValueError):
            await self.controller.action("quiz_answer", body)
        await self.controller.action("question_onset", self.presentation(question_id=question["question_id"]))
        await self.advance(20)
        self.assertEqual(self.controller.session["stage"], "quiz")
        with self.assertRaises(ValueError):
            await self.controller.action("quiz_answer", dict(body, response_option_id="E"))
        await self.controller.action("quiz_answer", body)
        await self.controller.action("quiz_answer", body)
        self.assertEqual(self.controller.session["question_index"], 1)

    async def test_public_state_and_plan_do_not_leak_answers(self):
        preview = await self.controller.action("preflight", self.body(**self.identity()))
        for payload in (preview,self.controller.state()):
            serial = json.dumps(payload)
            self.assertNotIn("correct_option_id", serial)
            self.assertNotIn("Private answer explanation", serial)
        await self.start()
        await self.advance(30)
        for _ in range(10):
            await self.watch_trial()
        state = self.controller.state()
        self.assertIn("prompt", state["session"]["current_question"])
        serial = json.dumps(state)
        for secret in ("correct_option_id","Private answer explanation","is_correct"):
            self.assertNotIn(secret, serial)

    async def test_rest_timer_continue_race_starts_one_second_baseline(self):
        await self.start()
        await self.advance(30)
        await self.finish_video()
        self.assertFalse(self.controller.waveform(after_sequence=0))
        await self.advance(179.75)
        body = self.body(rest_id=self.controller.session["rest_id"], request_id="rest-race-request")
        self.clock.advance(.25)
        self.feed()
        await self.controller.action("heartbeat", self.body())
        await asyncio.gather(self.controller.tick(), self.controller.action("rest_continue", body))
        await self.controller.action("rest_continue", body)
        self.assertEqual(self.controller.session["stage"], "baseline")
        await self.flush()
        _,labels,_ = self.read_outputs()
        self.assertEqual(sum(r["event_type"]=="REST_END" for r in labels), 1)
        self.assertEqual(sum(r["event_type"]=="BASELINE_START" for r in labels), 2)

    async def test_immediate_rest_continue_does_not_skip_second_baseline(self):
        await self.start()
        await self.advance(30)
        await self.finish_video()
        await self.continue_rest()
        self.assertEqual(self.controller.session["stage"], "baseline")
        with self.assertRaises(ValueError):
            await self.media("playing", 0)
        await self.advance(29.75)
        self.assertEqual(self.controller.session["stage"], "baseline")

    async def test_buffering_splits_play_intervals_without_duplicate_trial(self):
        await self.start()
        await self.advance(30)
        trial = self.controller.session["current_trial"]
        end = trial["planned_end_seconds"]
        await self.media("playing",0)
        await self.advance(.25)
        await self.media("waiting",.25)
        await self.advance(2)
        await self.media("playing",.25)
        await self.advance(end-.25)
        await self.media("boundary",end)
        await self.show_probe()
        await self.rate()
        await self.flush()
        _,labels,_ = self.read_outputs()
        rows = [r for r in labels if r["trial_id"]==trial["trial_id"]]
        self.assertEqual(sum(r["event_type"]=="TRIAL_START" for r in rows),1)
        self.assertEqual(sum(r["event_type"]=="VIDEO_PLAYING" for r in rows),2)
        self.assertTrue(any(r["stage"]=="video_buffering" for r in rows))
        self.assertTrue(any(r["stage"]=="probe" for r in rows))

    async def test_actual_boundary_offset_is_saved(self):
        await self.start()
        await self.advance(30)
        end = self.controller.session["current_trial"]["planned_end_seconds"]
        await self.media("playing",0)
        await self.advance(end+.05)
        await self.media("boundary",end+.05)
        await self.show_probe()
        await self.rate()
        await self.flush()
        _,labels,_ = self.read_outputs()
        row = next(r for r in labels if r["event_type"]=="TRIAL_END")
        self.assertAlmostEqual(float(row["planned_media_position_ms"]),end*1000)
        self.assertAlmostEqual(float(row["media_position_ms"]),(end+.05)*1000)
        self.assertAlmostEqual(float(row["boundary_error_ms"]),50)

    async def test_stage_clock_lower_bound_rejects_overlap_and_audits_small_clamp(self):
        await self.start()
        await self.advance(30)
        started = self.controller.session["stage_started_ns"]
        old = self.media_body("playing", 0)
        old["client_performance_ms"] -= 100
        with self.assertRaises(ValueError):
            await self.controller.action("media", old)
        self.assertEqual(self.controller.session["stage"], "video_ready")
        near = self.media_body("playing", 0)
        near["client_performance_ms"] -= 1
        await self.controller.action("media", near)
        await self.flush()
        _, labels, _ = self.read_outputs()
        end = next(r for r in labels if r["event_type"] == "BASELINE_END")
        begin = next(r for r in labels if r["event_type"] == "TRIAL_START")
        self.assertGreaterEqual(int(begin["event_monotonic_ns"]), int(end["event_monotonic_ns"]))
        self.assertEqual(int(begin["event_monotonic_ns"]), started)
        audit = json.loads(begin["details_json"])["clock_adjustment"]
        self.assertEqual(audit["adjustment_ns"], 1_000_000)
        self.assertEqual(audit["mapped_monotonic_ns"], started - 1_000_000)
        rejected = next(r for r in labels if r['event_type'] == 'CLOCK_EVENT_REJECTED')
        rejected_audit = json.loads(rejected['details_json'])
        self.assertEqual(rejected_audit['mapped_monotonic_ns'], started - 100_000_000)
        self.assertEqual(rejected_audit['lower_bound_monotonic_ns'], started)
        self.assertEqual(rejected_audit['server_received_monotonic_ns'], started)
        self.assertEqual(rejected_audit['tolerance_ns'], 3_000_000)

    async def test_probe_and_question_onsets_cannot_precede_their_ready_times(self):
        await self.reach_probe()
        old = self.presentation()
        old["client_performance_ms"] -= 100
        with self.assertRaises(ValueError):
            await self.controller.action("probe_onset", old)
        self.assertNotIn(self.controller.session["current_trial"]["trial_id"], self.controller.presented_probes)
        await self.show_probe()
        await self.rate()
        for _ in range(9):
            await self.watch_trial()
        question = self.controller.state()["session"]["current_question"]
        await self.controller.action("question_onset", self.presentation(question_id=question["question_id"]))
        await self.advance(.25)
        await self.controller.action("quiz_answer", self.body(
            block_id=self.controller.session["current_block"]["block_id"], question_id=question["question_id"],
            response_option_id="A", request_id="answer-first-question"))
        next_question = self.controller.state()["session"]["current_question"]
        old = self.presentation(question_id=next_question["question_id"])
        old["client_performance_ms"] -= 100
        with self.assertRaises(ValueError):
            await self.controller.action("question_onset", old)
        await self.controller.action("question_onset", self.presentation(question_id=next_question["question_id"]))

    async def test_final_quiz_answer_retries_are_idempotent_after_completion(self):
        await self.start()
        await self.complete_round()
        directory = Path(self.controller.session["output_directory"])
        saved = {p.name: p.read_bytes() for p in directory.iterdir()}
        await self.controller.action("quiz_answer", self.last_quiz_answer)
        with self.assertRaises(ValueError):
            await self.controller.action("quiz_answer", dict(self.last_quiz_answer, response_option_id="B"))
        self.assertEqual({p.name: p.read_bytes() for p in directory.iterdir()}, saved)
        self.assertEqual(self.controller.session["status"], "completed")

    async def test_clock_resync_small_backward_shift_keeps_media_order(self):
        await self.start()
        await self.advance(30)
        await self.media("playing", 0)
        await self.advance(.2)
        await self.media("progress", .2)
        previous_ns = self.controller.session["current_trial"]["last_media_event_ns"]
        midpoint = (self.clock() - self.sync_offset_ns) / 1e6
        await self.controller.action("sync", self.body(
            client_midpoint_ms=midpoint, server_monotonic_ns=self.clock()-1_000_000, rtt_ms=4))
        await self.media("progress", .2)
        await self.media("waiting", .2)
        self.assertEqual(self.controller.session["current_trial"]["last_media_event_ns"], previous_ns)
        self.assertEqual(self.controller.session["stage"], "video_buffering")
        await self.flush()
        _, labels, _ = self.read_outputs()
        row = next(r for r in labels if r["event_type"] == "VIDEO_WAITING")
        audit = json.loads(row["details_json"])["clock_adjustment"]
        self.assertEqual(audit["adjustment_ns"], 1_000_000)
        self.assertEqual(audit["corrected_monotonic_ns"], previous_ns)

    async def test_high_rtt_offset_jump_keeps_good_sync_and_accepts_normal_progress(self):
        await self.start()
        await self.advance(30)
        await self.media('playing', 0)
        await self.advance(.25)
        previous = copy.deepcopy(self.controller.syncs[OWNER])
        result = await self.controller.action('sync', self.body(
            client_midpoint_ms=(self.clock()-self.sync_offset_ns)/1e6,
            server_monotonic_ns=self.clock()+124_900_200, rtt_ms=319.7,
            probe_count=5, selection='minimum-rtt'))
        self.assertFalse(result['accepted'])
        self.assertTrue(result['has_usable_sync'])
        self.assertEqual(result['reason'], 'rtt_above_limit')
        self.assertEqual(self.controller.syncs[OWNER], previous)
        await self.media('progress', .25)
        self.assertTrue(self.controller.recording)
        self.assertEqual(self.controller.session['stage'], 'video_playing')
        await self.flush()
        _, labels, config = self.read_outputs()
        rejected = next(r for r in labels if r['event_type'] == 'CLOCK_SYNC_REJECTED')
        audit = json.loads(rejected['details_json'])
        self.assertAlmostEqual(audit['candidate_offset_ns']-audit['retained_offset_ns'], 124_900_200)
        self.assertEqual(audit['candidate']['probe_count'], 5)
        self.assertEqual(audit['candidate']['selection'], 'minimum-rtt')
        self.assertEqual(config['timing']['clock_sync_policy'], CLOCK_SYNC_POLICY)
        self.assertEqual(config['software_version'], '2.2.0')

    async def test_initial_all_bad_clock_samples_cannot_start(self):
        self.controller.syncs.clear()
        for _ in range(5):
            result = await self.controller.action('sync', self.body(client_midpoint_ms=1000,
                server_monotonic_ns=self.clock()+124_900_200, rtt_ms=319.7,
                probe_count=5, selection='minimum-rtt'))
            self.assertFalse(result['accepted'])
            self.assertFalse(result['has_usable_sync'])
        self.assertNotIn(OWNER, self.controller.syncs)
        payload = self.body(**self.identity(), request_id='bad-clock-start-test', audio_confirmed=True)
        preview = await self.controller.action('preflight', payload)
        payload['plan_id'] = preview['plan_id']
        with self.assertRaisesRegex(ValueError, '时钟同步'):
            await self.controller.action('start', payload)
        self.assertIsNone(self.controller.session)
        self.assertEqual(list(self.controller.data_root.rglob('config.json')), [])

    async def test_rejected_sync_does_not_refresh_deadline_and_expiry_interrupts(self):
        await self.start()
        initial = copy.deepcopy(self.controller.syncs[OWNER])
        for _ in range(4):
            await self.advance(30, auto_sync=False)
            result = await self.controller.action('sync', self.body(
                client_midpoint_ms=(self.clock()-self.sync_offset_ns)/1e6,
                server_monotonic_ns=self.clock(), rtt_ms=319.7))
            self.assertFalse(result['accepted'])
            self.assertTrue(self.controller.recording)
            self.assertEqual(self.controller.syncs[OWNER], initial)
        await self.advance(.25, auto_sync=False)
        self.assertEqual(self.controller.session['status'], 'interrupted')
        _, labels, config = self.read_outputs()
        self.assertEqual(config['session_status'], 'interrupted')
        self.assertIn('120秒', config['termination_reason'])
        self.assertEqual(sum(r['event_type']=='CLOCK_SYNC_EXPIRED' for r in labels), 1)
        self.assertEqual(sum(r['event_type']=='CLOCK_SYNC_REJECTED' for r in labels), 4)

    async def test_late_good_sync_cannot_revive_expired_recording(self):
        await self.start()
        previous = copy.deepcopy(self.controller.syncs[OWNER])
        self.clock.advance(120.001)
        result = await self.controller.action('sync', self.body(
            client_midpoint_ms=(self.clock()-self.sync_offset_ns)/1e6,
            server_monotonic_ns=self.clock(), rtt_ms=2, probe_count=5, selection='minimum-rtt'))
        self.assertFalse(result['accepted'])
        self.assertEqual(result['reason'], 'last_good_sync_expired')
        self.assertEqual(self.controller.syncs[OWNER], previous)
        self.assertEqual(self.controller.session['status'], 'interrupted')

    async def test_early_boundary_and_ended_do_not_advance(self):
        await self.start()
        await self.advance(30)
        await self.media("playing",0)
        await self.advance(.1)
        for kind,pos in (("boundary",.1),("ended",10)):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                await self.media(kind,pos)
        self.assertEqual(self.controller.session["current_trial"]["segment_index"],1)
        self.assertFalse(self.controller.session["current_trial"]["completed"])

    async def test_other_page_and_stale_trial_cannot_control(self):
        await self.start()
        with self.assertRaises(ValueError):
            await self.controller.action("abort", self.body(client_id=OBSERVER))
        await self.advance(30)
        with self.assertRaises(ValueError):
            await self.controller.action("media", self.media_body("playing",0,trial_id="wrong-trial"))
        self.assertTrue(self.controller.recording)

    async def test_unverified_hardware_flags_do_not_block_raw_capture(self):
        await self.controller.close()
        settings = dict(self.controller.settings, uv_verified=False)
        write_json(self.root / "config/settings.json", settings)
        self.controller = Controller(self.root, simulate=False, clock=self.clock)
        await self.controller.initialize()
        self.assertIsInstance(self.controller.device, RealDevice)
        self.controller.on_status("connected", "injected; no actual BLE")
        self.feed()
        await self.prepare_browser()
        await self.start()
        self.assertTrue(self.controller.recording)
        self.assertFalse(self.controller.settings["uv_verified"])
        self.assertTrue(all(v is False for v in self.controller.settings["validations"].values()))

    async def test_abort_retry_never_overwrites_files(self):
        await self.start()
        await self.advance(.5)
        first = Path(self.controller.session["output_directory"])
        await self.controller.action("abort", self.body())
        prior = {p.name:p.read_bytes() for p in first.iterdir()}
        await self.start()
        self.assertNotEqual(Path(self.controller.session["output_directory"]),first)
        self.assertEqual({p.name:p.read_bytes() for p in first.iterdir()},prior)

    async def test_completed_retry_requires_confirmation(self):
        await self.start()
        await self.complete_round()
        with self.assertRaises(ValueError):
            await self.start()
        await self.start(confirm_retry=True)
        self.assertTrue(self.controller.recording)

    async def test_buffering_timeout_requires_page_timeout(self):
        await self.start()
        await self.advance(30)
        await self.media("playing",0)
        await self.advance(.1)
        await self.media("pause",.1)
        await self.advance(5.25)
        self.assertTrue(self.controller.recording)
        await self.advance(30.25, heartbeat=False)
        self.assertEqual(self.controller.session["status"], "interrupted")
        self.assertIn("视频暂停或缓冲", self.controller.session["reason"])

    async def test_playback_requires_both_timeouts(self):
        await self.start()
        await self.advance(30)
        await self.media("playing", 0)
        await self.advance(6)
        self.assertTrue(self.controller.recording)
        for second in range(1, 33):
            await self.advance(1, heartbeat=False)
            await self.media("progress", second*.02)
        self.assertTrue(self.controller.recording)
        await self.advance(5, heartbeat=False)
        self.assertTrue(self.controller.recording)
        await self.advance(.25, heartbeat=False)
        self.assertEqual(self.controller.session["status"], "interrupted")
        self.assertIn("视频进度未更新", self.controller.session["reason"])

    async def test_data_and_page_timeout_interrupt(self):
        await self.start()
        self.feed()
        await self.advance(30)
        await self.media("playing", 0)
        await self.advance(3.75,with_data=False,heartbeat=False)
        await self.controller.action("heartbeat", self.body())
        self.assertTrue(self.controller.recording)
        rows = self.controller.row_index
        self.feed()
        self.assertEqual(self.controller.row_index, rows+1)
        self.assertTrue(self.controller.quality.totals['unknown_gap'])
        await self.media("boundary",self.controller.session["current_trial"]["planned_end_seconds"])
        self.assertEqual(self.controller.session["stage"], "probe")
        await self.advance(5.25,with_data=False)
        self.assertEqual(self.controller.session["reason"], "脑电数据流中断")
        self.assertEqual(self.controller.session["status"],"interrupted")
        self.feed()
        await self.start()
        # No HTTP heartbeats during baseline. Only the owning socket keeps it alive.
        for _ in range(3):
            await self.advance(10, heartbeat=False, auto_accept_baseline=False)
            self.controller.page_contact(OWNER)
        self.assertTrue(self.controller.recording)
        self.assertEqual(self.controller.session['stage'], 'baseline_review')
        for _ in range(3):
            await self.advance(10, heartbeat=False, auto_accept_baseline=False)
            self.controller.page_contact(OBSERVER)
        await self.advance(.25, heartbeat=False, auto_accept_baseline=False)
        self.assertIn('控制页面失联', self.controller.session['reason'])
        self.assertEqual(self.controller.session["status"],"interrupted")

    async def test_refresh_interrupts_and_terminal_files_are_immutable(self):
        await self.start()
        await self.controller.action("unload",self.body())
        self.assertEqual(self.controller.session["status"],"interrupted")
        directory = Path(self.controller.session["output_directory"])
        prior = {p.name:p.read_bytes() for p in directory.iterdir()}
        await self.controller.close()
        self.controller = Controller(self.root,simulate=True,clock=self.clock)
        await self.controller.initialize()
        self.assertEqual({p.name:p.read_bytes() for p in directory.iterdir()},prior)

    async def test_start_requires_audio_plan_and_browser_checks(self):
        body = self.body(**self.identity(),request_id="invalid-start-request",audio_confirmed=True)
        preview = await self.controller.action("preflight",body)
        body["plan_id"] = preview["plan_id"]
        for key,value in (("audio_confirmed",False),("plan_id","wrong-plan")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                await self.controller.action("start",dict(body,**{key:value}))
        self.controller.probes.clear()
        with self.assertRaises(ValueError):
            await self.controller.action("start",body)
        self.assertIsNone(self.controller.session)

    async def test_changed_quiz_invalidates_preflight(self):
        body = self.body(**self.identity(),request_id="changed-quiz-request",audio_confirmed=True)
        preview = await self.controller.action("preflight",body)
        body["plan_id"] = preview["plan_id"]
        path = self.root/"config/quizzes/V01.json"
        quiz = json.loads(path.read_text(encoding="utf-8"))
        quiz["questions"][0]["prompt"] += " changed"
        write_json(path,quiz)
        with self.assertRaises(ValueError):
            await self.controller.action("start",body)
        self.assertIsNone(self.controller.session)

    async def test_save_failure_never_reports_completed(self):
        await self.reach_probe()
        await self.show_probe()
        with patch.object(self.controller.recorder,"barrier",side_effect=OSError("fixture disk failure")):
            with self.assertRaises(ValueError):
                await self.rate()
        self.assertEqual(self.controller.session["status"],"save_failed")


if __name__ == "__main__":
    unittest.main()
