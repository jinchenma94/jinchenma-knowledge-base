from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "stage_browser_recording.py"
SPEC = importlib.util.spec_from_file_location("stage_browser_recording", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class StageBrowserRecordingTests(unittest.TestCase):
    def fixture(self, root: Path, *, provider: str | None = None, mode: str | None = None) -> Path:
        MODULE.AGENT_ROOT = root
        queue = root / MODULE.DEFAULT_QUEUE
        queue.parent.mkdir(parents=True)
        item = {
            "item_key": "minute:abc",
            "minute_token": "abc",
            "doc_token": None,
            "title": "soundcore Work",
            "source_url": "https://example.feishu.cn/minutes/abc",
            "source_state": "minutes_only",
            "transcript_strategy": "browser_recording_asr",
            "status": "pending",
        }
        if provider:
            item["transcription_provider"] = provider
        if mode:
            item["transcription_mode"] = mode
        queue.write_text(json.dumps({
            "schema_version": 2,
            "search": {"complete": True},
            "items": [item],
        }), encoding="utf-8")
        return queue

    def test_valid_download_is_moved_and_waits_for_provider(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            queue = self.fixture(root)
            download = root / "browser-download.ogg"
            download.write_bytes(b"valid audio fixture")
            with mock.patch.object(MODULE, "probe", return_value={
                "duration_seconds": 12.5,
                "channels": 2,
                "codec": "opus",
                "format": "ogg",
            }):
                result = MODULE.stage(root, MODULE.DEFAULT_QUEUE, "minute:abc", download)
            self.assertEqual(result["status"], "awaiting_transcription_confirmation")
            self.assertFalse(download.exists())
            staged = root / result["recording_path"]
            self.assertTrue(staged.is_file())
            item = json.loads(queue.read_text(encoding="utf-8"))["items"][0]
            self.assertEqual(item["media_acquisition"]["method"], "in_app_browser")
            self.assertEqual(item["status"], "awaiting_transcription_confirmation")

    def test_preselected_provider_stages_without_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            self.fixture(root, provider="aliyun", mode="multi")
            download = root / "browser-download.ogg"
            download.write_bytes(b"valid audio fixture")
            with mock.patch.object(MODULE, "probe", return_value={
                "duration_seconds": 12.5,
                "channels": 2,
                "codec": "opus",
                "format": "ogg",
            }):
                result = MODULE.stage(root, MODULE.DEFAULT_QUEUE, "minute:abc", download)
            self.assertEqual(result["status"], "staged")

    def test_non_browser_strategy_is_rejected_before_move(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            queue = self.fixture(root)
            value = json.loads(queue.read_text(encoding="utf-8"))
            value["items"][0].pop("transcript_strategy")
            queue.write_text(json.dumps(value), encoding="utf-8")
            download = root / "browser-download.ogg"
            download.write_bytes(b"valid audio fixture")
            with self.assertRaises(MODULE.StageError):
                MODULE.stage(root, MODULE.DEFAULT_QUEUE, "minute:abc", download)
            self.assertTrue(download.is_file())

    def test_invalid_media_is_rejected_without_moving_download(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            self.fixture(root)
            download = root / "browser-download.ogg"
            download.write_bytes(b"not audio")
            with mock.patch.object(MODULE, "probe", side_effect=MODULE.StageError("invalid media")):
                with self.assertRaises(MODULE.StageError):
                    MODULE.stage(root, MODULE.DEFAULT_QUEUE, "minute:abc", download)
            self.assertTrue(download.is_file())


if __name__ == "__main__":
    unittest.main()
