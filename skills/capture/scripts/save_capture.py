#!/usr/bin/env python3
"""Create one Capture page and verify its exact body bytes."""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from kb_runtime import resolve_vault, diary_date
from typing import Any, NoReturn


AGENT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SCHEMA = AGENT_ROOT / "config" / "knowledge-base" / "知识库Schema.json"
DEFAULT_WHITELIST = AGENT_ROOT / "config" / "knowledge-base" / "tag-whitelist.json"
CAPTURE_TYPES = {"随记", "日记"}
SAFE_TITLE_RE = re.compile(r"[^0-9A-Za-z\u3400-\u9fff-]+")
TYPE_RE = re.compile(rb"(?m)^type:\s*([^\r\n]+?)\s*$")


class CaptureError(ValueError):
    pass


def emit(payload: dict[str, Any], exit_code: int = 0) -> NoReturn:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    raise SystemExit(exit_code)


def load_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CaptureError(f"{label} unavailable: {exc}") from exc
    if not isinstance(value, dict):
        raise CaptureError(f"{label} must be a JSON object")
    return value


def page_type_spec(schema: dict[str, Any], page_type: str) -> dict[str, Any]:
    for item in schema.get("page_types", []):
        if isinstance(item, dict) and item.get("name") == page_type:
            prefixes = item.get("paths")
            if (
                not isinstance(prefixes, list)
                or not prefixes
                or not all(isinstance(prefix, str) and prefix for prefix in prefixes)
            ):
                raise CaptureError(f"page type has no paths: {page_type}")
            return item
    raise CaptureError(f"schema does not declare page type: {page_type}")


def normalize_title(title: str, page_type: str) -> tuple[str, str]:
    frontmatter_title = title.strip() or page_type
    filename_title = SAFE_TITLE_RE.sub("-", frontmatter_title).strip("-.")[:40].rstrip("-")
    return frontmatter_title, filename_title or page_type


def parse_created(value: str) -> datetime:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", value):
        raise CaptureError("created must use YYYY-MM-DDTHH:mm:ss")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except ValueError as exc:
        raise CaptureError("created must use YYYY-MM-DDTHH:mm:ss") from exc


def parse_record_date(value: str | None, created: datetime) -> datetime:
    if value is None:
        return created
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise CaptureError("record-date must use YYYY-MM-DD") from exc


def parse_requested_tags(raw: str) -> list[str]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CaptureError(f"tags-json is invalid JSON: {exc}") from exc
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise CaptureError("tags-json must be a JSON string array")
    return list(dict.fromkeys(item.strip() for item in value if item.strip()))


def unknown_tags(requested: list[str], whitelist: dict[str, Any]) -> list[str]:
    active = {
        item.get("tag")
        for item in whitelist.get("active_tags", [])
        if isinstance(item, dict)
        and item.get("status") == "active"
        and isinstance(item.get("tag"), str)
    }
    return [tag for tag in requested if tag not in active]


def ensure_within_vault(path: Path, vault_root: Path, label: str) -> Path:
    resolved = path.resolve()
    try:
        resolved.relative_to(vault_root)
    except ValueError as exc:
        raise CaptureError(f"{label} escapes vault root") from exc
    return resolved


def markdown_page_type(content: bytes) -> str | None:
    match = TYPE_RE.search(content)
    if not match:
        return None
    try:
        return match.group(1).decode("utf-8").strip().strip('"\'')
    except UnicodeDecodeError:
        return None


