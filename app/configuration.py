"""Validated experiment configuration and read-only metadata for the original media."""
from __future__ import annotations

import hashlib
import json
import math
import re
import struct
import uuid
from functools import lru_cache
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

from .signal_quality import ALGORITHM_VERSION as SIGNAL_QUALITY_VERSION


EXPERIMENT_PROTOCOL_ID = "mindflow-interest-2round-2video-10segment-4quiz-v1"
DATA_SCHEMA_VERSION = "3.2"
MANIFEST_SCHEMA_VERSION = "5.0"
BLOCKS_PER_ROUND = 2
TRIALS_PER_BLOCK = 10
TRIALS_PER_ROUND = BLOCKS_PER_ROUND * TRIALS_PER_BLOCK
QUESTIONS_PER_BLOCK = 4
QUESTIONS_PER_ROUND = BLOCKS_PER_ROUND * QUESTIONS_PER_BLOCK
TOTAL_ROUNDS = 2
GROUP_METHOD = "subject-number-parity-v1"


class ConfigurationError(ValueError):
    """An actionable project configuration or media validation failure."""


def _json(path: Path):
    try:
        with path.open("r", encoding="utf-8-sig") as source:
            return json.load(source)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"无法读取配置 {path}：{exc}") from exc


def _number(settings, key, minimum, maximum, *, integer=False):
    value = settings.get(key)
    types = (int,) if integer else (int, float)
    if isinstance(value, bool) or not isinstance(value, types) or not math.isfinite(value):
        raise ConfigurationError(f"settings.json：{key} 必须为{'整数' if integer else '有限数值'}")
    if not minimum <= value <= maximum:
        raise ConfigurationError(f"settings.json：{key} 必须在 {minimum}–{maximum} 之间")


