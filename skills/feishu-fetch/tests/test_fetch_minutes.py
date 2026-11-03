from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/fetch_minutes.py"
SPEC = importlib.util.spec_from_file_location("fetch_minutes", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class FetchMinutesTests(unittest.TestCase):
    def test_reuses_bundle_under_explicit_vault_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault_root = Path(temp_name).resolve()
            target = vault_root / "staging/obc123"
            target.mkdir(parents=True)
            transcript = b"Speaker 1 00:00:01\nHello\n"
            (target / "transcript.txt").write_bytes(transcript)
            (target / "speakers.json").write_text('{"speakers": [{"id": "s1"}]}\n', encoding="utf-8")
            (target / "detail.json").write_text("{}\n", encoding="utf-8")
            manifest = {
                "schema_version": 1,
                "resource_type": "minutes",
                "status": "downloaded",
                "transcript_sha256": hashlib.sha256(transcript).hexdigest(),
                "transcript_bytes": len(transcript),
            }
            (target / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False),
                encoding="utf-8",
            )
            args = argparse.Namespace(
                url="https://example.feishu.cn/minutes/obc123",
                vault_root=str(vault_root),
                output_root="staging",
                overwrite=False,
                lark_cli="missing-lark-cli",
            )

            result = MODULE.fetch(args)

            self.assertEqual(result["status"], "reused")
            self.assertEqual(result["manifest_path"], "staging/obc123/manifest.json")

    def test_rejects_relative_vault_root(self) -> None:
        args = argparse.Namespace(
            url="https://example.feishu.cn/minutes/obc123",
            vault_root="relative-vault",
            output_root="staging",
            overwrite=False,
            lark_cli="missing-lark-cli",
        )

        with self.assertRaises(MODULE.FetchError) as raised:
            MODULE.fetch(args)

        self.assertEqual(raised.exception.error_type, "vault_unavailable")

    def test_download_success_uses_only_mocked_lark(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault_root = Path(temp_name).resolve()
            args = argparse.Namespace(
                url="https://example.feishu.cn/minutes/obc123",
                vault_root=str(vault_root),
                output_root="staging",
                overwrite=False,
                lark_cli="lark-cli",
            )
            calls = 0

            def fake_run(_cli: str, command: list[str], cwd: Path) -> dict:
                nonlocal calls
                calls += 1
                if calls == 1:
                    return {"ok": True, "data": {"minute": {"title": "Mock"}}}
                if calls == 2:
                    output = Path(command[command.index("--output-dir") + 1])
                    transcript = cwd / output / "transcript.txt"
                    transcript.parent.mkdir(parents=True, exist_ok=True)
                    transcript.write_text("Speaker 1 00:00:01\nHello\n", encoding="utf-8")
                    return {
                        "ok": True,
                        "data": {
                            "minutes": [
                                {
                                    "title": "Mock",
                                    "note_id": "note1",
                                    "artifacts": {"transcript_file": output.joinpath("transcript.txt").as_posix()},
                                }
                            ]
                        },
                    }
                return {"ok": True, "data": {"speakers": [{"id": "s1", "name": "Speaker 1"}]}}

            with mock.patch.object(MODULE.shutil, "which", return_value="/mock/lark-cli"), mock.patch.object(
                MODULE, "run_lark", side_effect=fake_run
            ):
                result = MODULE.fetch(args)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(calls, 3)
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
            self.assertIsNotNone(MODULE.reusable_manifest(vault_root / "staging/obc123"))

    def test_permission_failure_is_classified_without_network(self) -> None:
        error = MODULE.classify_cli_error(
            "permission deny",
            {"ok": False, "error": {"code": 2091005, "message": "denied"}},
        )
        self.assertEqual(error.error_type, "permission_denied")

    def test_missing_speakers_fails(self) -> None:
        with self.assertRaises(MODULE.FetchError) as raised:
            MODULE.required_speakers({"ok": True, "data": {"speakers": []}})
        self.assertEqual(raised.exception.error_type, "speaker_missing")

    def test_incomplete_attachment_bundle_is_not_reusable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            target = Path(temp_name)
            transcript = b"hello"
            (target / "transcript.txt").write_bytes(transcript)
            (target / "speakers.json").write_text('{"speakers": [{"id": "s1"}]}', encoding="utf-8")
            (target / "manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "resource_type": "minutes",
                        "status": "downloaded",
                        "transcript_sha256": hashlib.sha256(transcript).hexdigest(),
                        "transcript_bytes": len(transcript),
                    }
                ),
                encoding="utf-8",
            )
            self.assertIsNone(MODULE.reusable_manifest(target))

    def test_incomplete_existing_bundle_stops_before_cli(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            vault_root = Path(temp_name).resolve()
            target = vault_root / "staging/obc123"
            target.mkdir(parents=True)
            (target / "transcript.txt").write_text("partial", encoding="utf-8")
            args = argparse.Namespace(
                url="https://example.feishu.cn/minutes/obc123",
                vault_root=str(vault_root),
                output_root="staging",
                overwrite=False,
                lark_cli="missing-lark-cli",
            )
            with self.assertRaises(MODULE.FetchError) as raised:
                MODULE.fetch(args)
            self.assertEqual(raised.exception.error_type, "incomplete_download")

    def test_overwrite_requires_hash_and_keeps_recoverable_backup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            target = root / "obc123"
            target.mkdir()
            manifest = b'{"status":"old"}\n'
            (target / "manifest.json").write_bytes(manifest)
            (target / "old.txt").write_text("old", encoding="utf-8")
            staged = root / "staged"
            staged.mkdir()
            (staged / "manifest.json").write_text('{"status":"new"}\n', encoding="utf-8")

            with self.assertRaises(MODULE.FetchError) as raised:
                MODULE.install_bundle(
                    staged,
                    target,
                    overwrite=True,
                    expected_manifest_sha256=None,
                )
            self.assertEqual(raised.exception.error_type, "expected_hash_required")
            self.assertTrue((target / "old.txt").is_file())

            digest = hashlib.sha256(manifest).hexdigest()
            backup = MODULE.install_bundle(
                staged,
                target,
                overwrite=True,
                expected_manifest_sha256=digest,
            )
            self.assertEqual(backup, root / f"obc123.bak.{digest[:12]}")
            self.assertTrue((backup / "old.txt").is_file())
            self.assertIn("new", (target / "manifest.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
