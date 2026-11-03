#!/usr/bin/env python3
"""Validate an in-app-browser Minutes download and attach it to the sync queue."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any


AGENT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_QUEUE = Path(".local/sync-feishu-recordings/sync-queue.json")
TOKEN_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
ITEM_STATUSES = (
    "pending",
    "staged",
    "awaiting_browser_login",
    "awaiting_transcription_confirmation",
    "awaiting_speaker_confirmation",
    "completed",
    "reused",
    "partial",
    "blocked",
)


class StageError(RuntimeError):
    pass


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def inside(root: Path, relative: Path) -> Path:
    if relative.is_absolute() or ".." in relative.parts:
        raise StageError("队列路径必须是知识库内相对路径")
    target = (root / relative).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise StageError("队列路径越过知识库") from exc
    return target


def agent_queue(relative: Path) -> Path:
    if relative.is_absolute() or ".." in relative.parts:
        raise StageError("队列路径必须是 Agent 根目录内相对路径")
    target = (AGENT_ROOT / relative).resolve()
    state_root = (AGENT_ROOT / DEFAULT_QUEUE.parent).resolve()
    try:
        target.relative_to(state_root)
    except ValueError as exc:
        raise StageError("队列路径必须位于 项目 .local/sync-feishu-recordings") from exc
    return target


def read_queue(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StageError(f"无法读取同步队列：{exc}") from exc
    if not isinstance(value, dict) or value.get("schema_version") != 2:
        raise StageError("同步队列 schema 不受支持")
    return value


def probe(path: Path) -> dict[str, Any]:
    executable = shutil.which("ffprobe")
    if not executable:
        raise StageError("缺少 ffprobe，无法验证浏览器下载的录音")
    process = subprocess.run(
        [
            executable,
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=channels,codec_name:format=duration,format_name",
            "-of",
            "json",
            str(path),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if process.returncode != 0:
        raise StageError("浏览器下载文件无法被 ffprobe 解析")
    try:
        payload = json.loads(process.stdout)
        stream = payload["streams"][0]
        fmt = payload.get("format", {})
        duration = float(fmt.get("duration") or 0)
        channels = int(stream.get("channels") or 0)
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise StageError("浏览器下载文件没有可解析的音轨") from exc
    if duration <= 0 or channels <= 0:
        raise StageError("浏览器下载文件的音轨时长或声道无效")
    return {
        "duration_seconds": duration,
        "channels": channels,
        "codec": str(stream.get("codec_name") or "unknown"),
        "format": str(fmt.get("format_name") or path.suffix.lstrip(".")),
    }


def atomic_queue(path: Path, payload: dict[str, Any], expected_sha: str) -> None:
    if sha256_file(path) != expected_sha:
        raise StageError("同步队列已被并发修改")
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def finalize_queue(queue: dict[str, Any]) -> None:
    items = queue.get("items", [])
    counts = {status: 0 for status in ITEM_STATUSES}
    for item in items:
        status = item.get("status")
        if status in counts:
            counts[status] += 1
    counts["total"] = len(items)
    queue["counts"] = counts
    statuses = {item.get("status") for item in items}
    queue["status"] = (
        "partial"
        if statuses - {"completed", "reused"}
        else "completed" if items else "skipped"
    )
    confirmation_order = (
        ("awaiting_browser_login", "browser_login"),
        ("awaiting_transcription_confirmation", "transcription_provider"),
        ("awaiting_speaker_confirmation", "speaker_identity"),
    )
    queue["next_confirmation"] = None
    for status, kind in confirmation_order:
        item = next((value for value in items if value.get("status") == status), None)
        if item:
            queue["next_confirmation"] = {
                "item_key": item.get("item_key"),
                "minute_token": item.get("minute_token"),
                "doc_token": item.get("doc_token"),
                "title": item.get("title"),
                "source_url": item.get("source_url"),
                "kind": kind,
            }
            break


def stage(vault_root: Path, queue_relative: Path, item_key: str, input_path: Path) -> dict[str, Any]:
    vault = vault_root.expanduser().resolve(strict=True)
    if not vault.is_dir():
        raise StageError("知识库根目录无效")
    queue_path = agent_queue(queue_relative)
    expected_queue_sha = sha256_file(queue_path)
    queue = read_queue(queue_path)
    item = next((value for value in queue.get("items", []) if value.get("item_key") == item_key), None)
    if not isinstance(item, dict):
        raise StageError(f"队列项目不存在：{item_key}")
    if item.get("transcript_strategy") != "browser_recording_asr":
        raise StageError("队列项目未声明 browser_recording_asr")
    if item.get("status") in {"completed", "reused", "partial", "blocked"}:
        raise StageError(f"队列项目状态不允许暂存录音：{item.get('status')}")
    token = str(item.get("minute_token") or "")
    if not token or any(character not in TOKEN_CHARS for character in token):
        raise StageError("队列项目缺少合法 minute_token")

    source = input_path.expanduser()
    if not source.is_absolute() or source.is_symlink():
        raise StageError("--input 必须是绝对、非符号链接文件路径")
    source = source.resolve(strict=True)
    if not source.is_file() or source.stat().st_size == 0:
        raise StageError("浏览器下载文件不存在或为空")
    media_probe = probe(source)
    digest = sha256_file(source)
    size = source.stat().st_size
    suffix = source.suffix.lower() if source.suffix and len(source.suffix) <= 10 else ".media"
    relative_recording = Path(".临时/飞书下载/meetings") / token / f"recording{suffix}"
    destination = inside(vault, relative_recording)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if not destination.is_file() or destination.stat().st_size != size or sha256_file(destination) != digest:
            raise StageError("目标录音已存在且内容不同，停止覆盖")
    elif source == destination:
        pass
    else:
        shutil.move(str(source), str(destination))
    if destination.stat().st_size != size or sha256_file(destination) != digest:
        raise StageError("录音移入项目临时目录后校验失败")

    provider = item.get("transcription_provider")
    mode = item.get("transcription_mode")
    if bool(provider) != bool(mode):
        raise StageError("Provider 与 mode 必须同时存在或同时缺失")
    item["media_acquisition"] = {
        "method": "in_app_browser",
        "source_url": item.get("source_url"),
        "recording_path": relative_recording.as_posix(),
        "bytes": size,
        "sha256": digest,
        "probe": media_probe,
        "staged_at": now_iso(),
    }
    item["status"] = "staged" if provider and mode else "awaiting_transcription_confirmation"
    item["message"] = "内置浏览器原始录音已验证并暂存"
    item["updated_at"] = now_iso()
    queue["updated_at"] = now_iso()
    finalize_queue(queue)
    atomic_queue(queue_path, queue, expected_queue_sha)
    return {
        "status": item["status"],
        "item_key": item_key,
        "recording_path": relative_recording.as_posix(),
        "bytes": size,
        "sha256": digest,
        "probe": media_probe,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault-root", required=True, type=Path)
    parser.add_argument("--queue", default=DEFAULT_QUEUE, type=Path)
    parser.add_argument("--item-key", required=True)
    parser.add_argument("--input", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = stage(args.vault_root, args.queue, args.item_key, args.input)
    except (OSError, StageError) as exc:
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