def load_settings(root: Path) -> dict:
    settings = _json(Path(root) / "config" / "settings.json")
    if not isinstance(settings, dict):
        raise ConfigurationError("settings.json 顶层必须为对象")
    if settings.get("schema_version") != "1.0":
        raise ConfigurationError("settings.json：schema_version 必须为 1.0")
    if not isinstance(settings.get("software_version"), str) or not settings["software_version"].strip():
        raise ConfigurationError("settings.json：缺少 software_version")
    _number(settings, "baseline_seconds", 30, 30, integer=True)
    _number(settings, "inter_video_rest_seconds", 180, 180, integer=True)
    if "max_boundary_error_seconds" in settings:
        _number(settings, "max_boundary_error_seconds", 0.01, 5)
    for key, minimum, maximum, integer in (
        ("nominal_sample_rate", 1, 10000, True),
        ("window_seconds", 0.1, 120, False),
        ("data_timeout_seconds", 0.1, 60, False),
        ("sequence_max_delta", 1, 127, True),
        ("sequence_trust_seconds", 0.001, 60, False),
        ("saturation_ratio", 0.01, 1, False),
        ("page_heartbeat_seconds", 1, 120, False),
        ("video_timeout_seconds", 1, 120, False),
        ("queue_max_items", 250, 1000000, True),
        ("queue_max_age_seconds", 0.1, 60, False),
        ("uv_scale", 0.000000001, 1000000, False),
    ):
        _number(settings, key, minimum, maximum, integer=integer)
    settings.setdefault("data_interrupt_seconds", settings["data_timeout_seconds"])
    _number(settings, "data_interrupt_seconds", settings["data_timeout_seconds"], 60)
    if settings["sequence_trust_seconds"] >= 256 / settings["nominal_sample_rate"]:
        raise ConfigurationError("sequence_trust_seconds 必须短于名义采样率下的 8 位序号回绕周期")
    for key in ("baseline_instruction", "target_name"):
        if not isinstance(settings.get(key), str) or not settings[key].strip():
            raise ConfigurationError(f"settings.json：{key} 必须为非空字符串")
    for key in ("service_uuid", "notify_uuid", "write_uuid"):
        try:
            uuid.UUID(settings[key])
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ConfigurationError(f"settings.json：{key} 不是有效 UUID") from exc
    if type(settings.get("uv_verified")) is not bool:
        raise ConfigurationError("settings.json：uv_verified 必须为 true/false")
    signal = settings.get("signal_quality")
    if not isinstance(signal, dict) or signal.get("algorithm_version") != SIGNAL_QUALITY_VERSION:
        raise ConfigurationError("settings.json：signal_quality 必须声明当前噪声提示算法版本")
    for key, minimum, maximum in (
        ("window_seconds", 1, 30), ("drift_window_seconds", 5, 30),
        ("minimum_observation_seconds", 1, 30), ("minimum_window_coverage_ratio", .5, 1),
        ("jump_uv", .001, 1000000),
        ("drift_uv", .001, 1000000), ("flat_range_uv", 0, 1000),
        ("flat_min_seconds", .1, 30), ("rms_ac_uv", .001, 1000000),
    ):
        try:
            _number(signal, key, minimum, maximum)
        except ConfigurationError as exc:
            raise ConfigurationError(f"signal_quality.{key} 无效：{exc}") from exc
    if (signal["minimum_observation_seconds"] > signal["window_seconds"]
            or signal["window_seconds"] > signal["drift_window_seconds"]
            or signal["flat_min_seconds"] > signal["window_seconds"]):
        raise ConfigurationError("signal_quality 观察/平直窗口不得超过统计窗口，统计窗口不得超过漂移窗口")
    mapping = settings.get("channel_mapping")
    if not isinstance(mapping, dict) or type(mapping.get("verified")) is not bool:
        raise ConfigurationError("settings.json：channel_mapping 缺少布尔 verified")
    if any(key not in mapping or mapping[key] not in (None, "left", "right") for key in ("channel_0", "channel_1")):
        raise ConfigurationError("channel_mapping 通道值只能为 left、right 或 null")
    if mapping["verified"] and {mapping.get("channel_0"), mapping.get("channel_1")} != {"left", "right"}:
        raise ConfigurationError("已验证的 channel_mapping 必须恰好包含一个 left 和一个 right")
    validations = settings.get("validations")
    if not isinstance(validations, dict):
        raise ConfigurationError("settings.json：缺少 validations 对象")
    for key in ("commands_verified", "sample_rate_verified", "saturation_verified"):
        if type(validations.get(key)) is not bool:
            raise ConfigurationError(f"validations.{key} 必须为 true/false")
    commands = settings.get("commands")
    if not isinstance(commands, list) or not commands or any(command not in ("S", "b", "R", "I") for command in commands):
        raise ConfigurationError("commands 必须为非空命令列表；支持参考脚本的 S、b、R、I，保留大小写")
    questionnaires = settings.get("questionnaires")
    if not isinstance(questionnaires, dict):
        raise ConfigurationError("settings.json：缺少 questionnaires 对象")
    for name in ("attention", "effort"):
        item = questionnaires.get(name)
        if not isinstance(item, dict) or not isinstance(item.get("question"), str) or not item["question"].strip():
            raise ConfigurationError(f"questionnaires.{name} 缺少题干")
        levels = item.get("levels")
        if not isinstance(levels, list) or len(levels) != 7:
            raise ConfigurationError(f"questionnaires.{name} 必须包含完整7档说明")
        for index, level in enumerate(levels, 1):
            if (not isinstance(level, dict) or type(level.get("value")) is not int
                    or level["value"] != index or any(not isinstance(level.get(key), str)
                    or not level[key].strip() for key in ("label", "description"))):
                raise ConfigurationError(f"questionnaires.{name} 第{index}档无效")
    _number(settings, "adc_bits", 24, 24, integer=True)
    _number(settings, "candidate_adc_gain", 0.001, 1000000)
    _number(settings, "quality_refresh_seconds", 1, 1)
    if settings.get("uv_unit") != "uV":
        raise ConfigurationError("settings.json：当前换算输出字段仅支持 uv_unit=uV")
    expected_protocol = {"frame_bytes": 33, "header_hex": "A0", "tail_high_nibble_hex": "C0",
                         "sequence_offset": 1, "sequence_bits": 8, "raw_offsets": [[2, 5], [5, 8]],
                         "endianness": "big", "signed": True, "crc_verified": False}
    protocol = settings.get("protocol")
    if not isinstance(protocol, dict) or any(
        type(protocol.get(key)) is not type(value) or protocol[key] != value
        for key, value in expected_protocol.items()
    ):
        raise ConfigurationError("protocol 与当前 33 字节双通道解析器不匹配；不能只改配置宣称新协议或 CRC 验证")
    algorithms = settings.get("algorithm_versions")
    if not isinstance(algorithms, dict) or algorithms.get("saturation") != "raw-adc-threshold-v1" or algorithms.get("packet_loss") != "seq8-conservative-window-v1":
        raise ConfigurationError("algorithm_versions 必须与当前实现 raw-adc-threshold-v1 / seq8-conservative-window-v1 一致")
    for key, expected in (("questions_per_block", QUESTIONS_PER_BLOCK), ("questions_per_round", QUESTIONS_PER_ROUND)):
        if key in settings and (type(settings[key]) is not int or settings[key] != expected):
            raise ConfigurationError(f"settings.json：{key} 必须为当前协议的 {expected}")
        settings[key] = expected
    return settings



