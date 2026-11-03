from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/validate_propagation.py"
SPEC = importlib.util.spec_from_file_location("validate_propagation", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class MeetingPropagationTests(unittest.TestCase):
    def build_fixture(self, root: Path, *, backlink: bool = True) -> tuple[argparse.Namespace, bytes]:
        source = root / "12-逐字稿/11-会议/20260727-Test.md"
        meeting = root / "会议/20260727-Test.md"
        person = root / "60-人物关系/10-人物/Alice.md"
        project = root / "项目/Test.md"
        for path in (source, meeting, person, project):
            path.parent.mkdir(parents=True, exist_ok=True)
        source_bytes = b"# Protected transcript\n\nAlice: hello\n"
        source.write_bytes(source_bytes)
        meeting.write_text(
            "# Test\n\n## Summary\n\nS\n\n## Key Decisions\n\nD\n\n"
            "## Action Items\n\nA\n\n## Discussion Notes\n\nN\n",
            encoding="utf-8",
        )
        person.write_text(
            (
                "# Alice\n\n## 当前关系\n\nTest collaborator\n\n"
                "## 时间线\n\n2026-07-27\n\n- [[会议/20260727-Test]]\n"
                if backlink
                else "# Alice\n\n## 当前关系\n\nTest collaborator\n\n## 时间线\n\n2026-07-27\n"
            ),
            encoding="utf-8",
        )
        person.write_text(
            person.read_text(encoding="utf-8") + "\nAction: Alice owns follow-up\n",
            encoding="utf-8",
        )
        project.write_text(
            "# Project\n\nDecision: Launch\n\n- [[会议/20260727-Test]]\n",
            encoding="utf-8",
        )
        plan = {
            "meeting_page": "会议/20260727-Test.md",
            "protected_sources": [
                {
                    "path": "12-逐字稿/11-会议/20260727-Test.md",
                    "sha256": hashlib.sha256(source_bytes).hexdigest(),
                }
            ],
            "entities": [
                {
                    "entity_page": "60-人物关系/10-人物/Alice.md",
                    "relationship_evidence": "Test collaborator",
                    "timeline_evidence": "2026-07-27",
                }
            ],
            "decisions": [
                {
                    "target_page": "项目/Test.md",
                    "propagated": True,
                    "evidence": "Decision: Launch",
                }
            ],
            "action_items": [
                {
                    "owner_page": "60-人物关系/10-人物/Alice.md",
                    "propagated": True,
                    "evidence": "Action: Alice owns follow-up",
                }
            ],
        }
        receipt = root / ".临时/meeting-receipt.json"
        receipt.parent.mkdir()
        receipt.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        return argparse.Namespace(vault_root=str(root), receipt=".临时/meeting-receipt.json"), source_bytes

    def test_end_to_end_mock_bundle_is_complete_and_source_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            args, source_bytes = self.build_fixture(root)
            result = MODULE.validate(args)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(
                (root / "12-逐字稿/11-会议/20260727-Test.md").read_bytes(),
                source_bytes,
            )

    def test_missing_required_propagation_is_partial(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            args, _ = self.build_fixture(root, backlink=False)
            result = MODULE.validate(args)
            self.assertEqual(result["status"], "partial")
            codes = {item["code"] for item in result["gaps"]}
            self.assertIn("entity_backlink_unverified", codes)

    def test_source_hash_mismatch_is_partial(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            args, _ = self.build_fixture(root)
            source = root / "12-逐字稿/11-会议/20260727-Test.md"
            source.write_text("changed", encoding="utf-8")
            result = MODULE.validate(args)
            self.assertEqual(result["status"], "partial")
            self.assertTrue(any(item["code"] == "source_hash_mismatch" for item in result["gaps"]))

    def test_declared_propagation_without_target_evidence_is_partial(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            args, _ = self.build_fixture(root)
            receipt = root / args.receipt
            plan = json.loads(receipt.read_text(encoding="utf-8"))
            plan["decisions"][0]["evidence"] = "Decision not present in target"
            receipt.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            result = MODULE.validate(args)
            self.assertEqual(result["status"], "partial")
            self.assertTrue(
                any(item["code"] == "decisions_propagation_incomplete" for item in result["gaps"])
            )

    def test_exchange_page_uses_chinese_core_sections(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            args, _ = self.build_fixture(root)
            meeting = root / "会议/20260727-Test.md"
            meeting.write_text(
                "# Test\n\n## 摘要\n\nS\n\n## 重点内容\n\nN\n\n"
                "## 对你的启示\n\nI\n\n## 未决问题与可能后续\n\nU\n\n"
                "## 转写校正清单\n\nC\n\n## 原始来源\n\nR\n",
                encoding="utf-8",
            )
            receipt = root / args.receipt
            plan = json.loads(receipt.read_text(encoding="utf-8"))
            plan["page_kind"] = "exchange"
            receipt.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            result = MODULE.validate(args)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["validation"]["page_kind"], "exchange")
            self.assertEqual(result["validation"]["required_sections"], 6)


if __name__ == "__main__":
    unittest.main()
