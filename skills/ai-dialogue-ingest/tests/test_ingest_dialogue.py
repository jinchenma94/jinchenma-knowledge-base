from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ingest_dialogue.py"
SPEC = importlib.util.spec_from_file_location("ingest_dialogue", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def source_page(has_more: bool = False, next_cursor=None):
    return {
        "thread": {"id": "thread-123", "title": "介绍 Tailscale", "createdAt": 1787590945.0},
        "page": {"order": "newest_first", "hasMore": has_more, "nextCursor": next_cursor},
        "turns": [
            {
                "id": "turn-2", "status": "completed", "error": None,
                "startedAt": 1787591005.0, "completedAt": 1787591009.0,
                "items": [
                    {"type": "userMessage", "content": [{"type": "text", "text": "第二问"}]},
                    {"type": "agentMessage", "text": "第二答"},
                ],
            },
            {
                "id": "turn-1", "status": "completed", "error": None,
                "startedAt": 1787590944.0, "completedAt": 1787590945.0,
                "items": [
                    {"type": "userMessage", "content": [{"type": "text", "text": "第一问"}]},
                    {"type": "agentMessage", "text": "第一答  \n下一行"},
                ],
            },
        ],
    }


class IngestDialogueTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name).resolve()
        self.source = self.root / "source.json"
        self.source.write_text(json.dumps(source_page(), ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self.tempdir.cleanup()

    def browser_source(self):
        return {
            "source_kind": "codex_browser",
            "thread": {"id": "thread-123", "title": "网页对话"},
            "capture": {
                "browser": "iab", "url": "https://chatgpt.com/c/thread-123",
                "captured_at": 1787590945.0, "text_format": "rendered_text",
                "top_reached": True, "bottom_reached": True, "no_gaps": True,
            },
            "turns": [
                {"position": number, "items": [
                    {"id": f"user-{number}", "role": "用户", "text": f"问题{number}  \n原有换行"},
                    {"id": f"ai-{number}", "role": "AI", "text": f"回答{number}\n代码\n  保留缩进"},
                ]} for number in (1, 2)
            ],
        }

    def test_browser_capture_preserves_order_text_and_honest_provenance(self):
        source = self.browser_source()
        self.source.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
        result = MODULE.ingest(self.source, vault_root=self.root)
        target = Path(result["outputs"]["path"])
        text = target.read_text(encoding="utf-8")
        self.assertIn("网页当前分支全部 2 个已完成轮次", text)
        self.assertIn("创建时间使用采集时间", text)
        self.assertIn("rendered_text", text)
        expected = [item["text"] for turn in source["turns"] for item in turn["items"]]
        positions = [text.index(value) for value in expected]
        self.assertEqual(positions, sorted(positions))
        with self.assertRaisesRegex(MODULE.IngestError, "target_already_exists"):
            MODULE.ingest(self.source, vault_root=self.root)

    def test_browser_unverified_boundaries_are_blocked_before_write(self):
        for key in ("top_reached", "bottom_reached", "no_gaps"):
            source = self.browser_source()
            source["capture"][key] = False
            self.source.write_text(json.dumps(source), encoding="utf-8")
            with self.assertRaisesRegex(MODULE.IngestError, "browser_source_range_unverified"):
                MODULE.ingest(self.source, vault_root=self.root)
        self.assertFalse((self.root / "13-AI对话").exists())

    def test_browser_gap_duplicate_and_missing_role_are_blocked(self):
        mutations = [
            (lambda s: s["turns"][1].update(position=3), "browser_source_order_or_gap_invalid"),
            (lambda s: s["turns"][1]["items"][0].update(id="user-1"), "browser_source_message_id_invalid_or_duplicate"),
            (lambda s: s["turns"][0]["items"].pop(), "source_completed_turn_missing_visible_role"),
        ]
        for mutate, error in mutations:
            source = self.browser_source()
            mutate(source)
            self.source.write_text(json.dumps(source), encoding="utf-8")
            with self.assertRaisesRegex(MODULE.IngestError, error):
                MODULE.ingest(self.source, vault_root=self.root)
        self.assertFalse((self.root / "13-AI对话").exists())

    def test_browser_wrong_conversation_and_truncation_are_blocked(self):
        source = self.browser_source()
        source["capture"]["url"] = "https://chatgpt.com/c/other-thread"
        self.source.write_text(json.dumps(source), encoding="utf-8")
        with self.assertRaisesRegex(MODULE.IngestError, "browser_source_url_mismatch"):
            MODULE.ingest(self.source, vault_root=self.root)
        source = self.browser_source()
        source["turns"][0]["items"][1]["truncated"] = True
        self.source.write_text(json.dumps(source), encoding="utf-8")
        with self.assertRaisesRegex(MODULE.IngestError, "source_contains_truncated_items"):
            MODULE.ingest(self.source, vault_root=self.root)
        self.assertFalse((self.root / "13-AI对话").exists())

    def test_ingest_preserves_text_in_chronological_order_without_hashes(self):
        result = MODULE.ingest(self.source, vault_root=self.root)
        self.assertEqual(result["status"], "completed")
        target = Path(result["outputs"]["path"])
        text = target.read_text(encoding="utf-8")
        self.assertLess(text.index("第一问"), text.index("第二问"))
        self.assertNotIn("sha256", text)
        self.assertNotIn("source_sha256", result["inputs"])
        self.assertNotIn("content_sha256", result["outputs"])
        self.assertTrue(text.endswith("\n"))
        self.assertIn("第一答  \n下一行", text)

    def test_truncated_message_is_blocked_before_write(self):
        page = source_page()
        page["turns"][0]["items"][1]["truncated"] = True
        self.source.write_text(json.dumps(page, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(MODULE.IngestError, "source_contains_truncated_items"):
            MODULE.ingest(self.source, vault_root=self.root)
        self.assertFalse((self.root / "13-AI对话").exists())

    def test_incomplete_turn_inside_saved_range_is_blocked(self):
        page = source_page()
        page["turns"][1]["status"] = "inProgress"
        self.source.write_text(json.dumps(page, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(MODULE.IngestError, "source_has_incomplete_turn_inside_saved_range"):
            MODULE.ingest(self.source, vault_root=self.root)
        self.assertFalse((self.root / "13-AI对话").exists())

    def test_incomplete_pagination_is_blocked_before_write(self):
        self.source.write_text(
            json.dumps(source_page(has_more=True, next_cursor="older"), ensure_ascii=False),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(MODULE.IngestError, "source_pagination_incomplete"):
            MODULE.ingest(self.source, vault_root=self.root)
        self.assertFalse((self.root / "13-AI对话").exists())

    def test_existing_target_is_never_overwritten(self):
        first = MODULE.ingest(self.source, vault_root=self.root)
        target = Path(first["outputs"]["path"])
        before = target.read_bytes()
        with self.assertRaisesRegex(MODULE.IngestError, "target_already_exists"):
            MODULE.ingest(self.source, vault_root=self.root)
        self.assertEqual(target.read_bytes(), before)

    def test_running_invocation_turn_is_excluded(self):
        page = source_page()
        page["turns"].insert(0, {
            "id": "turn-running",
            "status": "running",
            "error": None,
            "startedAt": 1787591100.0,
            "items": [
                {
                    "type": "userMessage",
                    "content": [{"type": "text", "text": "请把当前对话入库"}],
                }
            ],
        })
        self.source.write_text(json.dumps(page, ensure_ascii=False), encoding="utf-8")
        result = MODULE.ingest(self.source, vault_root=self.root)
        text = Path(result["outputs"]["path"]).read_text(encoding="utf-8")
        self.assertEqual(result["inputs"]["turns"], 2)
        self.assertNotIn("请把当前对话入库", text)

    def test_multiple_pages_are_merged_by_time(self):
        newest = source_page(has_more=True, next_cursor="older")
        older = source_page()
        newest["turns"] = [newest["turns"][0]]
        older["turns"] = [older["turns"][1]]
        self.source.write_text(
            json.dumps([newest, older], ensure_ascii=False),
            encoding="utf-8",
        )
        result = MODULE.ingest(self.source, vault_root=self.root)
        text = Path(result["outputs"]["path"]).read_text(encoding="utf-8")
        self.assertLess(text.index("第一问"), text.index("第二问"))

    def test_note_links_to_saved_source_and_preserves_prose(self):
        original = MODULE.ingest(self.source, vault_root=self.root)
        dialogue = Path(original["outputs"]["path"])
        before = dialogue.read_bytes()
        relative = dialogue.relative_to(self.root).with_suffix("").as_posix()
        prose = f'用户的第一问：\n\n> 第一问\n\n[[{relative}#第 1 轮 · 用户|原话位置]]\n'
        body = self.root / "note.txt"
        body.write_text(prose, encoding="utf-8")
        result = MODULE.save_note(dialogue, body, vault_root=self.root)
        note = Path(result["outputs"]["path"])
        self.assertEqual(note.parent, self.root / "30-知识" / "10-笔记")
        text = note.read_text(encoding="utf-8")
        self.assertIn('type: 知识', text)
        self.assertIn('derived_from:', text)
        self.assertIn(f"[[{relative}|完整原始对话]]", text)
        self.assertTrue(text.endswith(prose))
        self.assertEqual(dialogue.read_bytes(), before)
        self.assertIn("## 第 1 轮 · 用户\n", before.decode("utf-8"))

    def test_turn_pairing_and_multiple_messages_preserve_text_and_order(self):
        page = source_page()
        items = page["turns"][1]["items"]
        items.append({"type": "agentMessage", "text": "补充回答  \n原有换行"})
        items.append({"type": "userMessage", "content": [{"type": "text", "text": "同轮补充"}]})
        self.source.write_text(json.dumps(page, ensure_ascii=False), encoding="utf-8")
        result = MODULE.ingest(self.source, vault_root=self.root)
        text = Path(result["outputs"]["path"]).read_text(encoding="utf-8")
        headings = [line for line in text.splitlines() if line.startswith("## ")]
        self.assertEqual(headings, [
            "## 第 1 轮 · 用户", "## 第 1 轮 · AI", "## 第 1 轮 · 用户（续 2）",
            "## 第 2 轮 · 用户", "## 第 2 轮 · AI",
        ])
        expected = ["第一问", "第一答  \n下一行", "补充回答  \n原有换行", "同轮补充", "第二问", "第二答"]
        positions = [text.index(message) for message in expected]
        self.assertEqual(positions, sorted(positions))

    def test_existing_note_is_never_overwritten(self):
        original = MODULE.ingest(self.source, vault_root=self.root)
        dialogue = Path(original["outputs"]["path"])
        body = self.root / "note.txt"
        body.write_text("初次整理。\n", encoding="utf-8")
        first = MODULE.save_note(dialogue, body, vault_root=self.root)
        note = Path(first["outputs"]["path"])
        before = note.read_bytes()
        body.write_text("不同内容。\n", encoding="utf-8")
        with self.assertRaisesRegex(MODULE.IngestError, "target_already_exists"):
            MODULE.save_note(dialogue, body, vault_root=self.root)
        self.assertEqual(note.read_bytes(), before)
        self.assertTrue(dialogue.exists())

    def test_empty_note_is_blocked_and_saved_source_remains(self):
        original = MODULE.ingest(self.source, vault_root=self.root)
        dialogue = Path(original["outputs"]["path"])
        before = dialogue.read_bytes()
        body = self.root / "note.txt"
        body.write_text(" \n", encoding="utf-8")
        with self.assertRaisesRegex(MODULE.IngestError, "note_body_empty"):
            MODULE.save_note(dialogue, body, vault_root=self.root)
        self.assertEqual(dialogue.read_bytes(), before)
        self.assertFalse((self.root / "30-知识").exists())

    def test_note_rejects_source_outside_dialogue_directory(self):
        fake = self.root / "unrelated.md"
        fake.write_text('---\ntype: AI对话\n---\n', encoding="utf-8")
        body = self.root / "note.txt"
        body.write_text("不能从任意文件派生。\n", encoding="utf-8")
        with self.assertRaisesRegex(MODULE.IngestError, "dialogue_outside_source_directory"):
            MODULE.save_note(fake, body, vault_root=self.root)
        self.assertFalse((self.root / "30-知识").exists())

    def test_commit_includes_only_dialogue_file(self):
        subprocess.run(["git", "init", "-q", "-b", "main", self.root], check=True)
        subprocess.run(["git", "-C", self.root, "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", self.root, "config", "user.email", "test@example.com"], check=True)
        unrelated = self.root / "unrelated.md"
        unrelated.write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", self.root, "add", "unrelated.md"], check=True)
        subprocess.run(["git", "-C", self.root, "commit", "-qm", "base"], check=True)
        unrelated.write_text("changed\n", encoding="utf-8")
        subprocess.run(["git", "-C", self.root, "add", "unrelated.md"], check=True)
        result = MODULE.ingest(self.source, vault_root=self.root, commit=True)
        self.assertEqual(result["status"], "completed")
        changed = subprocess.run(
            [
                "git", "-c", "core.quotePath=false", "-C", self.root,
                "show", "--pretty=format:", "--name-only", "HEAD",
            ],
            check=True, capture_output=True, text=True,
        ).stdout.strip().splitlines()
        self.assertEqual(changed, [
            "13-AI对话/2026/2026-08/20260825-介绍-Tailscale-原始对话.md"
        ])
        staged = subprocess.run(
            [
                "git", "-c", "core.quotePath=false", "-C", self.root,
                "diff", "--cached", "--name-only",
            ],
            check=True, capture_output=True, text=True,
        ).stdout.strip().splitlines()
        self.assertEqual(staged, ["unrelated.md"])


if __name__ == "__main__":
    unittest.main()
