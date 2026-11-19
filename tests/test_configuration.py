"""Selected-material and plan integrity tests; no real device or media required."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from app.configuration import (
    TOTAL_ROUNDS, TRIALS_PER_ROUND, DATA_SCHEMA_VERSION, QUESTIONS_PER_BLOCK, QUESTIONS_PER_ROUND, ConfigurationError,
    group_for, group_assignment, load_settings, media_catalog, plan_fingerprint,
    plan_for, public_plan, validate_manifest, validate_name, validate_subject, expected_video_count,
)
from experiment_fixture import make_experiment_root, movie, write_json


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.manifest = make_experiment_root(self.root)

    def edit(self, relative, mutate):
        path = self.root / relative
        value = json.loads(path.read_text(encoding="utf-8"))
        mutate(value)
        write_json(path, value)

    def plan(self, subject="001", round=1):
        return plan_for(self.root, round, subject_id=subject, high_video_id="V01", low_video_id="V02")

    def test_settings_scales_and_hardware_metadata(self):
        settings = load_settings(self.root)
        self.assertEqual((TOTAL_ROUNDS, TRIALS_PER_ROUND, DATA_SCHEMA_VERSION), (2, 20, "3.2"))
        self.assertEqual((QUESTIONS_PER_BLOCK, QUESTIONS_PER_ROUND), (4, 8))
        self.assertEqual((settings['questions_per_block'], settings['questions_per_round']), (4, 8))
        self.assertEqual(settings["baseline_seconds"], 30)
        self.assertEqual(settings["inter_video_rest_seconds"], 180)
        self.assertIn("睁眼", settings["baseline_instruction"])
        self.assertEqual(set(settings["questionnaires"]), {"attention", "effort"})
        for item in settings["questionnaires"].values():
            self.assertEqual([level["value"] for level in item["levels"]], list(range(1, 8)))
        self.assertEqual(settings["questionnaires"]["effort"]["levels"][6]["description"],
                         "需要并且实际投入了极大的脑力，持续进行高强度思考。")
        self.assertTrue(settings["uv_verified"])
        self.assertAlmostEqual(settings["uv_scale"], 0.288486 / 12)
        self.assertFalse(settings["channel_mapping"]["verified"])
        self.assertTrue(all(value is False for value in settings["validations"].values()))
        self.assertEqual(settings["commands"], ["b"])
        self.assertEqual(settings["signal_quality"]["algorithm_version"], "signal-quality-heuristic-v1")
        self.assertEqual(settings["signal_quality"]["window_seconds"], 5)
        self.assertEqual(settings["signal_quality"]["drift_window_seconds"], 30)
        self.assertEqual(settings["signal_quality"]["minimum_window_coverage_ratio"], .9)

    def test_signal_quality_configuration_validation(self):
        original = load_settings(self.root)
        for key, value in (("jump_uv", 0), ("drift_uv", float("nan")),
                           ("flat_range_uv", -1), ("flat_min_seconds", 6),
                           ("window_seconds", 31), ("minimum_observation_seconds", 6),
                           ("algorithm_version", "invented"), ("rms_ac_uv", True),
                           ("minimum_window_coverage_ratio", 0), ("minimum_window_coverage_ratio", 1.01)):
            settings = copy.deepcopy(original)
            settings["signal_quality"][key] = value
            write_json(self.root / "config/settings.json", settings)
            with self.subTest(key=key), self.assertRaisesRegex(ConfigurationError, "signal_quality"):
                load_settings(self.root)
        settings = copy.deepcopy(original)
        settings.pop("signal_quality")
        write_json(self.root / "config/settings.json", settings)
        with self.assertRaisesRegex(ConfigurationError, "signal_quality"):
            load_settings(self.root)

    def test_parity_leading_zeros_and_long_subjects(self):
        for subject, group in (("001", "A"), ("002", "B"), ("010", "B"), ("0", "B"),
                               ("9" * 64, "A"), ("1" * 63 + "2", "B")):
            self.assertEqual(group_for(subject), group)
            self.assertEqual(validate_subject(subject), subject)
        self.assertEqual(validate_subject(" 001 "), "001")
        self.assertNotEqual(validate_subject("001"), validate_subject("1"))

    def test_invalid_subject_and_name(self):
        for value in ("", "12a", "1.0", "-1", "+1", "１２", "../1", "1 2", "0" * 65, None, 1, True):
            with self.subTest(value=value), self.assertRaises(ConfigurationError):
                validate_subject(value)
        self.assertEqual(validate_name(" 张同学 "), "张同学")
        for value in ("", "  ", "\n", "a\nb", "a" * 101, 12):
            with self.subTest(value=value), self.assertRaises(ConfigurationError):
                validate_name(value)

    def test_four_sequences_variable_durations_and_nonuniform_segments(self):
        for subject, rnd, expected in (("001", 1, ["H", "L"]), ("001", 2, ["L", "H"]),
                                       ("002", 1, ["L", "H"]), ("002", 2, ["H", "L"])):
            plan = self.plan(subject, rnd)
            self.assertEqual([item["condition"] for item in plan], expected)
            self.assertEqual([item["block_order"] for item in plan], [1, 2])
            self.assertEqual({item["video"]["duration_seconds"] for item in plan}, {10.0, 12.0})
            for item in plan:
                self.assertEqual(len(item["segments"]), 10)
                self.assertEqual(item["segments"][0]["start_seconds"], 0)
                self.assertEqual(item["segments"][-1]["end_seconds"], item["video"]["duration_seconds"])
                self.assertEqual(len(item["quiz"]["questions"]), 4)
                self.assertEqual(item['quiz_count'], 4)
                self.assertEqual(len(item["video"]["sha256"]), 64)
                lengths = {round(s["end_seconds"] - s["start_seconds"], 3) for s in item["segments"]}
                self.assertGreater(len(lengths), 1)

    def test_pending_library_and_no_old_media_fallback(self):
        write_json(self.root / "config/video_manifest.json",
                   {"schema_version": "5.0", "library_version": "pending", "videos": []})
        self.assertEqual(validate_manifest(self.root), [])
        self.assertEqual(media_catalog(self.root), [])
        with self.assertRaisesRegex(ConfigurationError, "待配置"):
            self.plan()

    def test_h_l_distinct_but_no_cross_round_filter(self):
        with self.assertRaisesRegex(ConfigurationError, "不同"):
            plan_for(self.root, 1, subject_id="001", high_video_id="V01", low_video_id="V01")
        with self.assertRaisesRegex(ConfigurationError, "可用"):
            plan_for(self.root, 1, subject_id="001", high_video_id="unknown", low_video_id="V02")
        self.assertEqual({item["video"]["video_id"] for item in self.plan(round=2)}, {"V01", "V02"})

    def test_invalid_round_schema_and_pausepoints(self):
        for value in (0, 3, True, "1", None):
            with self.subTest(round=value), self.assertRaises(ConfigurationError):
                group_assignment("001", value)
        invalid = ([], [1] * 9, [1, 2, 3, 4, 5, 6, 7, 8, 10],
                   [0, 1, 2, 3, 4, 5, 6, 7, 8], [1, 2, 3, 4, 5, 6, 7, 9, 8],
                   [True, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 5, 6, 7, 8, float("nan")])
        for points in invalid:
            value = copy.deepcopy(self.manifest)
            value["videos"][0]["pause_seconds"] = points
            write_json(self.root / "config/video_manifest.json", value)
            with self.subTest(points=points), self.assertRaisesRegex(ConfigurationError, "暂停点"):
                validate_manifest(self.root)
        self.edit("config/video_manifest.json", lambda value: value.update(schema_version="4.0"))
        with self.assertRaisesRegex(ConfigurationError, "5.0"):
            validate_manifest(self.root)

    def test_path_boundaries_missing_file_duplicate_topics(self):
        for relative in ("../outside.mp4", "attention_video/01.mp4", "materials/../secret.mp4", "C:/x.mp4"):
            value = copy.deepcopy(self.manifest)
            value["videos"][0]["path"] = relative
            write_json(self.root / "config/video_manifest.json", value)
            with self.subTest(relative=relative), self.assertRaises(ConfigurationError):
                validate_manifest(self.root)
        for key, replacement in (("video_id", "v01"), ("path", "materials/V01/video.mp4")):
            value = copy.deepcopy(self.manifest)
            value["videos"][1][key] = replacement
            write_json(self.root / "config/video_manifest.json", value)
            with self.subTest(key=key), self.assertRaises(ConfigurationError):
                validate_manifest(self.root)
        write_json(self.root / "config/video_manifest.json", self.manifest)
        (self.root / "materials/V01/video.mp4").unlink()
        with self.assertRaisesRegex(ConfigurationError, "V01"):
            validate_manifest(self.root)

    def test_disabled_topic_and_public_payload_do_not_leak_quiz(self):
        self.assertNotIn("correct_option_id", json.dumps(media_catalog(self.root)))
        public = public_plan(self.plan())
        self.assertTrue(all('quiz' not in block for block in public))
        self.assertNotIn('correct_option_id', json.dumps(public))
        self.assertTrue(all(block['quiz_count'] == 4 for block in public))
        self.edit("config/video_manifest.json", lambda value: value["videos"][0].update(enabled=False))
        self.assertNotIn("V01", {item["video_id"] for item in media_catalog(self.root)})
        with self.assertRaises(ConfigurationError):
            self.plan()

    def test_quiz_count_answers_options_and_reference_validation(self):
        path = self.root / "config/quizzes/V01.json"
        original = json.loads(path.read_text(encoding="utf-8"))
        mutations = [
            lambda value: value["questions"].pop(),
            lambda value: value["questions"].append(dict(value["questions"][0], question_id="extra_fifth")),
            lambda value: value["questions"][0].update(correct_option_id="E"),
            lambda value: value["questions"][0]["options"].pop(),
            lambda value: value["questions"][0]["options"][1].update(id="A"),
            lambda value: value["questions"][0]["options"][1].update(text=value["questions"][0]["options"][0]["text"]),
            lambda value: value["questions"][1].update(question_id=value["questions"][0]["question_id"]),
            lambda value: value["questions"][0].update(answer_time_seconds=[0, 100]),
            lambda value: value["questions"][0].update(segment_indices=[11]),
            lambda value: value.update(video_id="V02"),
        ]
        for mutate in mutations:
            value = copy.deepcopy(original)
            mutate(value)
            write_json(path, value)
            with self.subTest(mutate=mutate), self.assertRaises(ConfigurationError):
                validate_manifest(self.root)

    def test_optional_metadata_stays_unknown_without_fabricating_content(self):
        self.edit('config/video_manifest.json', lambda value: value['videos'][0].pop('segment_summaries'))
        def remove_aux(value):
            for question in value['questions']:
                for key in ('explanation', 'answer_time_seconds', 'segment_indices'):
                    question.pop(key)
        self.edit('config/quizzes/V01.json', remove_aux)
        plan = self.plan()
        first = next(b for b in plan if b['video']['video_id'] == 'V01')
        self.assertEqual(first['video']['segment_summaries'], [None] * 10)
        self.assertEqual(first['video']['segment_summary_missing_indices'], list(range(1, 11)))
        self.assertTrue(all(segment['summary'] is None for segment in first['segments']))
        for question in first['quiz']['questions']:
            self.assertEqual(question['metadata_status'], 'partial')
            self.assertEqual(set(question['metadata_missing']), {'explanation', 'answer_time_seconds', 'segment_indices'})
            for key in question['metadata_missing']:
                self.assertIsNone(question[key])
        self.edit('config/quizzes/V01.json', lambda value: value['questions'][0].pop('correct_option_id'))
        with self.assertRaises(ConfigurationError):
            self.plan()

    def test_declared_material_target_accepts_six_and_rejects_invalid_counts(self):
        self.manifest = make_experiment_root(self.root, video_count=6)
        self.edit('config/video_manifest.json', lambda value: value.update(expected_video_count=6))
        self.assertEqual(expected_video_count(self.root), 6)
        self.assertEqual(len(validate_manifest(self.root)), 6)
        for invalid in (True, 1, 0, '6', 6.1):
            self.edit('config/video_manifest.json', lambda value: value.update(expected_video_count=invalid))
            with self.subTest(value=invalid), self.assertRaises(ConfigurationError):
                validate_manifest(self.root)

    def test_fingerprint_binds_identity_order_configuration_and_answer_changes(self):
        plan = self.plan()
        settings = load_settings(self.root)
        before = plan_fingerprint("001", 1, plan, "小明", settings)
        self.assertEqual(before, plan_fingerprint(" 001 ", 1, copy.deepcopy(plan), "小明", copy.deepcopy(settings)))
        for subject, rnd, name in (("001", 1, "小红"), ("001", 2, "小明"), ("002", 1, "小明")):
            self.assertNotEqual(before, plan_fingerprint(subject, rnd, plan, name, settings))
        altered = copy.deepcopy(plan)
        altered[0]["quiz"]["questions"][0]["correct_option_id"] = "B"
        self.assertNotEqual(before, plan_fingerprint("001", 1, altered, "小明", settings))
        changed_settings = copy.deepcopy(settings)
        changed_settings["questionnaires"]["attention"]["question"] += "changed"
        self.assertNotEqual(before, plan_fingerprint("001", 1, plan, "小明", changed_settings))
        self.edit("config/quizzes/V01.json", lambda value: value["questions"][0].update(correct_option_id="B"))
        after = plan_fingerprint("001", 1, self.plan(), "小明", settings)
        self.assertNotEqual(before, after)
        self.edit("config/video_manifest.json", lambda value: value["videos"][0]["pause_seconds"].__setitem__(0, .9))
        self.assertNotEqual(after, plan_fingerprint("001", 1, self.plan(), "小明", settings))
        media_before = plan_fingerprint("001", 1, self.plan())
        (self.root / "materials/V01/video.mp4").write_bytes(movie(10.1))
        self.assertNotEqual(media_before, plan_fingerprint("001", 1, self.plan()))

    def test_settings_reject_invalid_timing_hardware_and_incomplete_scales(self):
        original = load_settings(self.root)
        for key, value in (("baseline_seconds", 29), ("baseline_seconds", True),
                           ("inter_video_rest_seconds", 0), ("window_seconds", float("nan")),
                           ("sequence_trust_seconds", 2), ("quality_refresh_seconds", 2),
                           ("uv_verified", "false"), ("commands", ["bb"]), ("protocol", {}),
                           ("questionnaires", {})):
            settings = copy.deepcopy(original)
            settings[key] = value
            write_json(self.root / "config/settings.json", settings)
            with self.subTest(key=key), self.assertRaises(ConfigurationError):
                load_settings(self.root)
