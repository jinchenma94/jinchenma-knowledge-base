from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock


SKILLS = Path(__file__).resolve().parents[2]


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ROUTE = load("route_personal_thought", SKILLS / "meeting-ingestion/scripts/route_personal_thought.py")
DISCOVER = load("discover_feishu_records", SKILLS / "sync-feishu-recordings/scripts/discover_feishu_records.py")

HEADER = "2026-11-04 09:13:02 CST|48s\n\nKeywords:\n知识库、录音\n\n"
THOUGHT = HEADER + (
    "Speaker 1 00:00:01.200 \n嗯，接下来是我的一个临时想法。\n\n"
    "Speaker 1 00:00:06.000 \n录音沉淀到知识库，关键不是存下来，是之后还能找回来。\n"
)
MEETING = HEADER + (
    "张三 00:00:00.400 \n今天主要对一下下周的排期。\n\n"
    "Speaker 1 00:00:05.000 \n好，那我这边周三前把方案发你。\n"
)


def write_bundle(vault: Path, token: str, text: str, **transcript: object) -> str:
    folder = vault / ".临时/飞书下载/meetings" / token
    folder.mkdir(parents=True)
    raw = text.encode("utf-8")
    (folder / "transcript.txt").write_bytes(raw)
    bundle = {
        "entry_url": f"https://example.feishu.cn/minutes/{token}",
        "minute_token": token,
        "recorded_start": "2026-11-04T09:12:14",
        "transcript": {
            "source_kind": "minutes",
            "source_url": f"https://example.feishu.cn/minutes/{token}",
            "minute_token": token,
            "content_path": "transcript.txt",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw),
            **transcript,
        },
    }
    (folder / "meeting-bundle.json").write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
    return (folder / "meeting-bundle.json").relative_to(vault).as_posix()


def publish_args(vault: Path, bundle: str, **overrides: object) -> argparse.Namespace:
    values = {
        "vault_root": str(vault), "meeting_bundle": bundle, "declared_phrase": None,
        "title": "录音沉淀", "recorded_start": None, "body_file": None, "user_confirmed": False,
    }
    return argparse.Namespace(**{**values, **overrides})


class ClassifyTests(unittest.TestCase):
    def route(self, *lines: str, phrase: str | None = None) -> str:
        text = HEADER + "\n\n".join(
            f"Speaker 1 00:00:{index:02d}.000 \n{line}" for index, line in enumerate(lines)
        )
        return ROUTE.classify(text, phrase)["route"]

    def test_declarations_route_to_personal_thought(self) -> None:
        for line in (
            "接下来是我的一个临时想法",
            "嗯，那个，下面说一个我临时的想法",
            "这是我的一个随想",
            "我有个临时想法，先记下来",
            "记录一下我的想法",
            "这段是个人思考",
            "没有，接下来是我的一个临时想法",
            "你好，接下来是我的一个临时想法",
        ):
            self.assertEqual(self.route(line), "personal_thought", line)

    def test_undeclared_or_foreign_openings_stay_standard(self) -> None:
        for line in (
            "今天对一下排期",
            "这不是临时想法，是定好的方案",
            "接下来是他的一个临时想法",
            "大家接下来说说个人想法",
            "你有什么临时想法吗？",
            "下面有临时想法吗",
            "这个方案挺好的，我想了很久",
        ):
            self.assertEqual(self.route(line), "standard", line)

    def test_declaration_outside_the_opening_does_not_count(self) -> None:
        filler = "我们先过一遍这周的进度和下周要交付的内容。" * 5
        self.assertEqual(self.route(filler + "接下来是我的一个临时想法"), "standard")
        late = HEADER + "Speaker 1 00:00:00.000 \n先开始\n\nSpeaker 1 00:01:30.000 \n接下来是我的一个临时想法\n"
        self.assertEqual(ROUTE.classify(late)["route"], "standard")

    def test_cited_phrase_must_appear_verbatim_in_the_opening(self) -> None:
        self.assertEqual(self.route("随便记两句我刚想到的"), "standard")
        self.assertEqual(
            self.route("随便记两句我刚想到的", phrase="随便记两句我刚想到的"), "personal_thought"
        )
        self.assertEqual(self.route("今天对一下排期", phrase="我的临时想法"), "standard")

    def test_multiple_speakers_with_declaration_need_confirmation(self) -> None:
        text = HEADER + "张三 00:00:00.000 \n我有个临时想法\n\nSpeaker 1 00:00:04.000 \n你说\n"
        self.assertEqual(ROUTE.classify(text)["route"], "needs_confirmation")

    def test_single_mode_asr_without_headings_is_supported(self) -> None:
        self.assertEqual(ROUTE.classify("接下来是我的一个临时想法。录音要能找回来。\n")["route"], "personal_thought")

    def test_short_recording_has_no_length_threshold(self) -> None:
        self.assertEqual(self.route("接下来是我的一个临时想法"), "personal_thought")
        self.assertEqual(ROUTE.spoken_body(HEADER + "Speaker 1 00:00:00.000 \n临时想法\n"), "临时想法\n")


