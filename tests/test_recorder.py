"""Persisted recording, boundary integrity and disk-failure tests."""
import copy
import csv
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from app.configuration import (EXPERIMENT_PROTOCOL_ID, DATA_SCHEMA_VERSION, plan_fingerprint,
                               plan_for, load_settings, assignment_for)
from app.recorder import Recorder, recover_sessions, atomic_json, EEG_FIELDS, LABEL_FIELDS
from experiment_fixture import make_experiment_root


class RecorderTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mindflow-recorder-test-")
        self.root = Path(self.temporary.name)
        make_experiment_root(self.root)
        self.directory = self.root / "sub_001" / "round_01" / "session-test"
        self.failures = []
        self.failed = threading.Event()
        self.snapshot = self.planned_snapshot()
        self.recorder = None
        self.event_counter = 0

    def planned_snapshot(self, subject="001", rnd=1):
        settings = load_settings(self.root)
        plan = plan_for(self.root, rnd, subject_id=subject, high_video_id="V01", low_video_id="V02")
        blocks = copy.deepcopy(plan)
        for index, block in enumerate(blocks, 1):
            block.update(block_id=f"b{index}", baseline_completed=True, quiz_completed=True, completed=True)
            block["trials"] = [dict(trial_id=f"t{(index - 1) * 10 + segment['segment_index']}",
                                    segment_index=segment["segment_index"],
                                    trial_order_in_round=(index - 1) * 10 + segment["segment_index"],
                                    planned_start_seconds=segment["start_seconds"],
                                    planned_end_seconds=segment["end_seconds"],
                                    actual_start_position_ms=segment["start_seconds"] * 1000,
                                    actual_end_position_ms=segment["end_seconds"] * 1000,
                                    started=True, completed=True, rating_submitted=True)
                               for segment in block["segments"]]
        assignment = assignment_for(subject)
        return dict(schema_version=DATA_SCHEMA_VERSION, experiment_protocol_id=EXPERIMENT_PROTOCOL_ID,
                    session_id="session-test", subject_id=subject, participant_name="测试被试", round=rnd,
                    sequence_group=assignment["sequence_group"], group_assignment=assignment,
                    plan=plan, blocks=blocks, trials=[trial for block in blocks for trial in block["trials"]],
                    plan_settings=settings, plan_id=plan_fingerprint(subject, rnd, plan, "测试被试", settings),
                    session_status="recording", started_monotonic_ns=1000,
                    summary=dict(questionnaires_submitted=20, quiz_answers_submitted=8,
                                 blocks_completed=2, baselines_completed=2), termination_reason="")

    def tearDown(self):
        if self.recorder and not self.recorder.closed:
            self.recorder.finish(self.terminal("aborted"), False)
        self.temporary.cleanup()

    def on_error(self, reason):
        self.failures.append(reason)
        self.failed.set()

    def initialize(self, **kwargs):
        self.recorder = Recorder(self.directory, copy.deepcopy(self.snapshot), self.on_error, **kwargs)
        self.recorder.initialize()
        return self.recorder

    def terminal(self, status="completed"):
        return {**copy.deepcopy(self.snapshot), "session_status": status, "termination_reason": ""}

    def eeg(self, index=0, **extra):
        value = dict(session_id="session-test", subject_id=self.snapshot["subject_id"],
                     round=self.snapshot["round"], sample_row_index=index, device_seq=index % 256,
                     stream_epoch_id=1, channel_0_raw=-8388608, channel_1_raw=8388607,
                     channel_0_uv=None, channel_1_uv=None)
        value.update(extra)
        return value

    def event(self, kind, block=None, trial=None, **extra):
        self.event_counter += 1
        value = dict(session_id="session-test", subject_id=self.snapshot["subject_id"],
                     round=self.snapshot["round"], sequence_group=self.snapshot["sequence_group"],
                     event_id=f"e-{self.event_counter}", event_type=kind, trial_id="",
                     event_monotonic_ns=self.event_counter * 1_000_000_000,
                     details_json=json.dumps({"message": '保留中文，逗号,"引号"\n换行'}, ensure_ascii=False))
        if block:
            value.update(block_id=block["block_id"], block_order=block["block_order"],
                         video_id=block["video"]["video_id"], condition=block["condition"])
        if trial:
            value.update(trial_id=trial["trial_id"], segment_index=trial["segment_index"],
                         trial_order_in_round=trial["trial_order_in_round"])
        value.update(extra)
        return value

    def complete_rows(self, transform=None):
        self.recorder.submit("eeg", self.eeg())
        events = [self.event(kind) for kind in ("SESSION_START", "PLAN_CONFIRMED", "SELECTION_CONFIRMED")]
        for block_index, block in enumerate(self.snapshot["blocks"]):
            events += [self.event("BLOCK_START", block), self.event("BASELINE_START", block)]
            start = events[-1]
            self.event_counter += 29
            events.append(self.event("BASELINE_END", block))
            end = events[-1]
            aid = block['block_id'] + '-baseline-1'
            start_ns, end_ns = start['event_monotonic_ns'], end['event_monotonic_ns']
            start['details_json'] = json.dumps({'baseline_attempt_id': aid})
            end['details_json'] = json.dumps({'baseline_attempt_id': aid})
            block.update(baseline_started_ns=start_ns, baseline_ended_ns=end_ns,
                accepted_baseline_attempt_id=aid, baseline_attempts=[dict(baseline_attempt_id=aid,
                    attempt_number=1, status='accepted', started_monotonic_ns=start_ns, ended_monotonic_ns=end_ns,
                    duration_seconds=30, start_sample_row_index=0 if block_index == 0 else 1,
                    end_sample_row_index_exclusive=1)])
            events.append(self.event('BASELINE_ACCEPTED', block, details_json=json.dumps({'baseline_attempt_id': aid})))
            for trial in block["trials"]:
                for kind in ("TRIAL_START", "TRIAL_END", "PROBE_ONSET", "RATING_SUBMITTED"):
                    end = kind != "TRIAL_START"
                    media = trial["planned_end_seconds" if end else "planned_start_seconds"] * 1000
                    events.append(self.event(kind, block, trial, attention_score=4 if kind == "RATING_SUBMITTED" else "",
                                             effort_score=5 if kind == "RATING_SUBMITTED" else "",
                                             planned_media_position_ms=media, media_position_ms=media, boundary_error_ms=0))
            events.append(self.event("QUIZ_START", block))
            for question in block["quiz"]["questions"]:
                events.append(self.event("QUESTION_ONSET", block, question_id=question["question_id"]))
                events.append(self.event("QUIZ_ANSWER_SUBMITTED", block, question_id=question["question_id"],
                                         response_option_id="A", correct_option_id=question["correct_option_id"],
                                         is_correct=question["correct_option_id"] == "A"))
            events += [self.event("QUIZ_END", block), self.event("BLOCK_END", block)]
            if block_index == 0:
                events += [self.event("REST_START"), self.event("REST_END")]
        events.append(self.event("SESSION_END"))
        if transform:
            events = transform(events)
        for event in events:
            self.recorder.submit("event", event)

    def read_rows(self, name):
        with (self.directory / name).open(encoding="utf-8", newline="") as source:
            return list(csv.DictReader(source))

    def test_complete_exact_three_files_full_plan_raw_counts_and_utf8(self):
        self.initialize()
        self.complete_rows()
        result = self.recorder.finish(self.terminal(), True)
        self.assertEqual(result["session_status"], "completed", result["termination_reason"])
        self.assertEqual({p.name for p in self.directory.iterdir()}, {"eeg_raw.csv", "labels.csv", "config.json"})
        raw = self.read_rows("eeg_raw.csv")
        self.assertEqual((raw[0]["channel_0_raw"], raw[0]["channel_1_raw"]), ("-8388608", "8388607"))
        self.assertEqual(raw[0]["channel_0_uv"], "")
        labels = self.read_rows("labels.csv")
        self.assertEqual(json.loads(labels[0]["details_json"])["message"], '保留中文，逗号,"引号"\n换行')
        self.assertEqual(result["summary"]["actual_rows"], 1)
        self.assertEqual(result["summary"]["event_rows"], len(labels))
        self.assertEqual(len([row for row in labels if row["event_type"] == "RATING_SUBMITTED"]), 20)
        self.assertEqual(len([row for row in labels if row["event_type"] == "QUIZ_ANSWER_SUBMITTED"]), 8)
        persisted = json.loads((self.directory / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["plan"], self.snapshot["plan"])
        self.assertEqual(persisted["plan_settings"], self.snapshot["plan_settings"])
        self.assertFalse(any("reaction" in field or field.endswith("_rt") for field in LABEL_FIELDS))
        self.assertEqual(self.failures, [])

    def test_both_groups_complete_both_rounds(self):
        for rnd in (1, 2):
            for subject in ("001", "002"):
                with self.subTest(round=rnd, subject=subject):
                    self.directory = self.directory.with_name(f"{subject}-{rnd}")
                    self.snapshot = self.planned_snapshot(subject, rnd)
                    self.initialize()
                    self.complete_rows()
                    result = self.recorder.finish(self.terminal(), True)
                    self.assertEqual(result["session_status"], "completed", result["termination_reason"])

    def test_small_pause_overshoot_resumes_at_actual_position(self):
        for block in self.snapshot["blocks"]:
            for trial in block["trials"]:
                trial["actual_start_position_ms"] += 200 if trial["segment_index"] > 1 else 0
                trial["actual_end_position_ms"] += 200 if trial["segment_index"] < 10 else 0
        self.initialize()
        def actual_positions(rows):
            trials = {trial["trial_id"]: trial for trial in self.snapshot["trials"]}
            for row in rows:
                if row["event_type"] == "TRIAL_START":
                    row["media_position_ms"] = trials[row["trial_id"]]["actual_start_position_ms"]
                elif row["event_type"] == "TRIAL_END":
                    row["media_position_ms"] = trials[row["trial_id"]]["actual_end_position_ms"]
                    row["boundary_error_ms"] = row["media_position_ms"] - row["planned_media_position_ms"]
            return rows
        self.complete_rows(actual_positions)
        result = self.recorder.finish(self.terminal(), True)
        self.assertEqual(result["session_status"], "completed", result["termination_reason"])

    def test_missing_required_events_never_claim_completion(self):
        for kind in ("PLAN_CONFIRMED", "SELECTION_CONFIRMED", "BASELINE_END", "BASELINE_ACCEPTED", "TRIAL_END", "PROBE_ONSET",
                     "RATING_SUBMITTED", "QUESTION_ONSET", "QUIZ_ANSWER_SUBMITTED", "REST_END"):
            with self.subTest(kind=kind):
                self.directory = self.directory.with_name(f"missing-{kind}")
                self.initialize()
                self.complete_rows(lambda rows: [row for row in rows if row["event_type"] != kind])
                result = self.recorder.finish(self.terminal(), True)
                self.assertEqual(result["session_status"], "save_failed")

    def test_baseline_acceptance_and_raw_attempt_corruption_are_rejected(self):
        for variant in ('unknown_accepted', 'unaccepted', 'wrong_raw_attempt', 'review_before_end'):
            with self.subTest(variant=variant):
                self.directory = self.directory.with_name('baseline-corrupt-' + variant)
                self.snapshot = self.planned_snapshot()
                self.initialize()
                self.complete_rows()
                self.recorder.barrier()
                block = self.snapshot['blocks'][0]
                if variant == 'unknown_accepted':
                    block['accepted_baseline_attempt_id'] = 'not-an-attempt'
                elif variant == 'unaccepted':
                    block['baseline_attempts'][0]['status'] = 'completed'
                else:
                    rows = self.read_rows('eeg_raw.csv')
                    rows[0].update(stage='baseline' if variant == 'wrong_raw_attempt' else 'baseline_review',
                        block_id=block['block_id'],
                        baseline_attempt_id='wrong' if variant == 'wrong_raw_attempt' else block['accepted_baseline_attempt_id'],
                        received_monotonic_ns='0')
                    with (self.directory/'eeg_raw.csv').open('w', encoding='utf-8', newline='') as handle:
                        writer = csv.DictWriter(handle, EEG_FIELDS)
                        writer.writeheader()
                        writer.writerows(rows)
                self.assertEqual(self.recorder.finish(self.terminal(), True)['session_status'], 'save_failed')

    def test_corrupt_scope_scores_answer_time_and_order_are_rejected(self):
        cases = [
            ("TRIAL_END", "trial_id", "unknown"), ("TRIAL_START", "video_id", "V99"),
            ("RATING_SUBMITTED", "attention_score", 0), ("RATING_SUBMITTED", "effort_score", 8),
            ("RATING_SUBMITTED", "attention_score", "1.0"), ("RATING_SUBMITTED", "effort_score", ""),
            ("QUIZ_ANSWER_SUBMITTED", "correct_option_id", "Z"),
            ("QUIZ_ANSWER_SUBMITTED", "response_option_id", "Z"),
            ("QUIZ_ANSWER_SUBMITTED", "is_correct", "unverified"),
            ("QUIZ_ANSWER_SUBMITTED", "trial_id", "t10"), ("BASELINE_END", "trial_id", "t1"),
            ("BASELINE_END", "event_monotonic_ns", 0), ("REST_END", "event_monotonic_ns", 0),
            ("TRIAL_START", "planned_media_position_ms", 1),
            ("TRIAL_START", "media_position_ms", 101),
            ("TRIAL_END", "boundary_error_ms", 1),
            ("TRIAL_END", "media_position_ms", "nan"),
            ("TRIAL_END", "planned_media_position_ms", ""),
        ]
        for index, (kind, field, value) in enumerate(cases):
            with self.subTest(kind=kind, field=field, value=value):
                self.directory = self.directory.with_name(f"corrupt-{index}")
                self.initialize()
                def mutate(rows):
                    next(row for row in rows if row["event_type"] == kind)[field] = value
                    return rows
                self.complete_rows(mutate)
                self.assertEqual(self.recorder.finish(self.terminal(), True)["session_status"], "save_failed")
        self.directory = self.directory.with_name("reordered-rating")
        self.initialize()
        def reorder(rows):
            end = next(i for i, row in enumerate(rows) if row["event_type"] == "TRIAL_END")
            rows[end], rows[end + 2] = rows[end + 2], rows[end]
            return rows
        self.complete_rows(reorder)
        self.assertEqual(self.recorder.finish(self.terminal(), True)["session_status"], "save_failed")

    def test_snapshot_identity_and_plan_cannot_relabel_recording(self):
        cases = [lambda s: s.update(round=3), lambda s: s.update(round=True), lambda s: s.update(schema_version="2.0"),
                 lambda s: s.update(experiment_protocol_id="legacy"), lambda s: s.update(day=1),
                 lambda s: s.update(subject_id="002"), lambda s: s.update(participant_name="另一个人"),
                 lambda s: s.update(sequence_group="B"), lambda s: s.update(plan_id="0" * 64),
                 lambda s: s["plan"][0]["quiz"]["questions"][0].update(prompt="changed"),
                 lambda s: s["plan_settings"].update(baseline_seconds=31),
                 lambda s: s["blocks"][0].update(baseline_completed=False),
                 lambda s: s["summary"].update(questionnaires_submitted=19),
                 lambda s: s["blocks"][0]["trials"][0].update(completed=False),
                 lambda s: s.update(trials=s["trials"][:10])]
        for index, mutate in enumerate(cases):
            with self.subTest(case=index):
                self.directory = self.directory.with_name(f"snapshot-{index}")
                self.initialize()
                self.complete_rows()
                terminal = self.terminal()
                mutate(terminal)
                self.assertEqual(self.recorder.finish(terminal, True)["session_status"], "save_failed")

    def test_identity_event_ids_adc_and_row_index_checked_even_when_aborted(self):
        cases = [("eeg", {"subject_id": "002"}), ("eeg", {"round": 2}),
                 ("eeg", {"sample_row_index": 9}), ("eeg", {"channel_0_raw": 8388608}),
                 ("event", {"sequence_group": "B"}), ("event", {"session_id": "other"}),
                 ("event", {"event_id": ""})]
        for index, (kind, extra) in enumerate(cases):
            self.directory = self.directory.with_name(f"identity-{index}")
            self.initialize()
            self.recorder.submit(kind, self.eeg(**extra) if kind == "eeg" else self.event("DIAGNOSTIC", **extra))
            self.assertEqual(self.recorder.finish(self.terminal("aborted"), False)["session_status"], "save_failed")
        self.directory = self.directory.with_name("duplicate-event")
        self.initialize()
        self.recorder.submit("event", self.event("DIAGNOSTIC", event_id="repeat"))
        self.recorder.submit("event", self.event("DIAGNOSTIC", event_id="repeat"))
        self.assertEqual(self.recorder.finish(self.terminal("aborted"), False)["session_status"], "save_failed")

    def test_aborted_short_recording_remains_valid_and_headers_are_exact(self):
        self.initialize()
        self.recorder.submit("eeg", self.eeg())
        self.recorder.submit("event", self.event("SESSION_START"))
        terminal = self.recorder.finish(self.terminal("aborted"), False)
        self.assertEqual(terminal["session_status"], "aborted")
        for name, fields in (("eeg_raw.csv", EEG_FIELDS), ("labels.csv", LABEL_FIELDS)):
            rows = self.read_rows(name)
            self.assertEqual(list(rows[0]), fields)
            with (self.directory / name).open("w", encoding="utf-8", newline="") as target:
                writer = csv.DictWriter(target, [field for field in fields if field != "round"], extrasaction="ignore")
                writer.writeheader()
                writer.writerows(rows)
            with self.assertRaisesRegex(OSError, "表头"):
                self.recorder.verify(terminal, False)
            with (self.directory / name).open("w", encoding="utf-8", newline="") as target:
                writer = csv.DictWriter(target, fields)
                writer.writeheader()
                writer.writerows(rows)

    def test_barrier_persists_rating_before_return(self):
        self.initialize()
        block = self.snapshot["blocks"][0]
        self.recorder.submit("event", self.event("RATING_SUBMITTED", block, block["trials"][0],
                                                attention_score=2, effort_score=5))
        self.recorder.barrier()
        rows = self.read_rows("labels.csv")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["attention_score"], rows[0]["effort_score"]), ("2", "5"))

    def test_queue_overflow_is_visible_and_never_silently_discards(self):
        recorder = Recorder(self.directory, copy.deepcopy(self.snapshot), self.on_error, max_items=1)
        recorder.submit("eeg", self.eeg())
        with self.assertRaises(OSError):
            recorder.submit("eeg", self.eeg(1))
        self.assertEqual(recorder.queue.qsize(), 1)
        self.assertTrue(self.failures)
        self.assertIn("队列已满", recorder.error)

    def test_aged_queue_marks_save_failed_even_if_bytes_eventually_write(self):
        self.initialize(max_age_seconds=.1)
        self.recorder.queue.put((time.monotonic() - 10, "eeg", self.eeg()))
        self.assertTrue(self.failed.wait(2))
        result = self.recorder.finish(self.terminal(), False)
        self.assertEqual(result["session_status"], "save_failed")
        self.assertIn("持续积压", result["termination_reason"])

    def test_short_writer_delay_does_not_discard_simulated_samples(self):
        self.initialize()
        self.recorder.queue.put((time.monotonic() - 3, "eeg", self.eeg()))
        self.recorder.barrier()
        self.assertEqual(len(self.read_rows("eeg_raw.csv")), 1)
        self.assertFalse(self.failed.is_set())
        result = self.recorder.finish(self.terminal("aborted"), False)
        self.assertEqual(result["session_status"], "aborted")

    def test_buffer_flush_avoids_disk_sync_until_requested(self):
        recorder = Recorder(self.directory, copy.deepcopy(self.snapshot), self.on_error)
        recorder._handles = [Mock(), Mock()]
        with patch("app.recorder.os.fsync") as sync:
            recorder._flush(sync=False)
            sync.assert_not_called()
            recorder._flush()
            self.assertEqual(sync.call_count, 2)

    def test_disk_exception_is_visible_and_does_not_claim_completion(self):
        self.initialize()
        self.recorder._ew.writerow = Mock(side_effect=OSError("simulated full disk"))
        self.recorder.submit("eeg", self.eeg())
        self.assertTrue(self.failed.wait(2))
        result = self.recorder.finish(self.terminal(), True)
        self.assertEqual(result["session_status"], "save_failed")
        self.assertIn("full disk", result["termination_reason"])
        self.assertEqual(result["summary"]["actual_rows"], 0)
        self.assertEqual(self.read_rows("eeg_raw.csv"), [])

    def test_existing_directory_is_never_overwritten(self):
        self.directory.mkdir(parents=True)
        marker = self.directory / "config.json"
        marker.write_text('{"preserve":true}', encoding="utf-8")
        recorder = Recorder(self.directory, self.snapshot, self.on_error)
        with self.assertRaises(FileExistsError):
            recorder.initialize()
        self.assertEqual(marker.read_text(encoding="utf-8"), '{"preserve":true}')

    def test_atomic_json_retries_transient_replace_lock_without_changing_status(self):
        path = self.root / 'atomic-config.json'
        old = dict(session_status='recording', preserve='previous committed config')
        interrupted = dict(session_status='interrupted', termination_reason='page heartbeat timeout')
        atomic_json(path, old)
        before = path.read_bytes()
        original_replace = os.replace
        attempts = []
        def temporarily_locked(source, target):
            attempts.append((source, target))
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(json.loads(Path(source).read_text(encoding='utf-8')), interrupted)
            if len(attempts) < 3:
                raise PermissionError(13, 'temporary Windows file lock')
            return original_replace(source, target)
        with patch('app.recorder.os.replace', side_effect=temporarily_locked), patch('app.recorder.time.sleep') as sleep:
            atomic_json(path, interrupted)
        self.assertEqual(len(attempts), 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [.05, .1])
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), interrupted)
        self.assertFalse(path.with_suffix('.json.tmp').exists())

    def test_atomic_json_permanent_permission_error_preserves_original_and_tmp(self):
        path = self.root / 'atomic-config.json'
        atomic_json(path, dict(session_status='recording', preserve='original'))
        before = path.read_bytes()
        interrupted = dict(session_status='interrupted', termination_reason='page heartbeat timeout')
        failure = PermissionError(13, 'persistent permission failure')
        with patch('app.recorder.os.replace', side_effect=failure) as replace, patch('app.recorder.time.sleep') as sleep:
            with self.assertRaises(PermissionError) as raised:
                atomic_json(path, interrupted)
        self.assertIs(raised.exception, failure)
        self.assertEqual(replace.call_count, 5)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [.05, .1, .2, .4])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(json.loads(path.with_suffix('.json.tmp').read_text(encoding='utf-8')), interrupted)

    def test_atomic_json_does_not_retry_unrelated_replace_errors(self):
        path = self.root / 'atomic-config.json'
        atomic_json(path, {'preserve': True})
        before = path.read_bytes()
        with patch('app.recorder.os.replace', side_effect=OSError(28, 'disk full')) as replace, patch('app.recorder.time.sleep') as sleep:
            with self.assertRaises(OSError):
                atomic_json(path, {'replacement': True})
        self.assertEqual(replace.call_count, 1)
        sleep.assert_not_called()
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(path.with_suffix('.json.tmp').exists())

    def test_orphan_recovery_only_new_protocol_and_raw_bytes_unchanged(self):
        self.initialize()
        self.recorder.submit("eeg", self.eeg())
        self.recorder.submit("event", self.event("SESSION_START"))
        self.recorder.finish(self.terminal("recording"), False)
        raw_before = (self.directory / "eeg_raw.csv").read_bytes()
        preserve = []
        for index, (protocol, schema, status, old_day) in enumerate([
                (EXPERIMENT_PROTOCOL_ID, DATA_SCHEMA_VERSION, "completed", False),
                (EXPERIMENT_PROTOCOL_ID, DATA_SCHEMA_VERSION, "aborted", False),
                (EXPERIMENT_PROTOCOL_ID, DATA_SCHEMA_VERSION, "save_failed", False),
                ("mindflow-interest-2round-2video-10segment-v1", "3.0", "recording", False),
                ("legacy", "2.0", "recording", False), ("legacy", "1.0", "recording", True)]):
            parent = self.root / "sub_legacy" / "day_01" / "round_01" if old_day else self.directory.parent
            directory = parent / f"existing-{index}"
            directory.mkdir(parents=True)
            snapshot = dict(experiment_protocol_id=protocol, schema_version=schema, session_status=status)
            atomic_json(directory / "config.json", snapshot)
            (directory / "eeg_raw.csv").write_bytes(b"legacy raw bytes")
            (directory / "labels.csv").write_bytes(b"legacy label bytes")
            preserve.extend((path, path.read_bytes()) for path in directory.iterdir())
        self.assertEqual(recover_sessions(self.root), [str(self.directory)])
        config = json.loads((self.directory / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(config["session_status"], "interrupted")
        self.assertEqual((self.directory / "eeg_raw.csv").read_bytes(), raw_before)
        for path, data in preserve:
            self.assertEqual(path.read_bytes(), data)
        event = self.read_rows("labels.csv")[-1]
        self.assertEqual(event["event_type"], "SESSION_INTERRUPTED")
        self.assertEqual(event["sequence_group"], "A")
        self.assertEqual(event["event_monotonic_ns"], "")
        self.assertTrue(json.loads(event["details_json"])["recovered_on_startup"])
        self.assertEqual(recover_sessions(self.root), [])


if __name__ == "__main__":
    unittest.main()
