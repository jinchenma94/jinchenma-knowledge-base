#!/usr/bin/env python3
"""Attach verified Feishu provenance to an existing protected teaching transcript."""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml


TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class LinkError(RuntimeError):
    pass


def inside(vault: Path, relative: str) -> Path:
    value = Path(relative)
    if value.is_absolute() or ".." in value.parts:
        raise LinkError("路径必须是知识库内相对路径")
    path = (vault / value).resolve()
    try:
        path.relative_to(vault)
    except ValueError as exc:
        raise LinkError("路径越过知识库范围") from exc
    return path


def read_page(path: Path) -> tuple[dict[str, Any], list[str], str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LinkError(f"无法读取文件：{path}") from exc
    if not text.startswith("---\n"):
        raise LinkError("文件缺少 Frontmatter")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise LinkError("Frontmatter 未闭合")
    frontmatter = text[4:end].splitlines(keepends=True)
    try:
        metadata = yaml.safe_load("".join(frontmatter)) or {}
    except yaml.YAMLError as exc:
        raise LinkError("Frontmatter YAML 无法解析") from exc
    if not isinstance(metadata, dict):
        raise LinkError("Frontmatter 必须是对象")
    return metadata, frontmatter, text[end + 5 :]


def wiki_stems(values: Any) -> set[str]:
    if not isinstance(values, list):
        return set()
    stems: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        match = re.fullmatch(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]", value.strip())
        if match:
            stems.add(Path(match.group(1)).name)
    return stems


def atomic_write(path: Path, content: str) -> None:
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temp.exists():
            temp.unlink()


def link(
    vault_root: Path,
    transcript_relative: str,
    event_relative: str,
    doc_token: str,
    minute_token: str,
    note_id: str,
    source_url: str,
    *,
    allow_protected_metadata: bool = False,
) -> dict[str, str]:
    if not all(TOKEN_RE.fullmatch(value) for value in (doc_token, minute_token, note_id)):
        raise LinkError("飞书 doc_token、minute_token 和 note_id 必须是有效稳定标识")
    parsed_url = urlparse(source_url)
    host = (parsed_url.hostname or "").lower()
    if parsed_url.scheme != "https" or not (host == "feishu.cn" or host.endswith(".feishu.cn") or host == "larksuite.com" or host.endswith(".larksuite.com")):
        raise LinkError("飞书来源 URL 必须为 HTTPS")
    vault = vault_root.expanduser().resolve(strict=True)
    transcript = inside(vault, transcript_relative)
    event = inside(vault, event_relative)
    if not transcript.is_file() or not event.is_file():
        raise LinkError("课程逐字稿或授课页不存在")
    transcript_meta, frontmatter, body = read_page(transcript)
    event_meta, _, _ = read_page(event)
    if transcript_meta.get("type") != "逐字稿" or not transcript_relative.startswith("12-逐字稿/12-授课/"):
        raise LinkError("目标不是课程逐字稿")
    if event_meta.get("type") != "授课":
        raise LinkError("目标不是授课页")
    if transcript.stem not in wiki_stems(event_meta.get("derived_from")):
        raise LinkError("授课页未以 derived_from 关联该课程逐字稿")
    values = {
        "doc_token": doc_token,
        "minute_token": minute_token,
        "note_id": note_id,
        "source_url": source_url,
    }
    for key, value in values.items():
        existing = transcript_meta.get(key)
        if existing is not None and str(existing) != value:
            raise LinkError(f"已有冲突的 {key}，停止覆盖")
    missing = [(key, value) for key, value in values.items() if transcript_meta.get(key) is None]
    if missing:
        if transcript_meta.get("protected") is True and not allow_protected_metadata:
            raise LinkError("原件元数据受保护；仅在用户明确授权补齐来源时使用 --allow-protected-metadata")
        additions = "".join(f'{key}: "{value}"\n' for key, value in missing)
        frontmatter_text = "".join(frontmatter)
        if frontmatter_text and not frontmatter_text.endswith("\n"):
            frontmatter_text += "\n"
        atomic_write(transcript, "---\n" + frontmatter_text + additions + "---\n" + body)
    return {
        "status": "reused" if not missing else "completed",
        "transcript": transcript.relative_to(vault).as_posix(),
        "event": event.relative_to(vault).as_posix(),
        "doc_token": doc_token,
        "minute_token": minute_token,
        "note_id": note_id,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault-root", required=True, type=Path)
    parser.add_argument("--transcript", required=True)
    parser.add_argument("--event", required=True)
    parser.add_argument("--doc-token", required=True)
    parser.add_argument("--minute-token", required=True)
    parser.add_argument("--note-id", required=True)
    parser.add_argument("--source-url", required=True)
    parser.add_argument("--allow-protected-metadata", action="store_true", help="仅用于用户明确授权的来源元数据补齐；不允许改正文或覆盖已有来源")
    args = parser.parse_args()
    try:
        result = link(
            args.vault_root, args.transcript, args.event, args.doc_token,
            args.minute_token, args.note_id, args.source_url,
            allow_protected_metadata=args.allow_protected_metadata,
        )
    except LinkError as exc:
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
