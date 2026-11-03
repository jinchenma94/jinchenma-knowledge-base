from __future__ import annotations

import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/link_feishu_teaching_source.py"
SPEC = importlib.util.spec_from_file_location("link_feishu_teaching_source", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class LinkFeishuTeachingSourceTests(unittest.TestCase):
    def fixture(self, root: Path) -> tuple[Path, Path, str]:
        payload = "原始正文\n"
        transcript = root / "12-逐字稿/12-授课/课程逐字稿.md"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(
            "---\n"
            "type: 逐字稿\n"
            f"transcript_sha256: {hashlib.sha256(payload.encode()).hexdigest()}\n"
            f"transcript_bytes: {len(payload.encode())}\n"
            "---\n\n## 完整逐字稿（原样）\n\n" + payload,
            encoding="utf-8",
        )
        event = root / "20-交流/12-授课/课程.md"
        event.parent.mkdir(parents=True)
        event.write_text(
            "---\ntype: 授课\n"
            "derived_from:\n  - \"[[课程逐字稿]]\"\n---\n\n# 课程\n",
            encoding="utf-8",
        )
        return transcript, event, payload

    def test_link_adds_only_provenance_frontmatter_and_preserves_body(self):
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            transcript, event, payload = self.fixture(root)
            result = MODULE.link(
                root,
                str(transcript.relative_to(root)),
                str(event.relative_to(root)),
                "doc123", "minute123", "note123",
                "https://my.feishu.cn/docx/doc123",
            )
            self.assertEqual(result["status"], "completed")
            text = transcript.read_text(encoding="utf-8")
            self.assertIn('doc_token: "doc123"', text)
            self.assertTrue(text.endswith("## 完整逐字稿（原样）\n\n" + payload))
            repeated = MODULE.link(
                root,
                str(transcript.relative_to(root)),
                str(event.relative_to(root)),
                "doc123", "minute123", "note123",
                "https://my.feishu.cn/docx/doc123",
            )
            self.assertEqual(repeated["status"], "reused")

    def test_link_rejects_conflicting_or_unlinked_target(self):
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            transcript, event, _ = self.fixture(root)
            with self.assertRaises(MODULE.LinkError):
                MODULE.link(
                    root, str(transcript.relative_to(root)), str(event.relative_to(root)),
                    "doc123", "minute123", "note123", "https://example.com/docx/doc123",
                )
            event.write_text("---\ntype: 授课\n---\n", encoding="utf-8")
            with self.assertRaises(MODULE.LinkError):
                MODULE.link(
                    root, str(transcript.relative_to(root)), str(event.relative_to(root)),
                    "doc123", "minute123", "note123", "https://my.feishu.cn/docx/doc123",
                )

    def test_protected_metadata_requires_explicit_scope_and_body_is_preserved(self):
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            transcript, event, _ = self.fixture(root)
            transcript.write_text(transcript.read_text().replace('type: 逐字稿', 'type: 逐字稿\nprotected: true'))
            before = transcript.read_bytes()
            args = (root, str(transcript.relative_to(root)), str(event.relative_to(root)),
                    'doc123', 'minute123', 'note123', 'https://my.feishu.cn/docx/doc123')
            with self.assertRaises(MODULE.LinkError):
                MODULE.link(*args)
            self.assertEqual(transcript.read_bytes(), before)
            MODULE.link(*args, allow_protected_metadata=True)
            self.assertEqual(transcript.read_bytes().split(b'---', 2)[2], before.split(b'---', 2)[2])


if __name__ == "__main__":
    unittest.main()