def validate_subject(subject_id: str) -> str:
    """Keep IDs as strings: 001 and 1 remain distinct, both are odd."""
    if not isinstance(subject_id, str):
        raise ConfigurationError("被试编号必须为数字字符串")
    subject_id = subject_id.strip()
    if not re.fullmatch(r"[0-9]{1,64}", subject_id):
        raise ConfigurationError("被试编号必须为1–64位数字，不能含字母、小数或符号")
    return subject_id


def validate_name(name: str) -> str:
    if not isinstance(name, str):
        raise ConfigurationError("请填写被试姓名")
    name = name.strip()
    if not 1 <= len(name) <= 100 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ConfigurationError("姓名必须为1–100个可显示字符")
    return name


def group_for(subject_id: str) -> str:
    return "A" if validate_subject(subject_id)[-1] in "13579" else "B"


def assignment_for(subject_id: str) -> dict:
    return {"method": GROUP_METHOD, "sequence_group": group_for(subject_id)}


def _round(round):
    if type(round) is not int or round not in (1, 2):
        raise ConfigurationError("round 必须为整数1或2")


def group_assignment(subject_id: str, round: int) -> dict:
    subject = validate_subject(subject_id)
    _round(round)
    group = group_for(subject)
    first = "H" if (group == "A") == (round == 1) else "L"
    return {"method": GROUP_METHOD, "sequence_group": group, "first_condition": first,
            "conditions": [first, "L" if first == "H" else "H"]}


def randomization_for(subject_id: str, round: int) -> dict:
    """Compatibility name; this protocol uses deterministic parity, not randomness."""
    return group_assignment(subject_id, round)


def _relative_file(root: Path, relative: str, directory: str, suffix: str) -> Path:
    if not isinstance(relative, str) or not relative.strip():
        raise ConfigurationError("素材路径必须为非空项目相对路径")
    relative = relative.replace("\\", "/")
    parts = Path(relative).parts
    if (Path(relative).is_absolute() or ":" in relative or ".." in parts
            or not relative.startswith(directory.rstrip("/") + "/")):
        raise ConfigurationError(f"素材路径超出指定目录：{relative}")
    root = root.resolve()
    allowed = (root / directory).resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(allowed) or not path.is_relative_to(root) or path.suffix.lower() != suffix:
        raise ConfigurationError(f"素材路径超出指定目录或文件类型不支持：{relative}")
    if not path.is_file():
        raise ConfigurationError(f"素材文件不存在：{relative}")
    if path.stat().st_size == 0:
        raise ConfigurationError(f"素材文件为空：{relative}")
    return path


def _media_path(root: Path, relative: str) -> Path:
    return _relative_file(root, relative, "materials", ".mp4")


def _text(value, label, *, maximum=20000):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ConfigurationError(f"{label} 必须为非空文字")
    return value.strip()


def _identifier(value, label):
    value = _text(value, label, maximum=100)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ConfigurationError(f"{label} 仅支持字母、数字、下划线和短横线")
    return value