class PublishTests(unittest.TestCase):
    def test_qualifying_recording_becomes_protected_thought_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name).resolve()
            result = ROUTE.publish(publish_args(vault, write_bundle(vault, "m1", THOUGHT)))
            page = vault / result["path"]
            self.assertTrue(result["path"].startswith("10-随记/2026/2026-11/20261104-091214-"))
            self.assertEqual(page.read_text(encoding="utf-8"), (
                "---\ntype: 随记\ncreated: 2026-11-04T09:12:14\nprotected: true\n"
                'source: 飞书录音\nsource_url: "https://example.feishu.cn/minutes/m1"\n---\n'
                "嗯，接下来是我的一个临时想法。\n\n录音沉淀到知识库，关键不是存下来，是之后还能找回来。\n"
            ))
            self.assertTrue(result["frontmatter_valid"])
            for folder in ("12-逐字稿", "20-交流", "60-人物关系"):
                self.assertFalse((vault / folder).exists(), folder)
            self.assertFalse((vault / ".临时/飞书下载/meetings/m1").exists())

    def test_republish_reuses_and_transcript_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name).resolve()
            first = ROUTE.publish(publish_args(vault, write_bundle(vault, "m1", THOUGHT)))
            second = ROUTE.publish(publish_args(vault, write_bundle(vault, "m1", THOUGHT)))
            self.assertEqual((second["status"], second["path"]), ("reused", first["path"]))
            existing = vault / "12-逐字稿/11-会议/2026/x.md"
            existing.parent.mkdir(parents=True)
            existing.write_text("---\ntype: 逐字稿\nminute_token: m2\n---\n", encoding="utf-8")
            with self.assertRaises(ROUTE.RouteError) as raised:
                ROUTE.publish(publish_args(vault, write_bundle(vault, "m2", THOUGHT)))
            self.assertEqual(raised.exception.error_type, "already_ingested")

    def test_ordinary_meeting_is_refused_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name).resolve()
            bundle = write_bundle(vault, "m1", MEETING)
            with self.assertRaises(ROUTE.RouteError) as raised:
                ROUTE.publish(publish_args(vault, bundle))
            self.assertEqual(raised.exception.error_type, "route_standard")
            self.assertFalse((vault / "10-随记").exists())
            self.assertTrue((vault / bundle).exists())

    def test_tampered_transcript_stops(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name).resolve()
            bundle = write_bundle(vault, "m1", THOUGHT)
            (vault / bundle).with_name("transcript.txt").write_text(THOUGHT + "x", encoding="utf-8")
            with self.assertRaises(ROUTE.RouteError):
                ROUTE.publish(publish_args(vault, bundle))
            self.assertFalse((vault / "10-随记").exists())

    def test_body_file_carries_asr_corrections(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name).resolve()
            body = vault / "body.txt"
            body.write_text("校正后的正文\n", encoding="utf-8")
            bundle = write_bundle(vault, "m1", THOUGHT)
            result = ROUTE.publish(publish_args(vault, bundle, body_file=str(body)))
            self.assertTrue((vault / result["path"]).read_text(encoding="utf-8").endswith("---\n校正后的正文\n"))

    def test_external_asr_cleanup_uses_shared_completion_markers(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name).resolve()
            external = vault / ".临时/音频转录/job"
            external.mkdir(parents=True)
            raw = THOUGHT.encode("utf-8")
            (external / "transcript.txt").write_bytes(raw)
            (external / "manifest.json").write_text(json.dumps({
                "status": "completed",
                "source": {"kind": "https", "cleanup_allowed": True},
                "artifacts": {"transcript": {
                    "path": "transcript.txt", "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
                }},
            }), encoding="utf-8")
            bundle = write_bundle(
                vault, "m1", THOUGHT, source_kind="external_asr",
                external_bundle_path=".临时/音频转录/job", recording_cleanup_pending=True,
            )
            ROUTE.publish(publish_args(vault, bundle))
            self.assertFalse(external.exists())
            transcript = json.loads((vault / bundle).read_text(encoding="utf-8"))["transcript"]
            self.assertIs(transcript["temporary_artifacts_cleanup_complete"], True)
            self.assertIs(transcript["recording_cleanup_pending"], False)


