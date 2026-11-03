#!/usr/bin/env python3
"""Delete all external-ASR temporary artifacts after formal ingestion verification."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any


class CleanupError(RuntimeError):
    pass


FORMAL_TRANSCRIPT_MARKER = "## 完整逐字稿（原样）\n".encode("utf-8")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CleanupError(f"无法读取 JSON：{path}: {exc}") from exc
    if not isinstance(value, dict):
        raise CleanupError(f"JSON 顶层必须是对象：{path}")
    return value


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def inside(root: Path, value: str) -> Path:
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise CleanupError("Bundle 路径必须是知识库内相对路径")
    path = (root / relative).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise CleanupError("Bundle 路径越过知识库") from exc
    return path


def formal_transcript_payload(path: Path, expected_bytes: int, expected_sha: str) -> bytes:
    """Return the protected transcript payload from a raw page or a plain transcript."""
    content = path.read_bytes()
    if len(content) == expected_bytes and hashlib.sha256(content).hexdigest() == expected_sha:
        return content
    if content.count(FORMAL_TRANSCRIPT_MARKER) != 1:
        raise CleanupError("正式逐字稿缺少唯一的“完整逐字稿（原样）”正文段")
    payload = content.split(FORMAL_TRANSCRIPT_MARKER, 1)[1]
    if len(payload) != expected_bytes or hashlib.sha256(payload).hexdigest() != expected_sha:
        raise CleanupError("正式逐字稿正文与 external_asr Transcript 的字节数或 SHA-256 不一致")
    return payload


def cleanup_original_source(vault: Path, manifest: dict[str, Any]) -> str | None:
    source = manifest.get("source") or {}
    if source.get("kind") != "local" or not source.get("cleanup_allowed"):
        return None
    raw = source.get("source")
    if not isinstance(raw, str) or not raw:
        raise CleanupError("external_asr Manifest 缺少本地原始录音路径")
    path = Path(raw)
    if not path.is_absolute() or path.is_symlink():
        raise CleanupError("本地原始录音路径必须是知识库内的绝对非符号链接路径")
    resolved = path.resolve(strict=False)
    try:
        resolved.relative_to(vault)
    except ValueError as exc:
        raise CleanupError("本地原始录音不在知识库内，停止自动清理") from exc
    if not resolved.exists():
        return None
    if not resolved.is_file():
        raise CleanupError("本地原始录音路径不是普通文件")
    expected_bytes = source.get("bytes")
    expected_sha = source.get("sha256")
    if resolved.stat().st_size != expected_bytes or sha256_file(resolved) != expected_sha:
        raise CleanupError("本地原始录音已变化，停止自动清理")
    resolved.unlink()
    return str(resolved)


def cleanup(
    vault_root: Path,
    meeting_bundle_path: Path,
    formal_transcript: Path,
    *,
    payload_verified: bool = False,
) -> dict[str, Any]:
    vault = vault_root.expanduser().resolve(strict=True)
    meeting_path = meeting_bundle_path.expanduser().resolve(strict=True)
    formal = formal_transcript.expanduser().resolve(strict=True)
    for label, path in (("会议 Bundle", meeting_path), ("正式逐字稿", formal)):
        try:
            path.relative_to(vault)
        except ValueError as exc:
            raise CleanupError(f"{label} 必须位于知识库内") from exc
    meeting = read_json(meeting_path)
    transcript = meeting.get("transcript") or {}
    if transcript.get("source_kind") != "external_asr" or not transcript.get("recording_cleanup_pending"):
        raise CleanupError("会议 Bundle 没有待清理的 external_asr 录音")
    expected_sha = str(transcript.get("sha256") or "")
    expected_bytes = transcript.get("bytes")
    if not isinstance(expected_bytes, int) or expected_bytes < 0:
        raise CleanupError("会议 Bundle 中的 Transcript 字节数无效")
    if not payload_verified:
        formal_transcript_payload(formal, expected_bytes, expected_sha)
    external_bundle = inside(vault, str(transcript.get("external_bundle_path") or ""))
    manifest_path = external_bundle / "manifest.json"
    manifest = read_json(manifest_path)
    if manifest.get("status") != "completed" or not (manifest.get("source") or {}).get("cleanup_allowed"):
        raise CleanupError("external_asr Manifest 尚未允许清理原始录音")
    artifact = (manifest.get("artifacts") or {}).get("transcript") or {}
    asr_transcript = inside(external_bundle, str(artifact.get("path") or ""))
    if asr_transcript.stat().st_size != expected_bytes or sha256_file(asr_transcript) != expected_sha:
        raise CleanupError("external_asr Bundle 自身已变化，停止清理")
    cleaned_source = cleanup_original_source(vault, manifest)
    try:
        external_bundle.relative_to(vault / ".临时")
    except ValueError as exc:
        raise CleanupError("external_asr Bundle 不在知识库 .临时 目录内，停止自动清理") from exc
    if external_bundle.is_symlink() or not external_bundle.is_dir():
        raise CleanupError("external_asr Bundle 必须是普通临时目录")
    shutil.rmtree(external_bundle)
    cleaned_at = datetime.now().astimezone().isoformat(timespec="seconds")
    transcript["recording_cleanup_pending"] = False
    transcript["recording_cleaned_at"] = cleaned_at
    transcript["temporary_artifacts_cleanup_complete"] = True
    transcript["external_bundle_cleaned_at"] = cleaned_at
    meeting["transcript"] = transcript
    atomic_json(meeting_path, meeting)
    return {
        "status": "completed",
        "meeting_bundle": str(meeting_path),
        "external_bundle": str(external_bundle),
        "cleaned_source": cleaned_source,
        "cleaned_external_bundle": str(external_bundle),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault-root", required=True, type=Path)
    parser.add_argument("--meeting-bundle", required=True, type=Path)
    parser.add_argument("--formal-transcript", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = cleanup(args.vault_root, args.meeting_bundle, args.formal_transcript)
    except (CleanupError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    from kb_runtime import activate_timezone
    activate_timezone()
    raise SystemExit(main())