def normalize_replaces(value: str | None, vault_root: Path, page_type: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().replace("\\", "/")
    if cleaned.startswith("[[") and cleaned.endswith("]]"):
        cleaned = cleaned[2:-2].split("|", 1)[0].split("#", 1)[0].strip()
    relative = Path(cleaned if cleaned.endswith(".md") else f"{cleaned}.md")
    target = ensure_within_vault(vault_root / relative, vault_root, "replaces target")
    if not target.is_file():
        raise CaptureError(f"replaces target does not exist: {relative.as_posix()}")
    target_type = markdown_page_type(target.read_bytes())
    if target_type != page_type:
        raise CaptureError(
            f"replaces target type must be {page_type}, actual: {target_type or 'unknown'}"
        )
    return relative.with_suffix("").as_posix()


def frontmatter_bytes(
    *,
    page_type: str,
    created: str,
    tags: list[str],
    replaces: str | None,
    record_date: str | None = None,
) -> bytes:
    lines = [
        "---",
        f"type: {page_type}",
        f"created: {created}",
        "protected: true",
    ]
    if record_date is not None:
        lines.append(f"date: {record_date}")
    if tags:
        lines.append("tags:")
        lines.extend(f"  - {json.dumps(tag, ensure_ascii=False)}" for tag in tags)
    if replaces is not None:
        lines.extend(["replaces:", f"  - {json.dumps(f'[[{replaces}]]', ensure_ascii=False)}"])
    lines.extend(["---", ""])
    return "\n".join(lines).encode("utf-8")


def choose_target(parent: Path, base_name: str) -> Path:
    target = parent / base_name
    counter = 2
    while target.exists():
        target = parent / f"{Path(base_name).stem}-{counter}.md"
        counter += 1
    return target


def atomic_create(target: Path, content: bytes) -> None:
    file_descriptor, temporary_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    temporary = Path(temporary_name)
    linked = False
    try:
        with os.fdopen(file_descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, target)
        linked = True
        temporary.unlink()
        directory_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        temporary.unlink(missing_ok=True)
        if linked:
            target.unlink(missing_ok=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault-root", type=Path)
    parser.add_argument("--schema", default=DEFAULT_SCHEMA, type=Path)
    parser.add_argument("--whitelist", default=DEFAULT_WHITELIST, type=Path)
    parser.add_argument("--body-file", required=True, type=Path)
    parser.add_argument("--type", required=True, choices=sorted(CAPTURE_TYPES))
    parser.add_argument("--title", required=True)
    parser.add_argument("--created", required=True)
    parser.add_argument("--record-date")
    parser.add_argument("--tags-json", default="[]")
    parser.add_argument("--replaces")
    args = parser.parse_args()

    page_relative: str | None = None
    phase = "preflight"
    accepted_tags: list[str] = []
    warned_tags: list[str] = []
    tag_validation_error: str | None = None
    write_verified = False
    try:
        vault_root = resolve_vault(args.vault_root)
        if not vault_root.is_dir():
            raise CaptureError("vault-root must be a directory")
        body = args.body_file.expanduser().read_bytes()
        body.decode("utf-8")
        if not body:
            raise CaptureError("body must not be empty")
        schema = load_json(args.schema.expanduser(), "schema")
        spec = page_type_spec(schema, args.type)
        created = parse_created(args.created)
        record_date = diary_date(created, args.record_date) if args.type == "日记" else parse_record_date(args.record_date, created)
        _, filename_title = normalize_title(args.title, args.type)
        accepted_tags = parse_requested_tags(args.tags_json)
        if accepted_tags:
            try:
                warned_tags = unknown_tags(
                    accepted_tags, load_json(args.whitelist.expanduser(), "tag whitelist")
                )
            except CaptureError as exc:
                tag_validation_error = str(exc)
        replaces = normalize_replaces(args.replaces, vault_root, args.type)
        prefix = spec["paths"][0]
        relative_parent = (
            Path(prefix) / f"{record_date:%Y}" / f"{record_date:%Y-%m}"
            if args.type == "随记"
            else Path(prefix) / f"{record_date:%Y}"
        )
        parent = ensure_within_vault(vault_root / relative_parent, vault_root, "target directory")
        parent.mkdir(parents=True, exist_ok=True)
        filename_date = record_date if args.type == "日记" else created
        target = choose_target(parent, f"{filename_date:%Y%m%d}-{created:%H%M%S}-{filename_title}.md")
        frontmatter = frontmatter_bytes(
            page_type=args.type,
            created=args.created,
            tags=accepted_tags,
            replaces=replaces,
            record_date=f"{record_date:%Y-%m-%d}" if args.type == "日记" else None,
        )
        phase = "write"
        atomic_create(target, frontmatter + body)
        page_relative = target.relative_to(vault_root).as_posix()
        phase = "verify"
        written = target.read_bytes()
        if not written.startswith(frontmatter):
            raise CaptureError("written Frontmatter differs from prepared Frontmatter")
        written_body = written[len(frontmatter) :]
        if written_body != body:
            raise CaptureError(
                "written body differs from prepared body"
            )
        write_verified = True
        phase = "complete"
        emit(
            {
                "status": "completed",
                "path": page_relative,
                "body_bytes": len(body),
                "write_verified": write_verified,
                "tags": accepted_tags,
                "tags_not_in_whitelist": warned_tags,
                "tag_validation_error": tag_validation_error,
                "replaces": replaces,
                "phase": phase,
            }
        )
    except (OSError, UnicodeError, ValueError, CaptureError) as exc:
        emit(
            {
                "status": "partial" if page_relative is not None else "failed",
                "path": page_relative,
                "write_verified": write_verified,
                "phase": phase,
                "error": str(exc),
            },
            1,
        )


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    from kb_runtime import activate_timezone
    activate_timezone()
    raise SystemExit(main())