class SyncChainTests(unittest.TestCase):
    BASE = 1_786_800_000

    def setUp(self) -> None:
        clock = mock.patch.object(DISCOVER, "datetime", wraps=datetime)
        self.addCleanup(clock.stop)
        clock.start().now.return_value = datetime.fromtimestamp(self.BASE + 10_000)

    def queue(self, vault: Path, token: str) -> None:
        queue = vault / "config/sync-feishu-recordings/sync-queue.json"
        queue.parent.mkdir(parents=True, exist_ok=True)
        queue.write_text(json.dumps({
            "schema_version": 2,
            "search": {"complete": True},
            "items": [{
                "item_key": f"minute:{token}", "minute_token": token, "title": "短录音",
                "minutes_url": f"https://example.feishu.cn/minutes/{token}",
                "source_url": f"https://example.feishu.cn/minutes/{token}",
                "create_times": {"minutes": self.BASE + 100}, "status": "pending",
            }],
        }), encoding="utf-8")

    def mark_args(self, vault: Path, token: str) -> argparse.Namespace:
        return argparse.Namespace(
            vault_root=str(vault), output=str(vault / "config/sync-feishu-recordings/sync-queue.json"),
            mark=f"minute:{token}", item_status="completed", message="done",
            transcription_provider=None, transcription_mode=None, transcription_bundle=None,
        )

    def test_routed_thought_completes_ledger_advances_watermark_and_is_not_requeued(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name).resolve()
            result = ROUTE.publish(publish_args(vault, write_bundle(vault, "m1", THOUGHT)))
            self.queue(vault, "m1")
            ledger_path = vault / "agent-config/sync-ledger.json"
            with (
                mock.patch.object(DISCOVER, "DEFAULT_SYNC_LEDGER", ledger_path),
                mock.patch.object(DISCOVER, "resolve_output", lambda value: (Path(value), value)),
            ):
                DISCOVER.mark(self.mark_args(vault, "m1"))
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            record = ledger["records"][0]
            self.assertEqual(record["route"], "personal_thought")
            self.assertEqual(record["local_transcript_path"], result["path"])
            self.assertIsNone(record["local_structured_path"])
            self.assertEqual(record["transcript_sha256"], result["body_sha256"])
            inventory = DISCOVER.local_inventory(vault)
            boundaries = DISCOVER.boundaries_from_ledger(ledger, inventory)
            self.assertEqual(boundaries["minutes"]["create_time"], self.BASE + 100)
            items = DISCOVER.classify_items([{
                "minute_token": "m1", "title": "短录音", "sources": {"minutes": {}},
                "create_times": {"minutes": self.BASE + 100},
            }], inventory)
            self.assertEqual(items[0]["status"], "reused")

            page = vault / result["path"]
            page.write_bytes(page.read_bytes() + b"tampered\n")
            with self.assertRaises(DISCOVER.SyncError) as raised:
                DISCOVER.boundaries_from_ledger(ledger, DISCOVER.local_inventory(vault))
            self.assertEqual(raised.exception.error_type, "sync_ledger_drift")

    def test_ordinary_meeting_still_cannot_complete_without_its_chain(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name).resolve()
            bundle = write_bundle(vault, "m1", MEETING)
            self.assertEqual(ROUTE.classify((vault / bundle).with_name("transcript.txt").read_text(encoding="utf-8"))["route"], "standard")
            self.queue(vault, "m1")
            with (
                mock.patch.object(DISCOVER, "DEFAULT_SYNC_LEDGER", vault / "agent-config/sync-ledger.json"),
                mock.patch.object(DISCOVER, "resolve_output", lambda value: (Path(value), value)),
                self.assertRaises(DISCOVER.SyncError) as raised,
            ):
                DISCOVER.mark(self.mark_args(vault, "m1"))
            self.assertEqual(raised.exception.error_type, "completion_gate_failed")

    def test_handwritten_thought_is_not_treated_as_a_recording(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault = Path(temp_name).resolve()
            page = vault / "10-随记/2026/2026-11/a.md"
            page.parent.mkdir(parents=True)
            page.write_text("---\ntype: 随记\ncreated: 2026-11-04T09:00:00\nprotected: true\n---\n手写\n", encoding="utf-8")
            self.assertEqual(DISCOVER.local_inventory(vault)["transcript_states"], [])


if __name__ == "__main__":
    unittest.main()