def load_quiz(root: Path, relative: str, video_id: str, duration: float) -> dict:
    path = _relative_file(root, relative, "config/quizzes", ".json")
    try:
        raw_bytes = path.read_bytes()
        raw = json.loads(raw_bytes.decode("utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"无法读取题库 {relative}：{exc}") from exc
    if not isinstance(raw, dict) or raw.get("schema_version") != "1.0" or raw.get("video_id") != video_id:
        raise ConfigurationError(f"{video_id} 题库schema或视频编号不匹配")
    version = _text(raw.get("quiz_version"), f"{video_id} quiz_version")
    questions = raw.get("questions")
    if not isinstance(questions, list) or len(questions) != QUESTIONS_PER_BLOCK:
        raise ConfigurationError(f"{video_id} 必须恰好包含{QUESTIONS_PER_BLOCK}道四选一题")
    result, seen = [], set()
    for item in questions:
        if not isinstance(item, dict):
            raise ConfigurationError(f"{video_id} 题目必须为对象")
        question_id = _identifier(item.get("question_id"), "question_id")
        if question_id in seen:
            raise ConfigurationError(f"{video_id} 重复题目编号：{question_id}")
        seen.add(question_id)
        options = item.get("options")
        if not isinstance(options, list) or len(options) != 4:
            raise ConfigurationError(f"{question_id} 必须有4个选项")
        clean_options = []
        for option in options:
            if not isinstance(option, dict):
                raise ConfigurationError(f"{question_id} 选项必须为对象")
            clean_options.append({"id": _identifier(option.get("id"), "选项ID"),
                                  "text": _text(option.get("text"), "选项文字")})
        option_ids = [option["id"] for option in clean_options]
        if len(set(option_ids)) != 4 or len({option["text"] for option in clean_options}) != 4:
            raise ConfigurationError(f"{question_id} 选项ID和文字必须各不相同")
        correct = item.get("correct_option_id")
        if not isinstance(correct, str) or correct not in option_ids:
            raise ConfigurationError(f"{question_id} 正确答案必须是唯一有效选项ID")
        reference = item.get("answer_time_seconds")
        if reference is not None and (not isinstance(reference, list) or len(reference) != 2
                or any(type(n) not in (int, float) or not math.isfinite(n) for n in reference)
                or not 0 <= reference[0] < reference[1] <= duration + .001):
            raise ConfigurationError(f"{question_id} 答案依据时间必须在本视频内")
        segments = item.get("segment_indices")
        if segments is not None and (not isinstance(segments, list) or not segments
                or any(type(n) is not int or not 1 <= n <= 10 for n in segments)
                or len(set(segments)) != len(segments)):
            raise ConfigurationError(f"{question_id} 关联片段必须为1–10且不能重复")
        explanation = item.get("explanation")
        if explanation is not None:
            explanation = _text(explanation, "答案解析")
        missing = [key for key, value in (("explanation", explanation),
            ("answer_time_seconds", reference), ("segment_indices", segments)) if value is None]
        result.append({"question_id": question_id, "prompt": _text(item.get("prompt"), "题干"),
                       "options": clean_options, "correct_option_id": correct,
                       "explanation": explanation, "answer_time_seconds": reference,
                       "segment_indices": segments, "metadata_missing": missing,
                       "metadata_status": "partial" if missing else "complete"})
    return {"schema_version": "1.0", "video_id": video_id, "quiz_version": version,
            "path": relative, "sha256": hashlib.sha256(raw_bytes).hexdigest(), "questions": result}


def _expected_video_count(manifest: dict) -> int | None:
    value = manifest.get("expected_video_count")
    if value is not None and (type(value) is not int or not 2 <= value <= 1000):
        raise ConfigurationError("expected_video_count必须是2–1000的整数或null")
    return value


def expected_video_count(root: Path) -> int | None:
    manifest = _json(Path(root) / "config/video_manifest.json")
    if not isinstance(manifest, dict):
        raise ConfigurationError("video_manifest.json顶层必须为对象")
    return _expected_video_count(manifest)


def validate_manifest(root: Path) -> list[dict]:
    """Read and validate the enabled library; an empty library is a pending setup."""
    root = Path(root)
    manifest = _json(root / "config/video_manifest.json")
    if not isinstance(manifest, dict) or manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise ConfigurationError("video_manifest.json 必须为schema_version=5.0的视频库")
    library_version = _text(manifest.get("library_version"), "library_version")
    _expected_video_count(manifest)
    entries = manifest.get("videos")
    if not isinstance(entries, list):
        raise ConfigurationError("video_manifest.json 的videos必须为数组")
    result, seen, seen_paths = [], set(), set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ConfigurationError("视频条目必须为对象")
        video_id = _identifier(entry.get("video_id"), "video_id")
        if video_id.casefold() in seen:
            raise ConfigurationError(f"视频编号重复：{video_id}")
        seen.add(video_id.casefold())
        enabled = entry.get("enabled", True)
        if type(enabled) is not bool:
            raise ConfigurationError(f"{video_id} enabled必须为布尔值")
        if not enabled:
            continue
        relative = _text(entry.get("path"), f"{video_id} path").replace("\\", "/")
        path = _media_path(root, relative)
        if str(path).casefold() in seen_paths:
            raise ConfigurationError(f"不同主题不能指向同一个视频文件：{relative}")
        seen_paths.add(str(path).casefold())
        video = {key: _text(entry.get(key), f"{video_id} {key}") for key in
                 ("title", "discipline", "description", "content_version", "segmentation_version")}
        video.update(video_id=video_id, path=relative, filename=path.name,
                     url="/media/" + quote(relative), library_version=library_version)
        for key in ("source_url", "source_note", "contributor", "reviewer", "review_status"):
            value = entry.get(key, "")
            if not isinstance(value, str):
                raise ConfigurationError(f"{video_id} {key}必须为文字")
            video[key] = value
        video = _video_metadata(root, video, with_hash=False)
        duration = video["duration_seconds"]
        pauses = entry.get("pause_seconds")
        if (not isinstance(pauses, list) or len(pauses) != 9
                or any(type(n) not in (int, float) or not math.isfinite(n) for n in pauses)
                or not all(a < b for a, b in zip([0] + pauses, pauses + [duration]))):
            raise ConfigurationError(f"{video_id} 必须有9个严格递增且位于视频内部的自然暂停点")
        summaries = entry.get("segment_summaries")
        if summaries is None:
            summaries = [None] * TRIALS_PER_BLOCK
        if not isinstance(summaries, list) or len(summaries) != TRIALS_PER_BLOCK:
            raise ConfigurationError(f"{video_id} 内容概述如提供必须有10段，可用null表示缺失")
        summaries = [None if value is None else _text(value, f"{video_id} 片段概述") for value in summaries]
        boundaries = [0.0, *map(float, pauses), duration]
        video["pause_seconds"] = list(map(float, pauses))
        video["segment_summaries"] = summaries
        video["segment_summary_missing_indices"] = [i + 1 for i, summary in enumerate(summaries) if summary is None]
        video["metadata_missing"] = ["segment_summaries"] if video["segment_summary_missing_indices"] else []
        video["segments"] = [{"segment_index": i + 1, "start_seconds": boundaries[i],
                              "end_seconds": boundaries[i + 1], "summary": summaries[i]} for i in range(10)]
        video["quiz"] = load_quiz(root, entry.get("quiz_path"), video_id, duration)
        result.append(video)
    return result

def _atoms(source: BinaryIO, start: int, end: int):
    position = start
    while position < end:
        if end - position < 8:
            raise ConfigurationError("MP4 box 尾部不完整")
        source.seek(position)
        raw = source.read(8)
        if len(raw) != 8:
            raise ConfigurationError("MP4 box 头不完整")
        length, kind = struct.unpack(">I4s", raw)
        header = 8
        if length == 1:
            extra = source.read(8)
            if len(extra) != 8:
                raise ConfigurationError("MP4 扩展 box 头不完整")
            length = struct.unpack(">Q", extra)[0]
            header = 16
        elif length == 0:
            length = end - position
        if length < header or position + length > end:
            raise ConfigurationError("MP4 box 长度无效")
        yield kind, position + header, position + length
        position += length


@lru_cache(maxsize=64)
def _metadata_cached(path_string: str, size: int, mtime_ns: int, ctime_ns: int) -> tuple:
    path = Path(path_string)
    duration = None
    codecs = set()

    def inspect(source, start, end, depth=0):
        nonlocal duration
        if depth > 8:
            raise ConfigurationError("MP4 嵌套层级异常")
        for kind, payload, stop in _atoms(source, start, end):
            if kind == b"mvhd":
                source.seek(payload)
                raw = source.read(min(stop - payload, 40))
                if len(raw) < 20:
                    raise ConfigurationError("MP4 mvhd 不完整")
                if raw[0] == 0:
                    timescale, units = struct.unpack(">II", raw[12:20])
                    invalid_units = 0xffffffff
                elif raw[0] == 1 and len(raw) >= 32:
                    timescale, units = struct.unpack(">IQ", raw[20:32])
                    invalid_units = 0xffffffffffffffff
                else:
                    raise ConfigurationError("MP4 mvhd 版本不支持")
                if timescale and units and units != invalid_units:
                    duration = units / timescale
            elif kind in (b"moov", b"trak", b"mdia", b"minf", b"stbl"):
                inspect(source, payload, stop, depth + 1)
            elif kind == b"stsd":
                if stop - payload < 8:
                    raise ConfigurationError("MP4 stsd 不完整")
                for codec, _, _ in _atoms(source, payload + 8, stop):
                    codecs.add(codec.decode("ascii", errors="replace"))

    try:
        with path.open("rb") as source:
            inspect(source, 0, size)
    except OSError as exc:
        raise ConfigurationError(f"无法读取视频元数据 {path}：{exc}") from exc
    if duration is None or not math.isfinite(duration) or duration <= 0:
        raise ConfigurationError(f"无法读取有效 MP4 播放时长：{path}")
    return round(duration, 6), tuple(sorted(codecs))


@lru_cache(maxsize=64)
def _sha256_cached(path_string: str, size: int, mtime_ns: int, ctime_ns: int) -> str:
    digest = hashlib.sha256()
    try:
        with Path(path_string).open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise ConfigurationError(f"无法计算视频 SHA-256 {path_string}：{exc}") from exc
    return digest.hexdigest()


def _video_metadata(root: Path, video: dict, *, with_hash: bool) -> dict:
    path = _media_path(root, video["path"])
    stat = path.stat()
    identity = (str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    duration, codecs = _metadata_cached(*identity)
    result = dict(video, duration_seconds=duration, codecs=list(codecs), size_bytes=stat.st_size,
                  mtime_ns=stat.st_mtime_ns, ctime_ns=stat.st_ctime_ns)
    if with_hash:
        result["sha256"] = _sha256_cached(*identity)
    after = path.stat()
    if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != identity[1:]:
        raise ConfigurationError(f"预检时视频文件发生变化，请重新预检：{path}")
    return result



def plan_fingerprint(subject_id: str, round: int, plan: list[dict],
                     participant_name: str = "", settings: dict | None = None) -> str:
    """Freeze identity, selected assets, segmentation, quiz and execution settings."""
    subject = validate_subject(subject_id)
    _round(round)
    payload = {"experiment_protocol_id": EXPERIMENT_PROTOCOL_ID, "subject_id": subject,
               "participant_name": participant_name, "round": round,
               "group_assignment": group_assignment(subject, round), "plan": plan,
               "settings": settings or {}}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def plan_for(root: Path, round: int, *, subject_id: str,
             high_video_id: str = None, low_video_id: str = None,
             acquisition_mode: str = "round", makeup_video_id: str = None,
             makeup_condition: str = None) -> list[dict]:
    _round(round)
    assignment = group_assignment(subject_id, round)
    if acquisition_mode not in ("round", "single_video_makeup"):
        raise ConfigurationError("采集类型无效")
    single = acquisition_mode == "single_video_makeup"
    if single and (makeup_condition not in ("H", "L") or not isinstance(makeup_video_id, str)):
        raise ConfigurationError("请选择补做视频和高/低兴趣度")
    if not single and (not isinstance(high_video_id, str) or not isinstance(low_video_id, str) or high_video_id == low_video_id):
        raise ConfigurationError("请选择两个不同的视频，分别作为H和L")
    videos = {video["video_id"]: video for video in validate_manifest(root)}
    if not videos:
        raise ConfigurationError(f"正式素材待配置，请提供视频、9个暂停点和{QUESTIONS_PER_BLOCK}道课后题")
    selected = {makeup_condition: makeup_video_id} if single else {"H": high_video_id, "L": low_video_id}
    if any(value not in videos for value in selected.values()):
        raise ConfigurationError("所选视频不在当前可用视频库中")
    result = []
    conditions = [makeup_condition] if single else assignment["conditions"]
    for order, condition in enumerate(conditions, 1):
        validated = videos[selected[condition]]
        video = _video_metadata(Path(root), validated, with_hash=True)
        if any(video[key] != validated[key] for key in
               ("size_bytes", "mtime_ns", "ctime_ns", "duration_seconds", "codecs")):
            raise ConfigurationError(f"预检时视频文件发生变化，请重新预检：{video['path']}")
        segments, quiz = video.pop("segments"), video.pop("quiz")
        result.append({"block_order": order, "condition": condition, "video": video, "quiz_count": QUESTIONS_PER_BLOCK,
                       "segments": segments, "quiz": quiz})
    return result


def media_catalog(root: Path) -> list[dict]:
    """Public topic catalog. Never include answer keys or explanations in state."""
    allowed = ("video_id", "title", "discipline", "description", "path", "filename", "url",
               "duration_seconds", "size_bytes", "mtime_ns", "ctime_ns", "codecs",
               "content_version", "segmentation_version", "library_version")
    return [{key: video[key] for key in allowed} for video in validate_manifest(root)]


def public_plan(plan: list[dict]) -> list[dict]:
    """Plan preview exposes segment boundaries, never question answers."""
    return [{key: value for key, value in block.items() if key != "quiz"} for block in plan]
