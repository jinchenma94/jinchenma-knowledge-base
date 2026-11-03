from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "cleanup_external_asr_recording.py"
SPEC = importlib.util.spec_from_file_location("cleanup_external_asr_recording", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MODULE)


class CleanupTests(unittest.TestCase):
    def fixture(self, root: Path) -> tuple[Path, Path, Path]:
        external = root / ".临时/音频转录/job"
        external.joinpath("work").mkdir(parents=True)
        external.joinpath("work/source.media").write_bytes(b"audio")
        staged_source = root / ".临时/飞书下载/meetings/doc/recording.ogg"
        staged_source.parent.mkdir(parents=True)
        staged_source.write_bytes(b"browser audio")
        external.joinpath("transcript.txt").write_text("正文\n", encoding="utf-8")
        sha = MODULE.sha256_file(external / "transcript.txt")
        size = (external / "transcript.txt").stat().st_size
        external.joinpath("manifest.json").write_text(json.dumps({
            "status": "completed", "source": {
                "kind": "local", "source": str(staged_source), "cleanup_allowed": True,
                "bytes": staged_source.stat().st_size,
                "sha256": MODULE.sha256_file(staged_source),
            },
            "artifacts": {"transcript": {"path": "transcript.txt", "sha256": sha, "bytes": size}}
        }), encoding="utf-8")
        meeting = root / ".临时/飞书下载/meetings/doc/meeting-bundle.json"
        meeting.parent.mkdir(parents=True, exist_ok=True)
        meeting.write_text(json.dumps({"transcript": {
            "source_kind": "external_asr", "sha256": sha, "bytes": size,
            "external_bundle_path": ".临时/音频转录/job", "recording_cleanup_pending": True,
        }}), encoding="utf-8")
        formal = root / "formal.txt"
        formal.write_text("正文\n", encoding="utf-8")
        return meeting, formal, external

    def test_cleanup_only_after_matching_formal_transcript(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meeting, formal, external = self.fixture(root)
            result = MODULE.cleanup(root, meeting, formal)
            self.assertEqual(result["status"], "completed")
            self.assertFalse(external.exists())
            self.assertFalse(Path(result["cleaned_source"]).exists())
            transcript = json.loads(meeting.read_text())["transcript"]
            self.assertFalse(transcript["recording_cleanup_pending"])
            self.assertTrue(transcript["temporary_artifacts_cleanup_complete"])
            self.assertTrue(transcript["external_bundle_cleaned_at"])

    def test_cleanup_accepts_protected_page_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meeting, formal, external = self.fixture(root)
            formal.write_bytes(
                b"---\ntype: source\n---\n\n## "
                + "完整逐字稿（原样）\n".encode("utf-8")
                + (external / "transcript.txt").read_bytes()
            )
            result = MODULE.cleanup(root, meeting, formal)
            self.assertEqual(result["status"], "completed")
            self.assertFalse(external.exists())

    def test_mismatch_preserves_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meeting, formal, external = self.fixture(root)
            formal.write_text("different", encoding="utf-8")
            with self.assertRaises(MODULE.CleanupError):
                MODULE.cleanup(root, meeting, formal)
            self.assertTrue((external / "work/source.media").is_file())


if __name__ == "__main__":
    unittest.main()
