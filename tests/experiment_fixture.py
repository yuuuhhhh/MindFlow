"""Small metadata-only media fixtures; not playable or formal experiment data."""
from __future__ import annotations

import json
from pathlib import Path
import struct

PROJECT = Path(__file__).resolve().parents[1]


def atom(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def movie(seconds: float = 10.0, codec: bytes = b"avc1") -> bytes:
    header = bytes(12) + struct.pack(">II", 1000, round(seconds * 1000))
    sample = atom(b"stsd", bytes(4) + struct.pack(">I", 1) + atom(codec, bytes(20)))
    track = atom(b"trak", atom(b"mdia", atom(b"minf", atom(b"stbl", sample))))
    return atom(b"ftyp", b"isom" + bytes(4)) + atom(b"moov", atom(b"mvhd", header) + track)


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def make_experiment_root(root: Path, video_count: int = 8) -> dict:
    root = Path(root)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "web").mkdir(parents=True, exist_ok=True)
    (root / "web/index.html").write_text("<html>MindFlow test fixture</html>", encoding="utf-8")
    settings = json.loads((PROJECT / "config/settings.json").read_text(encoding="utf-8-sig"))
    write_json(root / "config/settings.json", settings)
    manifest = {"schema_version": "5.0", "library_version": "test-library-v1", "videos": []}
    for index in range(1, video_count + 1):
        video_id = f"V{index:02d}"
        duration = 10.0 + (index - 1) * 2.0
        path = root / "materials" / video_id / "video.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(movie(duration))
        fractions = [.08, .19, .28, .40, .48, .60, .69, .80, .90]
        pauses = [round(duration * fraction, 3) for fraction in fractions]
        questions = []
        for question in range(1, 5):
            questions.append({
                "question_id": f"{video_id}_Q{question}",
                "prompt": f"Fixture {video_id} question {question}?",
                "options": [{"id": key, "text": f"Option {key} for {question}"} for key in "ABCD"],
                "correct_option_id": "ABACD"[question - 1],
                "explanation": f"Private answer explanation {video_id} {question}",
                "answer_time_seconds": [0, pauses[0]],
                "segment_indices": [1],
            })
        quiz_path = f"config/quizzes/{video_id}.json"
        write_json(root / quiz_path, {
            "schema_version": "1.0", "video_id": video_id,
            "quiz_version": "fixture-quiz-v1", "questions": questions,
        })
        manifest["videos"].append({
            "video_id": video_id, "title": f"Test topic {index}",
            "discipline": "Test", "description": f"Description for test topic {index}.",
            "content_version": "fixture-content-v1", "segmentation_version": "fixture-segments-v1",
            "path": f"materials/{video_id}/video.mp4",
            "pause_seconds": pauses,
            "segment_summaries": [f"Segment {segment}" for segment in range(1, 11)],
            "quiz_path": quiz_path, "enabled": True,
        })
    write_json(root / "config/video_manifest.json", manifest)
    return manifest


class FakeClock:
    def __init__(self):
        self.ns = 1_000_000_000_000

    def __call__(self):
        return self.ns

    def advance(self, seconds: float):
        self.ns += round(seconds * 1e9)
