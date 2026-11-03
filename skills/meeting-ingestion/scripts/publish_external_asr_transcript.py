#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path


def fingerprint(path: Path) -> tuple[str, int]:
    data = path.read_bytes()
    return hashlib.sha256(data).hexdigest(), len(data)


def vault_path(vault: Path, relative: str) -> Path:
    target = (vault / relative).resolve()
    try:
        target.relative_to(vault.resolve())
    except ValueError as exc:
        raise ValueError("output path must stay inside the vault") from exc
    return target


def parse_speaker(value: str) -> tuple[str, str, str]:
    label, separator, identity = value.partition("=")
    if not separator or not label or not identity:
        raise argparse.ArgumentTypeError("speaker must be LABEL=IDENTITY|NOTE")
    name, _, note = identity.partition("|")
    if not name:
        raise argparse.ArgumentTypeError("speaker identity cannot be empty")
    return label, name, note


def yaml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def format_time(milliseconds: int) -> str:
    seconds, ms = divmod(milliseconds, 1000)
    minutes, sec = divmod(seconds, 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours:02d}:{minute:02d}:{sec:02d}.{ms:03d}"


def format_duration(milliseconds: int) -> str:
    total_seconds = max(0, round(milliseconds / 1000))
    minutes, seconds = divmod(total_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分 {seconds} 秒"
    return f"{minutes} 分 {seconds} 秒"


def atomic_create(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(f"refusing to overwrite existing page: {path}")
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temp_path, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description="Publish a validated external-ASR transcript as a protected source page.")
    parser.add_argument("--vault-root", required=True)
    parser.add_argument("--meeting-bundle", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--source-title")
    parser.add_argument("--recorded-start")
    parser.add_argument("--recorded-end")
    parser.add_argument("--duration")
    parser.add_argument("--queue-item-key")
    parser.add_argument("--speaker", action="append", type=parse_speaker, required=True)
    args = parser.parse_args()

    vault = Path(args.vault_root).expanduser().resolve(strict=True)
    bundle_path = vault_path(vault, args.meeting_bundle)
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    transcript_meta = bundle["transcript"]
    if transcript_meta.get("source_kind") != "external_asr":
        raise ValueError("meeting Bundle is not an external_asr source")
    bundle_dir = bundle_path.parent
    transcript_path = (bundle_dir / transcript_meta["content_path"]).resolve()
    manifest_path = (bundle_dir / transcript_meta["manifest_path"]).resolve()
    transcript_path.relative_to(bundle_dir.resolve())
    manifest_path.relative_to(bundle_dir.resolve())
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") != "completed":
        raise ValueError("external ASR manifest is not completed")
    artifacts = manifest.get("artifacts") or {}
    verified_artifacts: dict[str, Path] = {}
    for key in ("transcript", "segments", "provider_response"):
        artifact = artifacts.get(key) or {}
        relative = artifact.get("path")
        if not isinstance(relative, str) or not relative:
            raise ValueError(f"external ASR manifest is missing {key}")
        path = (manifest_path.parent / relative).resolve()
        path.relative_to(manifest_path.parent.resolve())
        artifact_digest, artifact_size = fingerprint(path)
        if artifact_digest != artifact.get("sha256") or artifact_size != artifact.get("bytes"):
            raise ValueError(f"external ASR {key} fingerprint mismatch")
        verified_artifacts[key] = path
    if verified_artifacts["transcript"] != transcript_path:
        raise ValueError("meeting Bundle and external ASR manifest disagree on transcript path")
    segments_path = verified_artifacts["segments"]
    digest, size = fingerprint(transcript_path)
    if digest != transcript_meta.get("sha256") or size != transcript_meta.get("bytes"):
        raise ValueError("transcript fingerprint does not match meeting Bundle")
    segments = json.loads(segments_path.read_text(encoding="utf-8"))
    if not isinstance(segments, list):
        raise ValueError("segments.json must contain a list")

    confirmed = {label: (name, note) for label, name, note in args.speaker}
    observed = sorted({str(item.get("speaker_id")) for item in segments if item.get("speaker_id") is not None})
    if set(observed) != set(confirmed):
        raise ValueError(f"speaker mapping mismatch: observed={observed}, confirmed={sorted(confirmed)}")
    rows = []
    for label in observed:
        matching = [item for item in segments if str(item.get("speaker_id")) == label]
        begin = min(int(item.get("begin_ms", 0)) for item in matching)
        end = max(int(item.get("end_ms", 0)) for item in matching)
        name, note = confirmed[label]
        rows.append(f"| {label}（{format_time(begin)}–{format_time(end)}，共 {len(matching)} 段） | {name} | {note} |")

    now = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S")
    minute_token = str(bundle.get("minute_token") or transcript_meta.get("minute_token") or "")
    source_url = str(bundle.get("entry_url") or transcript_meta.get("source_url") or "")
    source_title = str(
        args.source_title or bundle.get("source_title") or transcript_meta.get("source_title") or ""
    )
    recorded_start = str(
        args.recorded_start or bundle.get("recorded_start") or transcript_meta.get("recorded_start") or ""
    )
    recorded_end = str(
        args.recorded_end or bundle.get("recorded_end") or transcript_meta.get("recorded_end") or ""
    )
    # Preserve source precision, offsets and notes; only normalize the separator.
    recorded_start = re.sub(r"(\d{4}-\d{2}-\d{2})(?:[ \t]+|t)(?=\d{2}:\d{2})", r"\1T", recorded_start)
    recorded_end = re.sub(r"(\d{4}-\d{2}-\d{2})(?:[ \t]+|t)(?=\d{2}:\d{2})", r"\1T", recorded_end)
    duration_ms = bundle.get("duration_ms") or transcript_meta.get("duration_ms")
    duration = str(args.duration or bundle.get("duration") or transcript_meta.get("duration") or "")
    if not duration and isinstance(duration_ms, int):
        duration = format_duration(duration_ms)
    queue_item_key = str(
        args.queue_item_key or bundle.get("queue_item_key") or transcript_meta.get("queue_item_key") or ""
    )
    required_metadata = {
        "minute_token": minute_token,
        "source_url": source_url,
        "source_title": source_title,
        "recorded_start": recorded_start,
        "recorded_end": recorded_end,
        "duration": duration,
        "queue_item_key": queue_item_key,
    }
    missing = sorted(key for key, value in required_metadata.items() if not value)
    if missing:
        raise ValueError(f"meeting Bundle is missing required source metadata: {', '.join(missing)}")
    source_metadata = json.dumps({
        "source_title": source_title,
        "source_kind": "external_asr",
        "transcript_sha256": digest,
        "transcript_bytes": size,
    }, ensure_ascii=False, indent=2)
    header = "\n".join([
        "---",
        "type: 逐字稿",
        "protected: true",
        f"created: {now}",
        f"recorded_start: {yaml_string(recorded_start)}",
        f"recorded_end: {yaml_string(recorded_end)}",
        "source_platform: 飞书妙记",
        f"source_url: {yaml_string(source_url)}",
        f"minute_token: {minute_token}",
        "---",
        "",
        f"# {args.title}",
        "",
        "> 本页保存从飞书妙记原始录音生成的完整外部 ASR 逐字稿。下方“说话人映射”来自对话证据、库内身份信息及用户确认；“完整逐字稿”保持转录 Bundle 原样，受保护且不自动改写。",
        "",
        "## 来源信息",
        "",
        f"- 录音时间：{recorded_start}–{recorded_end}",
        f"- 时长：{duration}",
        f"- 飞书原始标题：{source_title}",
        f"- 原始链接：{source_url}",
        f"- 转录：{transcript_meta.get('provider')} / {transcript_meta.get('model')}",
        "",
        "## 说话人映射",
        "",
        "| 原始标签/时间段 | 用户确认身份 | 别名与说明 |",
        "|---|---|---|",
        *rows,
        "",
        "## 来源校验元数据",
        "",
        "```json",
        source_metadata,
        "```",
        "",
        "## 完整逐字稿（原样）",
        "",
    ])
    output = vault_path(vault, args.output)
    content = header.encode("utf-8") + transcript_path.read_bytes()
    if not content.endswith(b"\n"):
        content += b"\n"
    atomic_create(output, content)
    output_digest, output_size = fingerprint(output)
    print(json.dumps({
        "ok": True,
        "output": output.relative_to(vault).as_posix(),
        "sha256": output_digest,
        "bytes": output_size,
        "transcript_sha256": digest,
        "transcript_bytes": size,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    from kb_runtime import activate_timezone
    activate_timezone()
    raise SystemExit(main())
