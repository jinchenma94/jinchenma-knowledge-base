from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/discover_feishu_records.py"
SPEC = importlib.util.spec_from_file_location("discover_feishu_records", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class DiscoverFeishuRecordsTests(unittest.TestCase):
    BASE = 1_786_800_000

    def setUp(self) -> None:
        # Search fixtures contain one window; keep wall time within that window.
        clock = mock.patch.object(MODULE, "datetime", wraps=datetime)
        self.addCleanup(clock.stop)
        clock.start().now.return_value = datetime.fromtimestamp(self.BASE + 10_000)

    def test_body_metadata_supports_schema_limited_source_chain(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            vault = Path(temp)
            payload = "Speaker 1 00:00:01.000\nhello\n"
            source = {"minute_token": "bodyMinute", "transcript_bytes": len(payload.encode()),
                      "transcript_sha256": hashlib.sha256(payload.encode()).hexdigest()}
            path = self.write_page(vault, "12-逐字稿/12-授课/body.md",
                                   "type: 逐字稿\nsource_url: https://my.feishu.cn/minutes/bodyMinute",
                                   "## 来源校验元数据\n\n```json\n" + json.dumps(source) +
                                   "\n```\n\n## 完整逐字稿（原样）\n\n" + payload)
            self.write_page(vault, "20-交流/10-交谈/body-event.md",
                            "type: 交流\nderived_from:\n  - '[[body]]'")
            inventory = MODULE.local_inventory(vault)
            self.assertEqual(len(inventory["complete"]), 1)
            self.assertEqual(inventory["complete"][0]["minute_token"], "bodyMinute")
            path.write_text(path.read_text().replace("hello", "changed"))
            self.assertEqual(MODULE.local_inventory(vault)["complete"], [])

    def test_payload_cannot_inject_source_wrapper_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = self.write_page(Path(temp), "source.md", "type: 逐字稿",
                                   '## 完整逐字稿（原样）\n\n## 来源校验元数据\n\n```json\n{"minute_token":"injected"}\n```\n')
            self.assertNotIn("minute_token", MODULE.parse_frontmatter(path))

    def test_body_source_metadata_conflict_stops_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = self.write_page(Path(temp), "source.md", "type: 逐字稿\nminute_token: original",
                                   '## 来源校验元数据\n\n```json\n{"minute_token":"other"}\n```\n\n## 完整逐字稿（原样）\n\nraw\n')
            with self.assertRaises(MODULE.SyncError):
                MODULE.parse_frontmatter(path)

    def test_body_source_metadata_cannot_override_page_type(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = self.write_page(Path(temp), "source.md", "type: 逐字稿",
                                   '## 来源校验元数据\n\n```json\n{"type":"事件"}\n```\n\n## 完整逐字稿（原样）\n\nraw\n')
            with self.assertRaises(MODULE.SyncError):
                MODULE.parse_frontmatter(path)

    def test_local_timestamp_uses_uppercase_t_without_changing_time(self) -> None:
        value = MODULE.local_timestamp(self.BASE)
        self.assertEqual(value, datetime.fromtimestamp(self.BASE).astimezone().strftime("%Y-%m-%dT%H:%M:%S"))

    def args(self, vault: Path, **overrides) -> argparse.Namespace:
        MODULE.AGENT_ROOT = vault
        values = {
            "vault_root": str(vault.resolve()),
            "output": ".local/sync-feishu-recordings/sync-queue.json",
            "lark_cli": "lark-cli",
            "resume": False,
            "initialize_ledger": False,
            "max_pages": 5,
            "mark": None,
            "item_status": None,
            "message": "",
            "transcription_provider": None,
            "transcription_mode": None,
            "transcription_bundle": None,
        }
        values.update(overrides)
        return argparse.Namespace(**values)

    @staticmethod
    def write_page(vault: Path, relative: str, frontmatter: str, body: str = "# Body\n") -> Path:
        path = vault / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\n{frontmatter.strip()}\n---\n\n{body}", encoding="utf-8")
        return path

    def complete_chain(
        self,
        vault: Path,
        *,
        stem: str = "20260815-基线-妙记逐字稿",
        source_dir: str = "12-逐字稿/11-会议",
        structured_path: str = "20-交流/11-会议/20260815-基线.md",
        structured_meta: str = "type: 会议\nmeeting_time: '2026-08-15 19:55:30'",
        subtype: str | None = "会议逐字稿",
        minute_token: str = "baseMinute",
        doc_token: str | None = "baseDoc",
        note_id: str | None = "baseNote",
        explicit_minute: bool = True,
        add_smart: bool = True,
    ) -> None:
        payload = "Speaker 1 00:00:01.000\nhello\n"
        subtype_line = f"subtype: {subtype}\n" if subtype else ""
        minute_line = f"minute_token: {minute_token}\n" if explicit_minute else ""
        doc_line = f"feishu_doc_token: {doc_token}\n" if doc_token else ""
        note_line = f"note_id: '{note_id}'\n" if note_id else ""
        self.write_page(
            vault,
            f"{source_dir}/{stem}.md",
            f"""
type: 逐字稿
{subtype_line}title: 基线逐字稿
source_url: https://my.feishu.cn/minutes/{minute_token}
{minute_line}{doc_line}{note_line}recorded_start: '2026-08-15 19:55:30'
transcript_sha256: {hashlib.sha256(payload.encode()).hexdigest()}
transcript_bytes: {len(payload.encode())}
""",
            body=f"## 完整逐字稿（原样）\n\n{payload}",
        )
        derived = [stem]
        if add_smart and doc_token:
            smart_payload = "smart raw\n"
            smart_stem = "20260815-基线-飞书智能纪要"
            self.write_page(
                vault,
                f"14-收藏/15-文档/飞书智能纪要/{smart_stem}.md",
                f"""
type: 收藏
title: 基线智能纪要
doc_token: {doc_token}
note_id: '{note_id or ""}'
minute_token: {minute_token}
source_url: https://my.feishu.cn/docx/{doc_token}
content_sha256: {hashlib.sha256(smart_payload.encode()).hexdigest()}
content_bytes: {len(smart_payload.encode())}
""",
                body=f"## 完整智能纪要快照（原样）\n\n{smart_payload}",
            )
            derived.append(smart_stem)
        links = "\n".join(f"  - '[[{value}]]'" for value in derived)
        self.write_page(
            vault,
            structured_path,
            f"""
{structured_meta}
title: 基线
derived_from:
{links}
""",
        )

    @staticmethod
    def boundaries() -> dict:
        return {
            "ai_notes": {"doc_token": "baseDoc", "create_time": DiscoverFeishuRecordsTests.BASE + 100},
            "minutes": {"minute_token": "baseMinute", "create_time": DiscoverFeishuRecordsTests.BASE + 150},
        }

    @staticmethod
    def ai_candidate(doc: str, created: int, *, minute: str | None = None, note: str | None = None) -> dict:
        return {
            "doc_token": doc,
            "title": f"智能纪要：{doc}",
            "source_url": f"https://my.feishu.cn/docx/{doc}",
            "create_time": DiscoverFeishuRecordsTests.BASE + created,
            "identity": "smart_note",
            "minutes_url": f"https://my.feishu.cn/minutes/{minute}" if minute else None,
            "note_id": note,
            "gaps": [],
        }

    @staticmethod
    def minute_result(token: str, title: str = "录音") -> dict:
        return {
            "minute_token": token,
            "title": title,
            "source_url": f"https://my.feishu.cn/minutes/{token}",
        }

    @staticmethod
    def minute_meta(token: str, created: int, title: str = "录音") -> dict:
        return {
            "token": token,
            "title": title,
            "create_time": str(DiscoverFeishuRecordsTests.BASE + created),
            "duration": "60000",
            "url": f"https://my.feishu.cn/minutes/{token}",
        }

    def discover_with(
        self,
        vault: Path,
        *,
        ai_pages: list[tuple[list[dict], bool, str | None]],
        minute_pages: list[tuple[list[dict], bool, str | None]],
        metas: dict[str, dict],
        **args,
    ) -> dict:
        with mock.patch.object(MODULE.shutil, "which", return_value="/mock/lark-cli"), mock.patch.object(
            MODULE, "auth_preflight", return_value={"identity": "Tester", "verified": True}
        ), mock.patch.object(
            MODULE, "boundaries_from_local", return_value=self.boundaries()
        ), mock.patch.object(
            MODULE, "ai_note_search_page", side_effect=list(ai_pages)
        ), mock.patch.object(
            MODULE, "validate_remote_candidate", side_effect=lambda _cli, _cwd, value: value
        ), mock.patch.object(
            MODULE, "minutes_search_page", side_effect=list(minute_pages)
        ), mock.patch.object(
            MODULE, "minute_metadata", side_effect=lambda _cli, _cwd, token: metas[token]
        ):
            return MODULE.discover(self.args(vault, **args))

    def test_inventory_recognizes_meeting_exchange_teaching_and_legacy_url(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            self.complete_chain(
                vault,
                stem="20260814-交流-逐字稿",
                source_dir="12-逐字稿/10-交谈",
                structured_path="20-交流/10-交谈/20260814-交流.md",
                structured_meta="type: 交流\nevent_time: '2026-08-14 20:00:00'",
                subtype="交流逐字稿",
                minute_token="exchangeMinute",
                doc_token=None,
                note_id=None,
            )
            self.complete_chain(
                vault,
                stem="20260813-授课-逐字稿",
                source_dir="12-逐字稿/12-授课",
                structured_path="20-交流/10-交谈/20260813-授课.md",
                structured_meta="type: 交流\nevent_time: '2026-08-13 20:00:00'",
                subtype="课程逐字稿",
                minute_token="teachingMinute",
                doc_token=None,
                note_id=None,
            )
            self.complete_chain(
                vault,
                stem="20260812-旧页-逐字稿",
                minute_token="legacyMinute",
                doc_token=None,
                note_id=None,
                subtype=None,
                explicit_minute=False,
                structured_path="20-交流/11-会议/20260812-旧页.md",
                structured_meta="type: 会议\nmeeting_time: '2026-08-12 20:00:00'",
            )
            inventory = MODULE.local_inventory(vault)
            tokens = {item["minute_token"] for item in inventory["complete"]}
            self.assertEqual(tokens, {"baseMinute", "exchangeMinute", "teachingMinute", "legacyMinute"})

    def test_inventory_requires_valid_hash(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            transcript = vault / "12-逐字稿/11-会议/20260815-基线-妙记逐字稿.md"
            transcript.write_text(transcript.read_text(encoding="utf-8") + "tampered\n", encoding="utf-8")
            self.assertEqual(MODULE.local_inventory(vault)["complete"], [])

    def test_inventory_accepts_schema_body_hash_for_smart_note(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            smart = vault / "14-收藏/15-文档/飞书智能纪要/20260815-基线-飞书智能纪要.md"
            raw = smart.read_bytes()
            closing = raw.find(b"\n---\n", 4)
            body_digest = hashlib.sha256(raw[closing + len(b"\n---\n") :]).hexdigest()
            text = raw.decode("utf-8")
            text = text.replace(
                hashlib.sha256(b"smart raw\n").hexdigest(),
                body_digest,
                1,
            )
            smart.write_text(text, encoding="utf-8")
            self.assertEqual(len(MODULE.local_inventory(vault)["complete"]), 1)

    def test_frontmatter_fallback_supports_required_scalars_and_links(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            path = Path(temp_name) / "page.md"
            path.write_text(
                "---\n"
                "type: 交流\n"
                "transcript_bytes: 42\n"
                "source_url: https://my.feishu.cn/minutes/abc\n"
                "derived_from:\n"
                "  - '[[raw-one]]'\n"
                "---\n",
                encoding="utf-8",
            )
            with mock.patch.object(MODULE, "yaml", None):
                metadata = MODULE.parse_frontmatter(path)
            self.assertEqual(metadata["transcript_bytes"], 42)
            self.assertEqual(metadata["source_url"], "https://my.feishu.cn/minutes/abc")
            self.assertEqual(metadata["derived_from"], ["[[raw-one]]"])

    def test_ai_note_and_minutes_merge_by_minute_token(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            ai = self.ai_candidate("docNew", 200, minute="minuteNew", note="noteNew")
            result = self.discover_with(
                vault,
                ai_pages=[([ai], False, None)],
                minute_pages=[([self.minute_result("minuteNew")], False, None)],
                metas={"minuteNew": self.minute_meta("minuteNew", 210)},
            )
            self.assertEqual(len(result["queue"]["items"]), 1)
            item = result["queue"]["items"][0]
            self.assertEqual(item["source_state"], "ai_note_and_minutes")
            self.assertEqual(item["item_key"], "minute:minuteNew")
            self.assertEqual(result["queue"]["excluded"]["duplicates"], 0)
            self.assertEqual(result["queue"]["watermarks"], {
                "ai_note_create_time": self.BASE + 100,
                "minute_create_time": self.BASE + 150,
            })

    def test_merge_uses_minute_token_before_note_id(self) -> None:
        items = [
            {
                "minute_token": "other-minute",
                "note_id": "same-note",
                "doc_token": "doc-one",
                "sources": {"ai_notes": {}},
                "create_times": {},
                "gaps": [],
            },
            {
                "minute_token": "same-minute",
                "note_id": "other-note",
                "doc_token": "doc-two",
                "sources": {"ai_notes": {}},
                "create_times": {},
                "gaps": [],
            },
        ]
        candidate = {
            "minute_token": "same-minute",
            "note_id": "same-note",
            "doc_token": None,
            "sources": {"minutes": {}},
            "create_times": {},
            "gaps": [],
        }
        MODULE.merge_record(items, candidate)
        self.assertNotIn("minutes", items[0]["sources"])
        self.assertIn("minutes", items[1]["sources"])

    def test_empty_ai_notes_does_not_block_minutes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            result = self.discover_with(
                vault,
                ai_pages=[([], False, None)],
                minute_pages=[([self.minute_result("minuteOnly")], False, None)],
                metas={"minuteOnly": self.minute_meta("minuteOnly", 300)},
            )
            self.assertEqual(result["queue"]["items"][0]["source_state"], "minutes_only")
            self.assertEqual(result["source_status"], "complete")

    def test_ai_note_only_is_retained(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            ai = self.ai_candidate("docOnly", 220, note="noteOnly")
            result = self.discover_with(
                vault,
                ai_pages=[([ai], False, None)],
                minute_pages=[([], False, None)],
                metas={},
            )
            self.assertEqual(result["queue"]["items"][0]["source_state"], "ai_note_only")

    def test_both_source_failures_block(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            error = MODULE.SyncError("fetch_failed", "no source")
            with mock.patch.object(MODULE.shutil, "which", return_value="/mock/lark-cli"), mock.patch.object(
                MODULE, "auth_preflight", return_value={"identity": "Tester"}
            ), mock.patch.object(
                MODULE, "boundaries_from_local", return_value=self.boundaries()
            ), mock.patch.object(
                MODULE, "ai_note_search_page", side_effect=error
            ), mock.patch.object(
                MODULE, "minutes_search_page", side_effect=error
            ):
                with self.assertRaises(MODULE.SyncError) as raised:
                    MODULE.discover(self.args(vault))
            self.assertEqual(raised.exception.error_type, "all_sources_unavailable")
            queue_path = vault / ".local/sync-feishu-recordings/sync-queue.json"
            queue = json.loads(queue_path.read_text(encoding="utf-8"))
            self.assertEqual(queue["status"], "blocked")
            self.assertEqual(queue["blocked_reason"], "all_sources_unavailable")
            self.assertTrue(queue["search"]["ai_notes"]["error"])
            self.assertTrue(queue["search"]["minutes"]["error"])

    def test_one_source_failure_does_not_hide_other_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            with mock.patch.object(MODULE.shutil, "which", return_value="/mock/lark-cli"), mock.patch.object(
                MODULE, "auth_preflight", return_value={"identity": "Tester"}
            ), mock.patch.object(
                MODULE, "boundaries_from_local", return_value=self.boundaries()
            ), mock.patch.object(
                MODULE, "ai_note_search_page", side_effect=MODULE.SyncError("missing_scope", "no notes")
            ), mock.patch.object(
                MODULE, "minutes_search_page", return_value=([self.minute_result("new")], False, None)
            ), mock.patch.object(
                MODULE, "minute_metadata", return_value=self.minute_meta("new", 300)
            ):
                result = MODULE.discover(self.args(vault))
            self.assertEqual(result["source_status"], "partial")
            self.assertEqual(result["queue"]["items"][0]["minute_token"], "new")

    def test_delayed_ai_note_only_refreshes_discovery_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault, add_smart=False, doc_token=None)
            ai = self.ai_candidate("lateDoc", 300, minute="baseMinute", note="lateNote")
            result = self.discover_with(
                vault,
                ai_pages=[([ai], False, None)],
                minute_pages=[([], False, None)],
                metas={},
            )
            item = result["queue"]["items"][0]
            self.assertEqual(item["operation"], "refresh_source_metadata")
            self.assertEqual(item["status"], "pending")

    def test_doc_token_without_snapshot_does_not_require_archiving(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault, add_smart=False, doc_token="lateDoc")
            ai = self.ai_candidate("lateDoc", 300, minute="baseMinute", note="lateNote")
            result = self.discover_with(
                vault,
                ai_pages=[([ai], False, None)],
                minute_pages=[([], False, None)],
                metas={},
            )
            item = result["queue"]["items"][0]
            self.assertEqual(item["operation"], "refresh_source_metadata")
            self.assertEqual(item["status"], "pending")

    def test_legacy_snapshot_handoff_becomes_metadata_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault, add_smart=False)
            item = {
                "minute_token": "baseMinute", "doc_token": "baseDoc",
                "sources": {"ai_notes": {}}, "create_times": {"ai_notes": self.BASE + 300},
                "operation": "enrich_smart_note", "status": "awaiting_speaker_confirmation",
            }
            result = MODULE.classify_items([item], MODULE.local_inventory(vault))[0]
            self.assertEqual(result["operation"], "refresh_source_metadata")
            self.assertEqual(result["status"], "pending")

    def test_explicit_derived_from_reuses_legacy_smart_note_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            smart_payload = "smart raw\n"
            self.write_page(
                vault,
                "14-收藏/15-文档/飞书智能纪要/20260815-基线-飞书智能纪要.md",
                f"""
type: 收藏
title: 基线智能纪要
doc_token: baseDoc
source_url: https://my.feishu.cn/docx/baseDoc
source_sha256: {hashlib.sha256(smart_payload.encode()).hexdigest()}
source_bytes: {len(smart_payload.encode())}
""",
                body=f"## 完整智能纪要快照（原样）\n\n{smart_payload}",
            )

            inventory = MODULE.local_inventory(vault)
            chain = next(
                item for item in inventory["transcript_states"]
                if item.get("minute_token") == "baseMinute"
            )
            self.assertTrue(chain["complete"])
            self.assertEqual(
                chain["smart_note_paths"],
                ["14-收藏/15-文档/飞书智能纪要/20260815-基线-飞书智能纪要.md"],
            )

    def test_minutes_watermark_excludes_older_uningested_record(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            result = self.discover_with(
                vault,
                ai_pages=[([], False, None)],
                minute_pages=[([self.minute_result("old"), self.minute_result("new")], False, None)],
                metas={"old": self.minute_meta("old", 120), "new": self.minute_meta("new", 200)},
            )
            self.assertEqual([item["minute_token"] for item in result["queue"]["items"]], ["new"])

    def test_missing_ai_boundary_is_not_copied_from_minutes(self) -> None:
        inventory = {
            "complete": [{
                "path": "12-逐字稿/11-会议/base.md",
                "structured_path": "会议/base.md",
                "doc_token": None,
                "note_id": None,
                "minute_token": "baseMinute",
                "local_time": self.BASE,
                "source_url": "https://my.feishu.cn/minutes/baseMinute",
            }]
        }
        with mock.patch.object(MODULE, "minute_metadata", return_value=self.minute_meta("baseMinute", 150)):
            boundaries = MODULE.boundaries_from_local(
                "lark-cli", Path("/tmp"), inventory, MODULE.empty_sync_ledger()
            )
        self.assertIsNone(boundaries["ai_notes"])
        self.assertEqual(boundaries["minutes"]["create_time"], self.BASE + 150)

    def test_missing_source_boundary_records_partial_source_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            boundaries = {
                "ai_notes": None,
                "minutes": {"minute_token": "baseMinute", "create_time": self.BASE + 150},
            }
            with mock.patch.object(MODULE.shutil, "which", return_value="/mock/lark-cli"), mock.patch.object(
                MODULE, "auth_preflight", return_value={"identity": "Tester"}
            ), mock.patch.object(
                MODULE, "boundaries_from_local", return_value=boundaries
            ), mock.patch.object(
                MODULE, "ai_note_search_page"
            ) as ai_search, mock.patch.object(
                MODULE, "minutes_search_page", return_value=([self.minute_result("new")], False, None)
            ), mock.patch.object(
                MODULE, "minute_metadata", return_value=self.minute_meta("new", 300)
            ):
                result = MODULE.discover(self.args(vault))
            ai_search.assert_not_called()
            self.assertEqual(result["source_status"], "partial")
            self.assertEqual(
                result["queue"]["search"]["ai_notes"]["error"]["type"],
                "source_baseline_unavailable",
            )
            self.assertIsNone(result["queue"]["watermarks"]["ai_note_create_time"])
            self.assertEqual(result["queue"]["items"][0]["minute_token"], "new")

    def test_soundcore_title_does_not_bypass_transcript_completeness_check(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            tokens = ["obcngv4xgti3hcn42n6i5op5", "obcngv2i1x369y14k5lmr316"]
            result = self.discover_with(
                vault,
                ai_pages=[([], False, None)],
                minute_pages=[
                    ([self.minute_result(token, f"soundcore {index}") for index, token in enumerate(tokens)], False, None)
                ],
                metas={
                    token: self.minute_meta(token, 200 + index, f"soundcore {index}")
                    for index, token in enumerate(tokens)
                },
            )
            self.assertEqual({item["minute_token"] for item in result["queue"]["items"]}, set(tokens))
            self.assertTrue(all(
                "transcript_strategy" not in item
                for item in result["queue"]["items"]
            ))
            self.assertTrue(all(item["recorded_start"] for item in result["queue"]["items"]))
            self.assertTrue(all(item["recorded_end"] for item in result["queue"]["items"]))
            self.assertTrue(all(item["duration"] for item in result["queue"]["items"]))

    def test_non_soundcore_minutes_keeps_native_transcript_flow(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            result = self.discover_with(
                vault,
                ai_pages=[([], False, None)],
                minute_pages=[([self.minute_result("ordinary", "项目访谈")], False, None)],
                metas={"ordinary": self.minute_meta("ordinary", 300, "项目访谈")},
            )
            self.assertNotIn("transcript_strategy", result["queue"]["items"][0])

    def test_complete_soundcore_chain_is_reused_before_browser_strategy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault, add_smart=False, doc_token=None)
            result = self.discover_with(
                vault,
                ai_pages=[([], False, None)],
                minute_pages=[([self.minute_result("baseMinute", "soundcore Work")], False, None)],
                metas={"baseMinute": self.minute_meta("baseMinute", 300, "soundcore Work")},
            )
            item = result["queue"]["items"][0]
            self.assertEqual(item["status"], "reused")
            self.assertNotIn("transcript_strategy", item)

    def test_minute_windows_split_long_gap(self) -> None:
        start = int(datetime(2026, 1, 1).timestamp())
        end = int(datetime(2026, 3, 20).timestamp())
        self.assertEqual(len(MODULE.minute_windows(start, end)), 3)

    def test_resume_finishes_minutes_pagination(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            first = self.discover_with(
                vault,
                ai_pages=[([], False, None)],
                minute_pages=[([self.minute_result("one")], True, "p2")],
                metas={"one": self.minute_meta("one", 200)},
                max_pages=1,
            )
            self.assertFalse(first["queue"]["search"]["complete"])
            second = self.discover_with(
                vault,
                ai_pages=[],
                minute_pages=[([self.minute_result("two")], False, None)],
                metas={"two": self.minute_meta("two", 300)},
                resume=True,
                max_pages=1,
            )
            self.assertTrue(second["queue"]["search"]["complete"])
            self.assertEqual({item["minute_token"] for item in second["queue"]["items"]}, {"one", "two"})

    def test_fresh_discovery_preserves_handoff_and_appends_new_item(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            first_ai = self.ai_candidate("docOne", 200, minute="one", note="noteOne")
            self.discover_with(
                vault,
                ai_pages=[([first_ai], False, None)],
                minute_pages=[([self.minute_result("one")], False, None)],
                metas={"one": self.minute_meta("one", 210)},
            )
            MODULE.mark(self.args(
                vault,
                mark="minute:one",
                item_status="awaiting_speaker_confirmation",
                message="speaker mapping ready",
            ))
            queue_path = vault / ".local/sync-feishu-recordings/sync-queue.json"
            previous = json.loads(queue_path.read_text(encoding="utf-8"))
            previous_updated_at = previous["items"][0]["updated_at"]

            second_ai = self.ai_candidate("docTwo", 300, minute="two", note="noteTwo")
            result = self.discover_with(
                vault,
                ai_pages=[([first_ai, second_ai], False, None)],
                minute_pages=[([self.minute_result("one"), self.minute_result("two")], False, None)],
                metas={
                    "one": self.minute_meta("one", 210),
                    "two": self.minute_meta("two", 310),
                },
            )
            items = {item["item_key"]: item for item in result["queue"]["items"]}
            self.assertEqual(set(items), {"minute:one", "minute:two"})
            self.assertEqual(items["minute:one"]["status"], "awaiting_speaker_confirmation")
            self.assertEqual(items["minute:one"]["message"], "speaker mapping ready")
            self.assertEqual(items["minute:one"]["updated_at"], previous_updated_at)
            self.assertEqual(items["minute:two"]["status"], "pending")
            self.assertEqual(result["next_confirmation"]["item_key"], "minute:one")

    def test_fresh_discovery_requires_resume_for_unfinished_pagination(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault)
            self.discover_with(
                vault,
                ai_pages=[([], False, None)],
                minute_pages=[([self.minute_result("one")], True, "p2")],
                metas={"one": self.minute_meta("one", 200)},
                max_pages=1,
            )
            with self.assertRaises(MODULE.SyncError) as raised:
                self.discover_with(
                    vault,
                    ai_pages=[],
                    minute_pages=[],
                    metas={},
                )
            self.assertEqual(raised.exception.error_type, "resume_required")

    def test_mark_uses_canonical_item_key(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            queue_path = vault / ".local/sync-feishu-recordings/sync-queue.json"
            queue_path.parent.mkdir(parents=True)
            queue_path.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "search": {"complete": True},
                        "items": [{
                            "item_key": "minute:m1",
                            "minute_token": "m1",
                            "doc_token": None,
                            "title": "对话",
                            "source_url": "https://my.feishu.cn/minutes/m1",
                            "status": "pending",
                        }],
                    }
                ),
                encoding="utf-8",
            )
            result = MODULE.mark(
                self.args(
                    vault,
                    mark="minute:m1",
                    item_status="awaiting_speaker_confirmation",
                    message="ready",
                )
            )
            self.assertEqual(result["next_confirmation"]["item_key"], "minute:m1")

    def test_browser_asr_cannot_complete_before_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            queue_path = vault / ".local/sync-feishu-recordings/sync-queue.json"
            queue_path.parent.mkdir(parents=True)
            queue_path.write_text(json.dumps({
                "schema_version": 2,
                "search": {"complete": True},
                "items": [{
                    "item_key": "minute:m1",
                    "minute_token": "m1",
                    "title": "soundcore Work",
                    "source_url": "https://my.feishu.cn/minutes/m1",
                    "transcript_strategy": "browser_recording_asr",
                    "status": "staged",
                }],
            }), encoding="utf-8")
            with self.assertRaises(MODULE.SyncError) as raised:
                MODULE.mark(self.args(
                    vault,
                    mark="minute:m1",
                    item_status="completed",
                    message="done",
                ))
            self.assertEqual(raised.exception.error_type, "completion_gate_failed")

    def test_browser_login_state_is_next_confirmation(self) -> None:
        queue = {
            "search": {"complete": True},
            "items": [{
                "item_key": "minute:m1",
                "minute_token": "m1",
                "doc_token": None,
                "title": "soundcore Work",
                "source_url": "https://my.feishu.cn/minutes/m1",
                "status": "awaiting_browser_login",
            }],
        }
        MODULE.finalize_queue(queue)
        self.assertEqual(queue["next_confirmation"]["kind"], "browser_login")

    def test_load_user_exclusions_reads_canonical_item_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            path = Path(temp_name) / "user-exclusions.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "items": [{"item_key": "minute:m1", "reason": "user request"}],
            }), encoding="utf-8")
            keys, relative = MODULE.load_user_exclusions(path)
            self.assertEqual(keys, {"minute:m1"})
            self.assertEqual(relative, str(path))

    def test_load_user_exclusions_rejects_noncanonical_item_key(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            path = Path(temp_name) / "user-exclusions.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "items": [{"item_key": "m1"}],
            }), encoding="utf-8")
            with self.assertRaises(MODULE.SyncError) as raised:
                MODULE.load_user_exclusions(path)
            self.assertEqual(raised.exception.error_type, "user_exclusions_invalid")

    def test_ledger_boundary_uses_remote_create_time_not_meeting_time(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(
                vault,
                stem="20260822-later-meeting-妙记逐字稿",
                structured_path="20-交流/11-会议/20260822-later-meeting.md",
                structured_meta="type: 会议\nmeeting_time: '2026-08-22 22:40:00'",
                minute_token="meetingLater",
                doc_token=None,
                note_id=None,
                add_smart=False,
            )
            self.complete_chain(
                vault,
                stem="20260822-earlier-meeting-妙记逐字稿",
                structured_path="20-交流/11-会议/20260822-earlier-meeting.md",
                structured_meta="type: 会议\nmeeting_time: '2026-08-22 21:44:00'",
                minute_token="createdLater",
                doc_token=None,
                note_id=None,
                add_smart=False,
            )
            inventory = MODULE.local_inventory(vault)
            by_token = {state["minute_token"]: state for state in inventory["complete"]}
            records = [
                MODULE.ledger_record(
                    by_token["meetingLater"],
                    ai_note_create_time=None,
                    minute_create_time=self.BASE + 100,
                ),
                MODULE.ledger_record(
                    by_token["createdLater"],
                    ai_note_create_time=None,
                    minute_create_time=self.BASE + 200,
                ),
            ]
            boundaries = MODULE.boundaries_from_ledger(MODULE.ledger_payload(records), inventory)
            self.assertEqual(boundaries["minutes"]["minute_token"], "createdLater")
            self.assertEqual(boundaries["minutes"]["create_time"], self.BASE + 200)

    def test_mark_completed_upserts_agent_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault, minute_token="m1", doc_token="d1", note_id="n1")
            queue_path = vault / ".local/sync-feishu-recordings/sync-queue.json"
            queue_path.parent.mkdir(parents=True, exist_ok=True)
            queue_path.write_text(json.dumps({
                "schema_version": 2,
                "search": {"complete": True},
                "items": [{
                    "item_key": "minute:m1",
                    "minute_token": "m1",
                    "note_id": "n1",
                    "doc_token": "d1",
                    "title": "会议",
                    "ai_note_url": "https://my.feishu.cn/docx/d1",
                    "minutes_url": "https://my.feishu.cn/minutes/m1",
                    "source_url": "https://my.feishu.cn/docx/d1",
                    "create_times": {"ai_notes": self.BASE + 100, "minutes": self.BASE + 120},
                    "status": "awaiting_speaker_confirmation",
                }],
            }), encoding="utf-8")
            ledger_path = vault / "agent-config/sync-ledger.json"
            with mock.patch.object(MODULE, "DEFAULT_SYNC_LEDGER", ledger_path):
                result = MODULE.mark(self.args(
                    vault,
                    mark="minute:m1",
                    item_status="completed",
                    message="done",
                ))
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            self.assertTrue(result["validation"]["sync_ledger_updated"])
            self.assertEqual(len(ledger["records"]), 1)
            self.assertEqual(ledger["records"][0]["minute_create_time"], self.BASE + 120)
            self.assertEqual(ledger["watermarks"]["ai_note_create_time"], self.BASE + 100)

    def test_terminal_mark_without_snapshot_preserves_both_watermarks_and_sources(self) -> None:
        for status in ("completed", "reused"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temp_name:
                vault = Path(temp_name)
                self.complete_chain(vault, add_smart=False, doc_token=None, note_id=None)
                originals = {p: p.read_bytes() for p in vault.rglob("*.md")}
                queue_path = vault / ".local/sync-feishu-recordings/sync-queue.json"
                queue_path.parent.mkdir(parents=True)
                queue_path.write_text(json.dumps({
                    "schema_version": 2, "search": {"complete": True},
                    "items": [{
                        "item_key": "minute:baseMinute", "minute_token": "baseMinute",
                        "doc_token": "lateDoc", "note_id": "lateNote", "title": "会议",
                        "ai_note_url": "https://my.feishu.cn/docx/lateDoc",
                        "minutes_url": "https://my.feishu.cn/minutes/baseMinute",
                        "create_times": {"ai_notes": self.BASE + 300, "minutes": self.BASE + 200},
                        "status": "pending", "operation": "refresh_source_metadata",
                    }],
                }), encoding="utf-8")
                ledger_path = vault / "agent-config/sync-ledger.json"
                with mock.patch.object(MODULE, "DEFAULT_SYNC_LEDGER", ledger_path):
                    result = MODULE.mark(self.args(
                        vault, mark="minute:baseMinute", item_status=status, message="metadata only",
                    ))
                    ledger, _ = MODULE.load_sync_ledger()
                    # A second metadata-only mark must not lose the late identifiers.
                    MODULE.upsert_completed_ledger_item(vault, {
                        "minute_token": "baseMinute", "create_times": {"minutes": self.BASE + 200},
                    })
                    updated, _ = MODULE.load_sync_ledger()
                self.assertTrue(result["validation"]["sync_ledger_updated"])
                record = updated["records"][0]
                self.assertEqual(record["doc_token"], "lateDoc")
                self.assertEqual(record["note_id"], "lateNote")
                self.assertEqual(record["local_smart_note_paths"], [])
                self.assertEqual(updated["watermarks"], ledger["watermarks"])
                boundaries = MODULE.boundaries_from_ledger(updated, MODULE.local_inventory(vault))
                self.assertEqual(boundaries["ai_notes"]["create_time"], self.BASE + 300)
                self.assertEqual(boundaries["minutes"]["create_time"], self.BASE + 200)
                self.assertEqual({p: p.read_bytes() for p in vault.rglob("*.md")}, originals)

    def test_initialization_uses_doc_metadata_without_a_smart_note_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name)
            self.complete_chain(vault, add_smart=False)
            ledger_path = vault / "agent-config/sync-ledger.json"
            with mock.patch.object(MODULE, "DEFAULT_SYNC_LEDGER", ledger_path), mock.patch.object(
                MODULE.shutil, "which", return_value="/mock/lark-cli"
            ), mock.patch.object(MODULE, "auth_preflight"), mock.patch.object(
                MODULE, "metadata_batches", return_value={
                    "baseDoc": {"create_time": self.BASE + 100, "url": "https://my.feishu.cn/docx/baseDoc"},
                }
            ) as metadata, mock.patch.object(
                MODULE, "minute_metadata", return_value=self.minute_meta("baseMinute", 150)
            ):
                MODULE.initialize_sync_ledger(self.args(vault, initialize_ledger=True))
                ledger, _ = MODULE.load_sync_ledger()
            self.assertEqual(metadata.call_args.args[2], ["baseDoc"])
            boundaries = MODULE.boundaries_from_ledger(ledger, MODULE.local_inventory(vault))
            self.assertEqual(boundaries["ai_notes"]["create_time"], self.BASE + 100)
            self.assertEqual(ledger["records"][0]["local_smart_note_paths"], [])

    def test_existing_archived_snapshot_still_blocks_on_corruption_or_unlinking(self) -> None:
        for damage in ("missing", "corrupted", "unlinked"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as temp_name:
                vault = Path(temp_name)
                self.complete_chain(vault)
                inventory = MODULE.local_inventory(vault)
                record = MODULE.ledger_record(
                    inventory["complete"][0], ai_note_create_time=self.BASE + 100,
                    minute_create_time=self.BASE + 150,
                )
                ledger = MODULE.ledger_payload([record])
                smart = vault / record["local_smart_note_paths"][0]
                if damage == "missing":
                    smart.unlink()
                elif damage == "corrupted":
                    smart.write_text(smart.read_text().replace("smart raw", "changed raw"))
                else:
                    page = vault / record["local_structured_path"]
                    page.write_text(page.read_text().replace("  - '[[20260815-基线-飞书智能纪要]]'\n", ""))
                with self.assertRaises(MODULE.SyncError) as raised:
                    MODULE.boundaries_from_ledger(ledger, MODULE.local_inventory(vault))
                self.assertEqual(raised.exception.error_type, "sync_ledger_drift")
                ledger_path = vault / "sync-ledger.json"
                ledger_path.write_text(json.dumps(ledger))
                with mock.patch.object(MODULE, "DEFAULT_SYNC_LEDGER", ledger_path):
                    with self.assertRaises(MODULE.SyncError) as updated:
                        MODULE.upsert_completed_ledger_item(vault, {
                            "minute_token": "baseMinute", "create_times": {"ai_notes": self.BASE + 300},
                        })
                self.assertEqual(updated.exception.error_type, "sync_ledger_drift")


if __name__ == "__main__":
    unittest.main()
