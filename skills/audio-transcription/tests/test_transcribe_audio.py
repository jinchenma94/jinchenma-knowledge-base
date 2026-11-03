from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "transcribe_audio.py"
SPEC = importlib.util.spec_from_file_location("transcribe_audio", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MODULE)


class FakeResponse:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise MODULE.requests.HTTPError(str(self.status_code))

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, posts=None, gets=None):
        self.posts = list(posts or [])
        self.gets = list(gets or [])

    def post(self, *_args, **_kwargs):
        return self.posts.pop(0)

    def get(self, *_args, **_kwargs):
        return self.gets.pop(0)


class AudioTranscriptionTests(unittest.TestCase):
    def test_render_multi_namespaces_speakers(self):
        text = MODULE.render_transcript("multi", [{
            "chunk_id": "chunk-02", "speaker_id": "chunk-02/speaker-1",
            "begin_ms": 3723, "end_ms": 4100, "text": "你好",
        }])
        self.assertEqual(text, "Speaker chunk-02/speaker-1 00:00:03.723\n你好\n")

    def test_render_single_preserves_legacy_chunk_merge(self):
        text = MODULE.render_transcript("single", [
            {"text": "第一段"}, {"text": "第二段"},
        ])
        self.assertEqual(text, "第一段第二段\n")

    def test_detected_language_is_normalized(self):
        response = {"provider": "aliyun", "tasks": [{"transcription": {
            "transcripts": [{"language": "zh"}, {"language_code": "en"}],
        }}]}
        self.assertEqual(MODULE.detected_language(response), "en,zh")

    def test_aliyun_segments_apply_chunk_offset(self):
        tasks = [{"transcription": {"transcripts": [{"sentences": [{
            "begin_time": 100, "end_time": 900, "speaker_id": 2, "text": "第一句"
        }]}]}}]
        result = MODULE.aliyun_segments(tasks, [6_600_000])
        self.assertEqual(result[0]["speaker_id"], "chunk-01/speaker-2")
        self.assertEqual(result[0]["begin_ms"], 6_600_100)

    def test_siliconflow_requires_nonempty_text(self):
        session = FakeSession(posts=[FakeResponse({"text": ""})])
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "a.mp3"
            audio.write_bytes(b"audio")
            with self.assertRaises(MODULE.TranscriptionError) as raised:
                MODULE.transcribe_siliconflow([audio], "key", session)
        self.assertEqual(raised.exception.stage, "siliconflow-asr")

    def test_complete_bundle_has_four_verified_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp)
            result = MODULE.complete_bundle(bundle, {"mode": "single", "status": "prepared"}, [{
                "chunk_id": "chunk-01", "speaker_id": None, "begin_ms": None,
                "end_ms": None, "text": "正文",
            }], {"provider": "siliconflow", "responses": []})
            self.assertEqual(result["status"], "completed")
            for name in ("manifest.json", "transcript.txt", "segments.json", "provider-response.json"):
                self.assertTrue((bundle / name).is_file())
            self.assertEqual(result["artifacts"]["transcript"]["sha256"], MODULE.sha256_file(bundle / "transcript.txt"))

    def test_credentials_require_mode_600(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "credentials.json"
            path.write_text('{"siliconflow_api_key":"secret"}', encoding="utf-8")
            os.chmod(path, 0o644)
            with self.assertRaises(MODULE.TranscriptionError):
                MODULE.load_credentials(path)
            os.chmod(path, 0o600)
            self.assertEqual(MODULE.load_credentials(path)["siliconflow_api_key"], "secret")

    def test_resume_rejects_non_aliyun_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp)
            (bundle / "manifest.json").write_text(json.dumps({"provider": "siliconflow", "tasks": []}), encoding="utf-8")
            with self.assertRaises(MODULE.TranscriptionError) as raised:
                MODULE.resume_bundle(bundle, Path("unused"), 0, FakeSession())
            self.assertEqual(raised.exception.stage, "resume")

    def test_resume_accepts_verified_completed_siliconflow_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp)
            artifacts = {}
            for key, name, content in (
                ("transcript", "transcript.txt", b"text\n"),
                ("segments", "segments.json", b"[]\n"),
                ("provider_response", "provider-response.json", b"{}\n"),
            ):
                path = bundle / name
                path.write_bytes(content)
                artifacts[key] = {
                    "path": name,
                    "bytes": len(content),
                    "sha256": MODULE.sha256_file(path),
                }
            manifest = {
                "status": "completed",
                "provider": "siliconflow",
                "mode": "single",
                "tasks": [],
                "artifacts": artifacts,
            }
            (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            resumed, value = MODULE.resume_bundle(bundle, Path("unused"), 0, FakeSession())
            self.assertEqual(resumed, bundle.resolve())
            self.assertEqual(value["provider"], "siliconflow")


if __name__ == "__main__":
    unittest.main()
