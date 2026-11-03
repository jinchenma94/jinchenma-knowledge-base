from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "publish_external_asr_transcript.py"
SPEC = importlib.util.spec_from_file_location("publish_external_asr_transcript", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class PublishExternalAsrTranscriptTests(unittest.TestCase):
    def fixture(self, root: Path, *, include_metadata: bool = True) -> Path:
        bundle_dir = root / ".临时/飞书下载/meetings/abc"
        audit = bundle_dir / "external-asr"
        audit.mkdir(parents=True)
        transcript = "Speaker chunk-01/speaker-0 00:00:01.000\n你好\n".encode()
        (audit / "transcript.txt").write_bytes(transcript)
        (audit / "segments.json").write_text(json.dumps([{
            "chunk_id": "chunk-01",
            "speaker_id": "chunk-01/speaker-0",
            "begin_ms": 1000,
            "end_ms": 2000,
            "text": "你好",
        }]), encoding="utf-8")
        (audit / "provider-response.json").write_text("{}\n", encoding="utf-8")
        artifacts = {}
        for key, name in (
            ("transcript", "transcript.txt"),
            ("segments", "segments.json"),
            ("provider_response", "provider-response.json"),
        ):
            path = audit / name
            artifacts[key] = {
                "path": name,
                "bytes": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        (audit / "manifest.json").write_text(json.dumps({
            "status": "completed",
            "provider": "aliyun",
            "mode": "multi",
            "model": "paraformer-v2",
            "artifacts": artifacts,
        }), encoding="utf-8")
        bundle = {
            "minute_token": "abc",
            "entry_url": "https://example.feishu.cn/minutes/abc",
            "transcript": {
                "source_kind": "external_asr",
                "content_path": "external-asr/transcript.txt",
                "manifest_path": "external-asr/manifest.json",
                "sha256": hashlib.sha256(transcript).hexdigest(),
                "bytes": len(transcript),
                "provider": "aliyun",
                "model": "paraformer-v2",
            },
        }
        if include_metadata:
            bundle.update({
                "source_title": "soundcore Work",
                "recorded_start": "2026-08-16 19:54:00",
                "recorded_end": "2026-08-16 20:00:00",
                "duration": "6 分 0 秒",
                "queue_item_key": "minute:abc",
            })
        path = bundle_dir / "meeting-bundle.json"
        path.write_text(json.dumps(bundle), encoding="utf-8")
        return path

    def test_publishes_metadata_and_exact_transcript_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            bundle = self.fixture(root)
            output = "12-逐字稿/11-会议/20260816-测试-录音逐字稿.md"
            argv = [
                str(SCRIPT),
                "--vault-root", str(root),
                "--meeting-bundle", bundle.relative_to(root).as_posix(),
                "--output", output,
                "--title", "测试｜录音逐字稿",
                "--speaker", "chunk-01/speaker-0=演示主讲|用户本人",
            ]
            with mock.patch.object(sys, "argv", argv):
                self.assertEqual(MODULE.main(), 0)
            page = (root / output).read_bytes()
            marker = "## 完整逐字稿（原样）\n".encode()
            self.assertEqual(page.split(marker, 1)[1], (bundle.parent / "external-asr/transcript.txt").read_bytes())
            self.assertNotIn(b"category:", page)
            self.assertIn("## 来源校验元数据".encode(), page)
            self.assertIn(b'"source_kind": "external_asr"', page)
            self.assertIn("type: 逐字稿".encode(), page)
            self.assertIn("| 演示主讲 | 用户本人 |".encode(), page)
            self.assertNotIn("[[演示主讲]]".encode(), page)
            self.assertFalse((root / "60-人物关系/10-人物/演示主讲.md").exists())
            self.assertIn(b'recorded_start: "2026-08-16T19:54:00"', page)
            self.assertIn(b'recorded_end: "2026-08-16T20:00:00"', page)
            self.assertNotIn(b"queue_item_key", page)

    def test_missing_bundle_metadata_stops_publication(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            bundle = self.fixture(root, include_metadata=False)
            argv = [
                str(SCRIPT),
                "--vault-root", str(root),
                "--meeting-bundle", bundle.relative_to(root).as_posix(),
                "--output", "12-逐字稿/11-会议/out.md",
                "--title", "测试",
                "--speaker", "chunk-01/speaker-0=演示主讲|用户本人",
            ]
            with mock.patch.object(sys, "argv", argv), self.assertRaises(ValueError):
                MODULE.main()

    def test_tampered_segments_stop_publication(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            bundle = self.fixture(root)
            (bundle.parent / "external-asr/segments.json").write_text("[]\n", encoding="utf-8")
            argv = [
                str(SCRIPT),
                "--vault-root", str(root),
                "--meeting-bundle", bundle.relative_to(root).as_posix(),
                "--output", "12-逐字稿/11-会议/out.md",
                "--title", "测试",
                "--speaker", "chunk-01/speaker-0=演示主讲|用户本人",
            ]
            with mock.patch.object(sys, "argv", argv), self.assertRaises(ValueError):
                MODULE.main()


if __name__ == "__main__":
    unittest.main()
