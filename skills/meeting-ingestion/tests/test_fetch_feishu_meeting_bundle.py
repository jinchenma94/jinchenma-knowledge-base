from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/fetch_feishu_meeting_bundle.py"
SPEC = importlib.util.spec_from_file_location("fetch_feishu_meeting_bundle", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


DOC_URL = "https://my.feishu.cn/docx/exampleDocToken0000000000000"
MINUTE_URL = "https://example.feishu.cn/minutes/obc123"


class FetchMeetingBundleTests(unittest.TestCase):
    def args(self, vault_root: Path | None = None) -> argparse.Namespace:
        return argparse.Namespace(
            url=DOC_URL,
            vault_root=str((vault_root or Path.cwd()).resolve()),
            output_root="staging",
            overwrite=False,
            lark_cli="lark-cli",
            fetch_minutes_script=str(Path(__file__)),
        )

    @staticmethod
    def document(content: str, revision: int = 7) -> dict:
        return {
            "ok": True,
            "data": {
                "document": {
                    "document_id": "exampleDocToken0000000000000",
                    "revision_id": revision,
                    "content": content,
                }
            },
        }

    @staticmethod
    def create_minutes_handoff(cwd: Path, output_root: Path, transcript: bytes | None = None) -> dict:
        target = cwd / output_root / "obc123"
        target.mkdir(parents=True)
        transcript = transcript if transcript is not None else b"Speaker 1 00:00:01\nHello\n"
        (target / "transcript.txt").write_bytes(transcript)
        (target / "speakers.json").write_text('{"speakers": []}\n', encoding="utf-8")
        (target / "detail.json").write_text("{}\n", encoding="utf-8")
        digest = hashlib.sha256(transcript).hexdigest()
        manifest = {
            "schema_version": 1,
            "resource_type": "minutes",
            "status": "downloaded",
            "source_url": MINUTE_URL,
            "source_title": "Test meeting",
            "minute_token": "obc123",
            "note_id": "note123",
            "files": {
                "transcript": "transcript.txt",
                "speakers": "speakers.json",
                "detail": "detail.json",
                "manifest": "manifest.json",
            },
            "transcript_sha256": digest,
            "transcript_bytes": len(transcript),
        }
        (target / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )
        relative_manifest = (output_root / "obc123" / "manifest.json").as_posix()
        return {"ok": True, "manifest_path": relative_manifest, "manifest": manifest}

    def test_extract_sources_deduplicates_explicit_links_and_note_ids(self) -> None:
        xml = (
            '<title>Meeting</title><a href="https://example.feishu.cn/minutes/obc123?t=2000">M</a>'
            "https://example.feishu.cn/minutes/obc123?from=ai_minutes"
            '<vc-transcribe-tab vc-node-id="note123"></vc-transcribe-tab>'
            '<vc-transcribe-tab vc-node-id="note123"></vc-transcribe-tab>'
        )
        minutes, notes = MODULE.extract_sources(xml)
        self.assertEqual(minutes, [MINUTE_URL])
        self.assertEqual(notes, ["note123"])

    def test_extract_recording_attachments_requires_explicit_media_label(self) -> None:
        xml = (
            '<a href="https://example.feishu.cn/drive/file/box_audio">会议录音.m4a</a>'
            '<a href="https://example.feishu.cn/drive/file/box_doc">会议资料</a>'
        )
        self.assertEqual(MODULE.extract_recording_attachments(xml), [{
            "file_token": "box_audio", "label": "会议录音.m4a", "source": "docx_attachment",
        }])

    def test_transcript_failure_requires_one_provider_confirmation(self) -> None:
        args = self.args()
        with mock.patch.object(
            MODULE, "minutes_transcript",
            side_effect=MODULE.FetchError("incomplete_download", "missing"),
        ):
            with self.assertRaises(MODULE.FetchError) as raised:
                MODULE.transcript_with_fallback(
                    minutes_urls=[MINUTE_URL], note_ids=[], attachments=[],
                    temp_dir=Path("/tmp/bundle"), temp_relative=Path("bundle"),
                    fetch_minutes_script=Path("unused"), lark_cli="lark-cli",
                    cwd=Path("/tmp"), args=args,
                )
        self.assertEqual(raised.exception.error_type, "transcription_confirmation_required")
        self.assertEqual(raised.exception.details["recommended"]["provider"], "aliyun")

    def test_confirmed_fallback_uses_external_asr(self) -> None:
        args = self.args()
        args.transcription_provider = "aliyun"
        args.transcription_mode = "multi"
        args.speaker_count = 2
        recording = Path("/tmp/source.media")
        expected = {"source_kind": "external_asr", "sha256": "abc", "bytes": 3}
        with mock.patch.object(
            MODULE, "minutes_transcript",
            side_effect=MODULE.FetchError("incomplete_download", "missing"),
        ), mock.patch.object(
            MODULE, "download_recording", return_value=(recording, {"kind": "minutes_media"}),
        ), mock.patch.object(
            MODULE, "run_external_transcription", return_value=expected,
        ) as asr:
            result, fallback = MODULE.transcript_with_fallback(
                minutes_urls=[MINUTE_URL], note_ids=[], attachments=[],
                temp_dir=Path("/tmp/bundle"), temp_relative=Path("bundle"),
                fetch_minutes_script=Path("unused"), lark_cli="lark-cli",
                cwd=Path("/tmp"), args=args,
            )
        self.assertEqual(result, expected)
        self.assertEqual(fallback["trigger"], "incomplete_download")
        self.assertEqual(asr.call_args.kwargs["provider"], "aliyun")

    def test_known_incomplete_transcript_is_skipped_before_recording_fallback(self) -> None:
        args = self.args()
        args.skip_native_transcript = True
        args.transcription_provider = "aliyun"
        args.transcription_mode = "multi"
        recording = "https://internal-api-drive-stream.feishu.cn/signed?code=secret"
        expected = {"source_kind": "external_asr", "sha256": "abc", "bytes": 3}
        with mock.patch.object(MODULE, "minutes_transcript") as native, mock.patch.object(
            MODULE, "download_recording", return_value=(recording, {"kind": "minutes_media_signed_url"}),
        ) as download, mock.patch.object(
            MODULE, "run_external_transcription", return_value=expected,
        ):
            result, fallback = MODULE.transcript_with_fallback(
                minutes_urls=[MINUTE_URL], note_ids=[], attachments=[],
                temp_dir=Path("/tmp/bundle"), temp_relative=Path("bundle"),
                fetch_minutes_script=Path("unused"), lark_cli="lark-cli",
                cwd=Path("/tmp"), args=args,
            )
        self.assertEqual(result, expected)
        self.assertEqual(fallback["trigger"], "incomplete_transcript")
        native.assert_not_called()
        download.assert_called_once()

    def test_transcript_coverage_reports_gap_without_claiming_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            transcript = Path(temp_name) / "transcript.txt"
            transcript.write_text(
                "2026-09-06 23:36:37 CST|1h 12min 32s\n\n"
                "Speaker 2 00:04:14.820\n内容\n",
                encoding="utf-8",
            )
            coverage = MODULE.transcript_coverage(transcript)
        self.assertIsNotNone(coverage)
        self.assertTrue(coverage["tail_gap_detected"])
        self.assertNotIn("incomplete", coverage)
        self.assertEqual(coverage["duration_seconds"], 4352)
        self.assertEqual(coverage["last_timestamp_seconds"], 254.82)

    def test_transcript_coverage_accepts_near_complete_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            transcript = Path(temp_name) / "transcript.txt"
            transcript.write_text(
                "2026-09-06 22:31:18 CST|36min 43s\n\n"
                "Speaker 1 00:36:09.810\n内容\n",
                encoding="utf-8",
            )
            coverage = MODULE.transcript_coverage(transcript)
        self.assertIsNotNone(coverage)
        self.assertFalse(coverage["tail_gap_detected"])

    def test_recording_tail_gap_keeps_native_transcript_without_media_or_asr(self) -> None:
        # Covers a near-complete draft, a forgotten recording tail, and a large
        # unexplained gap. None independently proves that speech was omitted.
        for last_time in ("01:18:45.000", "01:11:45.470", "00:04:14.820"):
            with self.subTest(last_time=last_time), tempfile.TemporaryDirectory() as temp_name:
                cwd = Path(temp_name).resolve()
                raw = (
                    "2026-09-30 15:51:24 CST|1h 19min 1s\n\n"
                    f"Speaker 1 {last_time}\n会议结束，拜拜。\n"
                ).encode("utf-8")
                args = self.args(cwd)
                args.url = MINUTE_URL
                args.transcription_provider = "aliyun"
                args.transcription_mode = "multi"

                def fake_minutes(*_args, **kwargs):
                    return self.create_minutes_handoff(cwd, kwargs["output_root"], raw)

                with mock.patch.object(MODULE.shutil, "which", return_value="/fake/lark-cli"), mock.patch.object(
                    MODULE, "run_fetch_minutes", side_effect=fake_minutes
                ), mock.patch.object(MODULE, "download_recording") as download, mock.patch.object(
                    MODULE, "run_external_transcription"
                ) as asr:
                    result = MODULE.fetch(args)

                self.assertEqual(result["status"], "completed")
                self.assertIsNone(result["bundle"]["transcription_fallback"])
                transcript = result["bundle"]["transcript"]
                self.assertEqual(transcript["source_kind"], "minutes")
                saved = (cwd / result["outputs"]["bundle_path"]).parent / transcript["content_path"]
                self.assertEqual(saved.read_bytes(), raw)
                self.assertEqual(transcript["sha256"], hashlib.sha256(raw).hexdigest())
                self.assertEqual(
                    transcript["coverage"]["tail_gap_detected"], last_time != "01:18:45.000"
                )
                download.assert_not_called()
                asr.assert_not_called()

    def test_minutes_recording_returns_official_signed_url_without_query_in_metadata(self) -> None:
        signed_url = (
            "https://internal-api-drive-stream.feishu.cn"
            "/space/api/box/stream/download/authcode/?code=secret"
        )
        response = {
            "ok": True,
            "data": {
                "minute_token": "obc123",
                "download_url": signed_url,
            },
        }
        with tempfile.TemporaryDirectory() as temp_name:
            cwd = Path(temp_name)
            with mock.patch.object(MODULE, "run_lark", return_value=response) as run_lark:
                recording, source = MODULE.download_recording(
                    minute_url=MINUTE_URL,
                    attachment=None,
                    temp_dir=cwd / "bundle",
                    temp_relative=Path("bundle"),
                    lark_cli="lark-cli",
                    cwd=cwd,
                )
        self.assertEqual(recording, signed_url)
        self.assertEqual(source["kind"], "minutes_media_signed_url")
        self.assertEqual(source["download_host"], "internal-api-drive-stream.feishu.cn")
        self.assertNotIn("secret", json.dumps(source))
        self.assertIn("--url-only", run_lark.call_args.args[1])

    def test_resume_bundle_skips_recording_download(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            cwd = Path(temp_name)
            bundle = cwd / ".临时/音频转录/existing"
            bundle.mkdir(parents=True)
            (bundle / "manifest.json").write_text(
                json.dumps({"provider": "siliconflow", "mode": "single"}),
                encoding="utf-8",
            )
            args = self.args(cwd)
            args.transcription_provider = None
            args.transcription_mode = None
            args.transcription_bundle = ".临时/音频转录/existing"
            args.source_title = "soundcore Work"
            args.recorded_start = "2026-08-16 19:54:00"
            args.recorded_end = "2026-08-16 20:00:00"
            args.duration = "6 分 0 秒"
            args.duration_ms = 360000
            args.queue_item_key = "minute:obc123"
            expected = {"source_kind": "external_asr", "sha256": "abc", "bytes": 3}
            with mock.patch.object(MODULE, "download_recording") as download, mock.patch.object(
                MODULE, "run_external_transcription", return_value=expected,
            ) as asr:
                result, fallback = MODULE.transcript_with_fallback(
                    minutes_urls=[MINUTE_URL], note_ids=[], attachments=[],
                    temp_dir=cwd / "meeting", temp_relative=Path("meeting"),
                    fetch_minutes_script=Path("unused"), lark_cli="lark-cli",
                    cwd=cwd, args=args,
                )
            self.assertEqual(result["source_title"], "soundcore Work")
            self.assertEqual(result["queue_item_key"], "minute:obc123")
            self.assertEqual(fallback["recording"]["kind"], "resumed_bundle")
            download.assert_not_called()
            self.assertEqual(asr.call_args.kwargs["provider"], "siliconflow")
            self.assertEqual(asr.call_args.kwargs["mode"], "single")
            self.assertEqual(asr.call_args.kwargs["resume_bundle"], bundle.resolve())

    def test_explicit_provider_must_match_resume_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            cwd = Path(temp_name)
            bundle = cwd / ".临时/音频转录/existing"
            bundle.mkdir(parents=True)
            (bundle / "manifest.json").write_text(
                json.dumps({"provider": "siliconflow", "mode": "single"}),
                encoding="utf-8",
            )
            args = self.args(cwd)
            args.transcription_provider = "aliyun"
            args.transcription_mode = "multi"
            args.transcription_bundle = str(bundle)
            with self.assertRaises(MODULE.FetchError) as raised:
                MODULE.transcript_with_fallback(
                    minutes_urls=[MINUTE_URL], note_ids=[], attachments=[],
                    temp_dir=cwd / "meeting", temp_relative=Path("meeting"),
                    fetch_minutes_script=Path("unused"), lark_cli="lark-cli",
                    cwd=cwd, args=args,
                )
            self.assertEqual(raised.exception.error_type, "external_asr_invalid")

    def test_fetch_minutes_bundle_and_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            cwd = Path(temp_name).resolve()
            calls = [
                self.document(f'<title>Test meeting</title><a href="{MINUTE_URL}">Minutes</a>'),
                self.document("# Test meeting\n\nSmart note body\n"),
            ]

            def fake_minutes(*_args, **kwargs):
                return self.create_minutes_handoff(cwd, kwargs["output_root"])

            with mock.patch.object(MODULE.shutil, "which", return_value="/fake/lark-cli"), mock.patch.object(
                MODULE, "run_lark", side_effect=calls
            ), mock.patch.object(MODULE, "run_fetch_minutes", side_effect=fake_minutes):
                result = MODULE.fetch(self.args(cwd))

            self.assertEqual(result["status"], "completed")
            self.assertTrue(
                {
                    "status",
                    "owner",
                    "inputs",
                    "outputs",
                    "source_status",
                    "validation",
                    "gaps",
                    "next_confirmation",
                }
                <= set(result)
            )
            bundle_path = cwd / result["bundle_path"]
            bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
            self.assertEqual(bundle["smart_note"]["revision_id"], 7)
            self.assertEqual(bundle["transcript"]["source_kind"], "minutes")
            self.assertTrue((bundle_path.parent / bundle["transcript"]["content_path"]).is_file())

            with mock.patch.object(MODULE.shutil, "which", return_value=None):
                reused = MODULE.fetch(self.args(cwd))
            self.assertEqual(reused["status"], "reused")

    def test_direct_minutes_entry_builds_bundle_without_smart_note(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            cwd = Path(temp_name).resolve()
            args = self.args(cwd)
            args.url = MINUTE_URL

            def fake_minutes(*_args, **kwargs):
                return self.create_minutes_handoff(cwd, kwargs["output_root"])

            with mock.patch.object(MODULE.shutil, "which", return_value="/fake/lark-cli"), mock.patch.object(
                MODULE, "run_fetch_minutes", side_effect=fake_minutes
            ):
                result = MODULE.fetch(args)

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["bundle"]["entry_kind"], "minutes")
            self.assertEqual(result["bundle"]["minute_token"], "obc123")
            self.assertIsNone(result["bundle"]["smart_note"])
            self.assertEqual(result["bundle"]["transcript"]["source_kind"], "minutes")

            reused = MODULE.fetch(args)
            self.assertEqual(reused["status"], "reused")

    def test_minutes_me_list_is_not_treated_as_one_record(self) -> None:
        args = self.args()
        args.url = "https://example.feishu.cn/minutes/me"
        with mock.patch.object(MODULE.shutil, "which") as which:
            with self.assertRaises(MODULE.FetchError) as raised:
                MODULE.fetch(args)
        self.assertEqual(raised.exception.error_type, "unsupported_resource")
        which.assert_not_called()

    def test_multiple_minutes_links_stop_before_snapshot(self) -> None:
        xml = (
            '<title>Meeting</title><a href="https://a.feishu.cn/minutes/one">One</a>'
            '<a href="https://a.feishu.cn/minutes/two">Two</a>'
        )
        with tempfile.TemporaryDirectory() as temp_name:
            previous = Path.cwd()
            os.chdir(temp_name)
            try:
                with mock.patch.object(MODULE.shutil, "which", return_value="/fake/lark-cli"), mock.patch.object(
                    MODULE, "run_lark", return_value=self.document(xml)
                ):
                    with self.assertRaises(MODULE.FetchError) as raised:
                        MODULE.fetch(self.args())
                self.assertEqual(raised.exception.error_type, "ambiguous_source")
            finally:
                os.chdir(previous)

    def test_missing_raw_source_stops(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            previous = Path.cwd()
            os.chdir(temp_name)
            try:
                with mock.patch.object(MODULE.shutil, "which", return_value="/fake/lark-cli"), mock.patch.object(
                    MODULE, "run_lark", return_value=self.document("<title>Meeting</title><p>Summary only</p>")
                ):
                    with self.assertRaises(MODULE.FetchError) as raised:
                        MODULE.fetch(self.args())
                self.assertEqual(raised.exception.error_type, "raw_transcript_unavailable")
            finally:
                os.chdir(previous)

    def test_note_normal_fallback(self) -> None:
        xml = '<title>Meeting</title><vc-transcribe-tab vc-node-id="note123"></vc-transcribe-tab>'
        responses = [
            self.document(xml),
            self.document("# Smart note\n"),
            {
                "ok": True,
                "data": {
                    "note_display_type": "normal",
                    "verbatim_doc_token": "verbatim123",
                },
            },
            self.document("Alice 00:00:01\nHello\n", revision=3),
        ]
        with tempfile.TemporaryDirectory() as temp_name:
            previous = Path.cwd()
            os.chdir(temp_name)
            try:
                with mock.patch.object(MODULE.shutil, "which", return_value="/fake/lark-cli"), mock.patch.object(
                    MODULE, "run_lark", side_effect=responses
                ):
                    result = MODULE.fetch(self.args())
                bundle = result["bundle"]
                self.assertEqual(bundle["transcript"]["source_kind"], "note_normal")
                self.assertEqual(bundle["transcript"]["note_id"], "note123")
            finally:
                os.chdir(previous)

    def test_note_unified_fallback_writes_plain_text(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            cwd = Path(temp_name).resolve()
            temp_dir = cwd / "bundle"
            temp_dir.mkdir()
            previous = Path.cwd()
            os.chdir(cwd)
            try:
                def fake_lark(_cli, args, command_cwd):
                    if args[:2] == ["note", "+detail"]:
                        return {
                            "ok": True,
                            "data": {"note_display_type": "unified", "verbatim_doc_token": "ignored"},
                        }
                    output = Path(args[args.index("--output") + 1])
                    (command_cwd / output).parent.mkdir(parents=True, exist_ok=True)
                    (command_cwd / output).write_text("Alice 00:00:01\nHello\n", encoding="utf-8")
                    return {"ok": True, "data": {"output": output.as_posix()}}

                with mock.patch.object(MODULE, "run_lark", side_effect=fake_lark):
                    transcript = MODULE.note_transcript(
                        note_id="note123",
                        temp_dir=temp_dir,
                        temp_relative=Path("bundle"),
                        lark_cli="/fake/lark-cli",
                        cwd=cwd,
                    )
                self.assertEqual(transcript["source_kind"], "note_unified")
                self.assertTrue((temp_dir / transcript["content_path"]).is_file())
            finally:
                os.chdir(previous)

    def test_empty_note_transcript_is_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            cwd = Path(temp_name).resolve()
            temp_dir = cwd / "bundle"
            temp_dir.mkdir()

            def fake_lark(_cli, args, command_cwd):
                if args[:2] == ["note", "+detail"]:
                    return {"ok": True, "data": {"note_display_type": "unified"}}
                output = Path(args[args.index("--output") + 1])
                (command_cwd / output).parent.mkdir(parents=True, exist_ok=True)
                (command_cwd / output).write_bytes(b"")
                return {"ok": True}

            with mock.patch.object(MODULE, "run_lark", side_effect=fake_lark):
                with self.assertRaises(MODULE.FetchError) as raised:
                    MODULE.note_transcript(
                        note_id="note123", temp_dir=temp_dir,
                        temp_relative=Path("bundle"), lark_cli="lark-cli", cwd=cwd,
                    )
            self.assertEqual(raised.exception.error_type, "incomplete_download")

    def test_revision_mismatch_stops(self) -> None:
        xml = f'<title>Meeting</title><a href="{MINUTE_URL}">Minutes</a>'
        with tempfile.TemporaryDirectory() as temp_name:
            previous = Path.cwd()
            os.chdir(temp_name)
            try:
                with mock.patch.object(MODULE.shutil, "which", return_value="/fake/lark-cli"), mock.patch.object(
                    MODULE,
                    "run_lark",
                    side_effect=[self.document(xml, revision=7), self.document("# Changed", revision=8)],
                ):
                    with self.assertRaises(MODULE.FetchError) as raised:
                        MODULE.fetch(self.args())
                self.assertEqual(raised.exception.error_type, "revision_mismatch")
            finally:
                os.chdir(previous)

    def test_permission_error_classification(self) -> None:
        error = MODULE.classify_cli_error(
            "permission deny",
            {"ok": False, "error": {"code": 2091005, "message": "denied"}},
        )
        self.assertEqual(error.error_type, "permission_denied")

    def test_overwrite_requires_hash_and_keeps_recoverable_backup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            target = root / "doc-token"
            target.mkdir()
            bundle = b'{"status":"old"}\n'
            (target / "meeting-bundle.json").write_bytes(bundle)
            (target / "old.md").write_text("old", encoding="utf-8")
            staged = root / "staged"
            staged.mkdir()
            (staged / "meeting-bundle.json").write_text(
                '{"status":"new"}\n',
                encoding="utf-8",
            )

            with self.assertRaises(MODULE.FetchError) as raised:
                MODULE.install_bundle(staged, target, True, None)
            self.assertEqual(raised.exception.error_type, "expected_hash_required")
            self.assertTrue((target / "old.md").is_file())

            digest = hashlib.sha256(bundle).hexdigest()
            backup = MODULE.install_bundle(staged, target, True, digest)
            self.assertEqual(backup, root / f"doc-token.bak.{digest[:12]}")
            self.assertTrue((backup / "old.md").is_file())
            self.assertIn(
                "new",
                (target / "meeting-bundle.json").read_text(encoding="utf-8"),
            )


if __name__ == "__main__":
    unittest.main()
