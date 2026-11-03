#!/usr/bin/env python3
"""Discover Feishu AI notes and owned Minutes newer than complete local chains."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from kb_runtime import settings, resolve_vault, atomic_json, timezone_name
from zoneinfo import ZoneInfo
from typing import Any, Iterable

try:
    import yaml
except ModuleNotFoundError:  # The documented python3 entrypoint must work without PyYAML.
    yaml = None


AGENT_ROOT = Path(__file__).resolve().parents[3]
SYNC_QUEUE_RELATIVE = Path(".local/sync-feishu-recordings/sync-queue.json")
USER_EXCLUSIONS_RELATIVE = Path(".local/sync-feishu-recordings/user-exclusions.json")
DEFAULT_USER_EXCLUSIONS = AGENT_ROOT / USER_EXCLUSIONS_RELATIVE
SYNC_LEDGER_RELATIVE = Path(".local/sync-feishu-recordings/sync-ledger.json")
DEFAULT_SYNC_LEDGER = AGENT_ROOT / SYNC_LEDGER_RELATIVE
TRANSCRIPT_ROOT = Path("12-逐字稿")
SMART_NOTE_ROOT = Path("14-收藏/15-文档/飞书智能纪要")
PERSONAL_THOUGHT_ROOT = Path("10-随记")
# Written by meeting-ingestion/scripts/route_personal_thought.py.
PERSONAL_THOUGHT_MARKER = "\nsource: 飞书录音\n".encode("utf-8")
STRUCTURED_DIRS = (Path("20-交流/11-会议"), Path("20-交流/10-交谈"), Path("20-交流/12-授课"))
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
SOURCE_METADATA_BLOCK_RE = re.compile(
    "(?m)^## 来源校验元数据\n\n```json\n.*?\n```\n\n".encode("utf-8"), re.DOTALL
)
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")
NOTE_ID_RE = re.compile(
    r"<vc-transcribe-tab\b[^>]*\bvc-node-id=[\"']([A-Za-z0-9_-]+)[\"']",
    re.IGNORECASE,
)
MINUTES_URL_RE = re.compile(
    r"https://[^\s\"'<>]+/minutes/[A-Za-z0-9_-]+(?:\?[^\s\"'<>]*)?",
    re.IGNORECASE,
)
DOCX_URL_RE = re.compile(
    r"https://[^\s\"'<>]+/docx/([A-Za-z0-9_-]+)(?:\?[^\s\"'<>]*)?",
    re.IGNORECASE,
)
ALLOWED_ITEM_STATUSES = {
    "pending",
    "staged",
    "awaiting_browser_login",
    "awaiting_transcription_confirmation",
    "awaiting_speaker_confirmation",
    "completed",
    "reused",
    "partial",
    "blocked",
}
HANDOFF_ITEM_STATUSES = {
    "staged",
    "awaiting_browser_login",
    "awaiting_transcription_confirmation",
    "awaiting_speaker_confirmation",
}
TERMINAL_ITEM_STATUSES = {"completed", "reused"}


class SyncError(Exception):
    def __init__(
        self,
        error_type: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        exit_code: int = 1,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.message = message
        self.details = details or {}
        self.exit_code = exit_code


def emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def local_timestamp(value: int) -> str:
    return datetime.fromtimestamp(value).astimezone().strftime("%Y-%m-%dT%H:%M:%S")


def human_duration(milliseconds: int) -> str:
    total_seconds = max(0, round(milliseconds / 1000))
    minutes, seconds = divmod(total_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return (
        f"{hours} 小时 {minutes} 分 {seconds} 秒"
        if hours else f"{minutes} 分 {seconds} 秒"
    )


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_user_exclusions(path: Path | None = None) -> tuple[set[str], str]:
    path = path or DEFAULT_USER_EXCLUSIONS
    display_path = (
        f"agent:{path.relative_to(AGENT_ROOT).as_posix()}"
        if path.is_relative_to(AGENT_ROOT)
        else str(path)
    )
    if not path.exists():
        return set(), display_path
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(
            "user_exclusions_invalid",
            "The user exclusions config is unreadable or invalid JSON.",
            details={"path": display_path},
            exit_code=5,
        ) from exc
    items = payload.get("items")
    if payload.get("schema_version") != 1 or not isinstance(items, list):
        raise SyncError(
            "user_exclusions_invalid",
            "The user exclusions config must use schema_version 1 and an items list.",
            details={"path": display_path},
            exit_code=5,
        )
    keys: set[str] = set()
    for item in items:
        key = item.get("item_key") if isinstance(item, dict) else None
        if not isinstance(key, str) or not re.fullmatch(r"(?:minute|note|doc):[A-Za-z0-9_-]+", key):
            raise SyncError(
                "user_exclusions_invalid",
                "Every user exclusion must contain a canonical item_key.",
                details={"path": display_path},
                exit_code=5,
            )
        keys.add(key)
    return keys, display_path


def agent_display_path(path: Path) -> str:
    return (
        f"agent:{path.relative_to(AGENT_ROOT).as_posix()}"
        if path.is_relative_to(AGENT_ROOT)
        else str(path)
    )


def empty_sync_ledger() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "resource_type": "feishu_records_sync_ledger",
        "updated_at": None,
        "records": [],
    }


def ledger_item_key(record: dict[str, Any]) -> str:
    if record.get("minute_token"):
        return f"minute:{record['minute_token']}"
    if record.get("note_id"):
        return f"note:{record['note_id']}"
    if record.get("doc_token"):
        return f"doc:{record['doc_token']}"
    raise SyncError("sync_ledger_invalid", "A ledger record has no stable remote identifier.", exit_code=5)


def load_sync_ledger(path: Path | None = None) -> tuple[dict[str, Any], str]:
    path = path or DEFAULT_SYNC_LEDGER
    display_path = agent_display_path(path)
    if not path.exists():
        return empty_sync_ledger(), display_path
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(
            "sync_ledger_invalid",
            "The Agent sync ledger is unreadable or invalid JSON.",
            details={"path": display_path},
            exit_code=5,
        ) from exc
    records = payload.get("records")
    if (
        payload.get("schema_version") != 1
        or payload.get("resource_type") != "feishu_records_sync_ledger"
        or not isinstance(records, list)
    ):
        raise SyncError(
            "sync_ledger_invalid",
            "The Agent sync ledger must use schema_version 1 and a records list.",
            details={"path": display_path},
            exit_code=5,
        )
    seen: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            raise SyncError("sync_ledger_invalid", "Every ledger record must be an object.", exit_code=5)
        key = ledger_item_key(record)
        if record.get("item_key") != key or key in seen:
            raise SyncError(
                "sync_ledger_invalid",
                "Ledger item_key values must be canonical and unique.",
                details={"item_key": record.get("item_key")},
                exit_code=5,
            )
        seen.add(key)
        transcript_sha = record.get("transcript_sha256")
        transcript_bytes = record.get("transcript_bytes")
        if (
            not isinstance(transcript_sha, str)
            or not HEX64_RE.fullmatch(transcript_sha)
            or not isinstance(transcript_bytes, int)
            or transcript_bytes < 0
        ):
            raise SyncError(
                "sync_ledger_invalid",
                "Every ledger record must preserve the verified transcript hash and byte count.",
                details={"item_key": key},
                exit_code=5,
            )
        for field in ("ai_note_create_time", "minute_create_time"):
            value = record.get(field)
            if value is not None and (not isinstance(value, int) or value <= 0):
                raise SyncError(
                    "sync_ledger_invalid",
                    f"{field} must be a positive Unix timestamp or null.",
                    details={"item_key": key},
                    exit_code=5,
                )
    return payload, display_path


def extract_json(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    for index, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            candidates.append(value)
    for candidate in reversed(candidates):
        if "ok" in candidate:
            return candidate
    return candidates[-1] if candidates else None


def cli_error(output: str, envelope: dict[str, Any] | None) -> SyncError:
    error = envelope.get("error", {}) if envelope else {}
    lowered = output.lower()
    details = {
        key: error[key]
        for key in (
            "code",
            "subtype",
            "hint",
            "console_url",
            "missing_scopes",
            "permission_violations",
        )
        if key in error
    }
    if "need_user_authorization" in lowered or "token expired" in lowered:
        return SyncError(
            "needs_user_auth",
            "Feishu user authorization is missing or expired.",
            details=details,
            exit_code=3,
        )
    if (
        error.get("subtype") == "app_scope_not_applied"
        or error.get("code") == 99991672
        or "missing_scopes" in error
        or "permission_violations" in error
    ):
        return SyncError(
            "missing_scope",
            "A required Feishu read scope is missing.",
            details=details,
            exit_code=3,
        )
    if error.get("code") in {2091005, 99991663} or "permission deny" in lowered:
        return SyncError(
            "permission_denied",
            "The current user cannot read a required Feishu resource.",
            details=details,
            exit_code=3,
        )
    return SyncError(
        "fetch_failed",
        str(error.get("message") or "lark-cli returned an unsuccessful response."),
        details=details,
        exit_code=4,
    )


def run_lark(
    cli: str,
    args: list[str],
    cwd: Path,
    *,
    accept_plain: bool = False,
) -> dict[str, Any]:
    environment = os.environ.copy()
    environment["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    environment["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    process = subprocess.run(
        [cli, *args],
        cwd=cwd,
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    combined = "\n".join(part for part in (process.stdout, process.stderr) if part)
    envelope = extract_json(combined)
    successful = bool(envelope) and (envelope.get("ok") is True or accept_plain)
    if process.returncode != 0 or not successful:
        error = cli_error(combined, envelope)
        error.details.setdefault("command", " ".join(args[:3]))
        raise error
    assert envelope is not None
    return envelope


def recursive_value(value: Any, *keys: str) -> Any:
    if isinstance(value, dict):
        for key in keys:
            if key in value:
                return value[key]
        for child in value.values():
            result = recursive_value(child, *keys)
            if result is not None:
                return result
    elif isinstance(value, list):
        for child in value:
            result = recursive_value(child, *keys)
            if result is not None:
                return result
    return None


def envelope_data(envelope: dict[str, Any]) -> dict[str, Any]:
    data = envelope.get("data", envelope)
    return data if isinstance(data, dict) else {}


def auth_preflight(cli: str, cwd: Path) -> dict[str, Any]:
    envelope = run_lark(
        cli,
        ["auth", "status", "--json", "--verify"],
        cwd,
        accept_plain=True,
    )
    user = recursive_value(envelope, "user")
    user = user if isinstance(user, dict) else {}
    status = user.get("tokenStatus", user.get("token_status"))
    verified = user.get("verified", recursive_value(envelope, "verified"))
    if status in {"needs_refresh", "expired", "missing"} or verified is False:
        raise SyncError(
            "needs_user_auth",
            "Feishu user authorization must be refreshed before discovery.",
            details={"token_status": status, "verified": verified},
            exit_code=3,
        )
    return {
        "identity": user.get("userName", user.get("user_name")) or "user",
        "identity_id": recursive_value(user, "openId", "open_id", "userId", "user_id", "unionId", "union_id", "id"),
        "tenant_id": recursive_value(envelope, "tenantKey", "tenant_key", "tenantId", "tenant_id"),
        "token_status": status or "valid",
        "verified": True if verified is None else verified,
    }


def parse_frontmatter_without_yaml(lines: list[str]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    list_key: str | None = None
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[:1].isspace() and stripped.startswith("- ") and list_key:
            raw_item = stripped[2:].strip()
            result[list_key].append(raw_item.strip("'\""))
            continue
        list_key = None
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        key = key.strip()
        raw = raw.strip()
        if not key:
            continue
        if not raw:
            result[key] = []
            list_key = key
        elif raw == "[]":
            result[key] = []
        elif raw.isdigit():
            result[key] = int(raw)
        elif raw.lower() in {"null", "none", "~"}:
            result[key] = None
        elif raw.startswith("[") and raw.endswith("]"):
            result[key] = [
                item.strip().strip("'\"")
                for item in raw[1:-1].split(",")
                if item.strip()
            ]
        else:
            result[key] = raw.strip("'\"")
    return result


def parse_frontmatter(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            first = handle.readline()
            if first.strip() != "---":
                return {}
            lines: list[str] = []
            for line in handle:
                if line.strip() == "---":
                    break
                lines.append(line)
            else:
                return {}
        value = (
            yaml.safe_load("".join(lines)) or {}
            if yaml is not None
            else parse_frontmatter_without_yaml(lines)
        )
    except (OSError, UnicodeDecodeError):
        return {}
    except Exception as exc:
        if yaml is not None and isinstance(exc, yaml.YAMLError):
            return {}
        raise
    if not isinstance(value, dict):
        return {}
    # Source-specific IDs and payload checksums live in the source wrapper body
    # when the vault Schema does not declare them as Frontmatter fields.
    if value.get("type") not in {"逐字稿", "收藏"}:
        return value
    text = path.read_text(encoding="utf-8")
    header = re.split(r"(?m)^## 完整(?:逐字稿|智能纪要快照)（原样）\s*$", text, maxsplit=1)[0]
    block = re.search(r"(?m)^## 来源校验元数据\n\n```json\n(.*?)\n```\s*$", header, re.DOTALL)
    if block is None:
        return value
    try:
        source = json.loads(block.group(1))
    except json.JSONDecodeError as exc:
        raise SyncError("invalid_source_metadata", f"Invalid source metadata: {path}", exit_code=5) from exc
    allowed = {
        "source_title", "source_kind", "doc_token", "minute_token", "note_id",
        "recorded_start", "recorded_end", "transcript_sha256", "transcript_bytes",
        "source_sha256", "source_bytes", "content_sha256", "content_bytes", "revision_id",
        "minute_record_time",
    }
    if not isinstance(source, dict) or set(source) - allowed:
        raise SyncError("invalid_source_metadata", f"Unexpected source metadata fields: {path}", exit_code=5)
    for key, item in source.items():
        if key in value and value[key] != item:
            raise SyncError("source_metadata_conflict", f"Conflicting {key} in {path}", exit_code=5)
        value[key] = item
    return value


def iter_markdown(root: Path, relative: Path) -> Iterable[Path]:
    directory = root / relative
    if directory.is_dir():
        yield from sorted(directory.rglob("*.md"))


def wiki_stem(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]", value.strip())
    if not match:
        return None
    return Path(match.group(1)).name


def valid_protected_payload(
    path: Path,
    metadata: dict[str, Any],
    prefix: str,
    marker: str,
) -> bool:
    source_digest = metadata.get("source_sha256") if prefix == "content" else None
    source_byte_count = metadata.get("source_bytes") if prefix == "content" else None
    digest = source_digest or metadata.get(f"{prefix}_sha256")
    byte_count = source_byte_count or metadata.get(f"{prefix}_bytes")
    if not (
        isinstance(digest, str)
        and bool(HEX64_RE.fullmatch(digest))
        and isinstance(byte_count, int)
        and byte_count > 0
    ):
        return False
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if marker not in text:
        return False
    payload = text.split(marker, 1)[1].lstrip("\r\n").encode("utf-8")
    if len(payload) != byte_count:
        return False
    if hashlib.sha256(payload).hexdigest() == digest:
        return True
    if prefix != "content" or source_digest is not None:
        return False
    closing = raw.find(b"\n---\n", 4) if raw.startswith(b"---\n") else -1
    if closing < 0:
        return False
    markdown_body = raw[closing + len(b"\n---\n") :]
    # Legacy whole-body digests predate the body source metadata block.
    markdown_body = SOURCE_METADATA_BLOCK_RE.sub(b"", markdown_body, count=1)
    return hashlib.sha256(markdown_body).hexdigest() == digest


def token_from_url(value: Any, kind: str) -> str | None:
    if not isinstance(value, str):
        return None
    pattern = MINUTES_URL_RE if kind == "minutes" else DOCX_URL_RE
    match = pattern.search(value)
    if not match:
        return None
    if kind == "minutes":
        return match.group(0).split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    return match.group(1)


def stable_value(metadata: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = metadata.get(key)
        if isinstance(value, str) and TOKEN_RE.fullmatch(value):
            return value
    return None


def local_time(metadata: dict[str, Any], linked_metadata: dict[str, Any] | None) -> int | None:
    for source in (metadata, linked_metadata or {}):
        for key in ("minute_record_time", "recorded_start", "meeting_time", "event_time"):
            value = source.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            try:
                return int(datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp())
            except ValueError:
                continue
    return None


def personal_thought_states(vault_root: Path) -> list[dict[str, Any]]:
    """Routed thought recordings: a protected 随记 is their whole local chain."""
    states: list[dict[str, Any]] = []
    for path in iter_markdown(vault_root, PERSONAL_THOUGHT_ROOT):
        raw = path.read_bytes()
        closing = raw.find(b"\n---\n", 4) if raw.startswith(b"---\n") else -1
        if closing < 0 or PERSONAL_THOUGHT_MARKER not in raw[: closing + 1]:
            continue
        metadata = parse_frontmatter(path)
        source_url = metadata.get("source_url")
        body = raw[closing + len(b"\n---\n") :]
        gaps: list[str] = []
        # The fallback parser without PyYAML keeps booleans as strings.
        protected = metadata.get("protected") in (True, "true")
        if metadata.get("type") != "随记" or not protected or not body.strip():
            gaps.append("personal_thought_page_invalid")
        relative = path.relative_to(vault_root).as_posix()
        states.append({
            "path": relative,
            "stem": path.stem,
            "route": "personal_thought",
            "doc_token": token_from_url(source_url, "docx"),
            "note_id": None,
            "minute_token": token_from_url(source_url, "minutes"),
            "source_url": source_url,
            "complete": not gaps,
            "gaps": gaps,
            "transcript_path": relative,
            "structured_path": None,
            "local_time": local_time(metadata, None),
            "title": path.stem,
            "transcript_sha256": hashlib.sha256(body).hexdigest(),
            "transcript_bytes": len(body),
            "smart_note_paths": [],
        })
    return states


def local_inventory(vault_root: Path) -> dict[str, Any]:
    smart_pages: list[dict[str, Any]] = []
    transcripts: list[dict[str, Any]] = []
    structured: list[dict[str, Any]] = []

    for path in iter_markdown(vault_root, SMART_NOTE_ROOT):
        metadata = parse_frontmatter(path)
        if metadata.get("type") != "收藏":
            continue
        entry = {"path": path, "stem": path.stem, "metadata": metadata}
        smart_pages.append(entry)

    for path in iter_markdown(vault_root, TRANSCRIPT_ROOT):
        metadata = parse_frontmatter(path)
        if metadata.get("type") != "逐字稿":
            continue
        entry = {"path": path, "stem": path.stem, "metadata": metadata}
        if "## 完整逐字稿（原样）" in path.read_text(encoding="utf-8", errors="ignore"):
            transcripts.append(entry)

    for relative in STRUCTURED_DIRS:
        for path in iter_markdown(vault_root, relative):
            metadata = parse_frontmatter(path)
            is_meeting = metadata.get("type") == "会议"
            is_event = metadata.get("type") in {"交流", "授课"}
            if not (is_meeting or is_event):
                continue
            links = {
                stem
                for stem in (wiki_stem(value) for value in metadata.get("derived_from", []))
                if stem
            }
            structured.append({"path": path, "links": links, "metadata": metadata})

    smart_states: list[dict[str, Any]] = []
    for smart in smart_pages:
        metadata = smart["metadata"]
        source_url = metadata.get("source_url")
        state = {
            "path": smart["path"].relative_to(vault_root).as_posix(),
            "stem": smart["stem"],
            "doc_token": stable_value(metadata, "doc_token", "feishu_doc_token") or token_from_url(source_url, "docx"),
            "note_id": stable_value(metadata, "note_id", "feishu_note_id"),
            "minute_token": stable_value(metadata, "minute_token", "feishu_minute_token") or token_from_url(source_url, "minutes"),
            "source_url": source_url,
            "valid": valid_protected_payload(
                smart["path"], metadata, "content", "## 完整智能纪要快照（原样）"
            ),
        }
        smart_states.append(state)

    transcript_states: list[dict[str, Any]] = []
    complete: list[dict[str, Any]] = []
    for transcript in transcripts:
        metadata = transcript["metadata"]
        source_url = metadata.get("source_url") or metadata.get("feishu_source_url")
        minute_token = (
            stable_value(metadata, "minute_token", "feishu_minute_token")
            or token_from_url(source_url, "minutes")
        )
        note_id = stable_value(metadata, "note_id", "feishu_note_id")
        doc_token = (
            stable_value(metadata, "doc_token", "feishu_doc_token")
            or token_from_url(source_url, "docx")
        )
        linked_page = next(
            (page for page in structured if transcript["stem"] in page["links"]),
            None,
        )
        matching_smart = [
            smart
            for smart in smart_states
            if (
                linked_page and smart["stem"] in linked_page["links"]
            ) or (
                doc_token and smart.get("doc_token") == doc_token
            ) or (
                note_id and smart.get("note_id") == note_id
            ) or (
                minute_token and smart.get("minute_token") == minute_token
            )
        ]
        linked_smart = [
            smart
            for smart in matching_smart
            if linked_page and smart["stem"] in linked_page["links"] and smart["valid"]
        ]
        if not doc_token and linked_smart:
            doc_token = linked_smart[0].get("doc_token")
        if not note_id and linked_smart:
            note_id = linked_smart[0].get("note_id")
        if not minute_token and linked_smart:
            minute_token = linked_smart[0].get("minute_token")
        gaps: list[str] = []
        if not valid_protected_payload(
            transcript["path"], metadata, "transcript", "## 完整逐字稿（原样）"
        ):
            gaps.append("complete_transcript_missing")
        if linked_page is None:
            gaps.append("structured_page_or_derived_from_missing")
        state = {
            "path": transcript["path"].relative_to(vault_root).as_posix(),
            "stem": transcript["stem"],
            "doc_token": doc_token,
            "note_id": note_id,
            "minute_token": minute_token,
            "source_url": source_url,
            "complete": not gaps,
            "gaps": gaps,
            "transcript_path": transcript["path"].relative_to(vault_root).as_posix(),
            "structured_path": linked_page["path"].relative_to(vault_root).as_posix() if linked_page else None,
            "local_time": local_time(metadata, linked_page["metadata"] if linked_page else None),
            "title": metadata.get("source_title") or metadata.get("title") or transcript["stem"],
            "transcript_sha256": metadata.get("transcript_sha256"),
            "transcript_bytes": metadata.get("transcript_bytes"),
            "smart_note_paths": [smart["path"] for smart in linked_smart],
        }
        transcript_states.append(state)
        if state["complete"]:
            complete.append(state)

    for state in personal_thought_states(vault_root):
        transcript_states.append(state)
        if state["complete"]:
            complete.append(state)

    return {
        "smart_states": smart_states,
        "transcript_states": transcript_states,
        "complete": complete,
    }


def metadata_batches(cli: str, cwd: Path, doc_tokens: list[str]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for offset in range(0, len(doc_tokens), 200):
        batch = doc_tokens[offset : offset + 200]
        envelope = run_lark(
            cli,
            [
                "drive",
                "metas",
                "batch_query",
                "--data",
                json.dumps(
                    {
                        "request_docs": [
                            {"doc_token": token, "doc_type": "docx"} for token in batch
                        ],
                        "with_url": True,
                    },
                    ensure_ascii=False,
                ),
                "--as",
                "user",
                "--format",
                "json",
            ],
            cwd,
        )
        data = envelope_data(envelope)
        metas = data.get("metas", [])
        if not isinstance(metas, list):
            raise SyncError("fetch_failed", "Drive metadata response did not contain metas.", exit_code=4)
        for meta in metas:
            if isinstance(meta, dict) and isinstance(meta.get("doc_token"), str):
                result[meta["doc_token"]] = meta
    return result


def timestamp(value: Any) -> int:
    if isinstance(value, (int, float)):
        number = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise SyncError("invalid_create_time", f"Invalid create_time: {value}", exit_code=4) from exc
        return int(parsed.timestamp())
    else:
        raise SyncError("invalid_create_time", f"Invalid create_time: {value!r}", exit_code=4)
    return number // 1000 if number > 10_000_000_000 else number


def minute_metadata(cli: str, cwd: Path, minute_token: str) -> dict[str, Any]:
    envelope = run_lark(
        cli,
        [
            "minutes", "minutes", "get", "--minute-token", minute_token,
            "--as", "user", "--format", "json",
        ],
        cwd,
    )
    minute = envelope_data(envelope).get("minute")
    if not isinstance(minute, dict):
        raise SyncError("fetch_failed", "Minutes metadata response did not contain minute.", exit_code=4)
    token = minute.get("token")
    if token != minute_token:
        raise SyncError("fetch_failed", "Minutes metadata returned an unexpected token.", exit_code=4)
    return minute


def boundaries_from_ledger(ledger: dict[str, Any], inventory: dict[str, Any]) -> dict[str, Any]:
    records = ledger.get("records", [])
    if not records:
        raise SyncError(
            "sync_ledger_missing",
            "The Agent sync ledger has not been initialized.",
            details={"path": agent_display_path(DEFAULT_SYNC_LEDGER)},
            exit_code=5,
        )
    verified: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for record in records:
        match = local_match(record, inventory)
        if not match or not match.get("complete"):
            raise SyncError(
                "sync_ledger_drift",
                "A ledger record no longer has a complete local source chain.",
                details={"item_key": record.get("item_key")},
                exit_code=5,
            )
        if (
            match.get("transcript_sha256") != record.get("transcript_sha256")
            or match.get("transcript_bytes") != record.get("transcript_bytes")
        ):
            raise SyncError(
                "sync_ledger_drift",
                "A ledger transcript hash or byte count no longer matches the protected source.",
                details={"item_key": record.get("item_key"), "path": match.get("path")},
                exit_code=5,
            )
        retained_smart_paths = set(record.get("local_smart_note_paths", []))
        if not retained_smart_paths.issubset(match.get("smart_note_paths", [])):
            raise SyncError(
                "sync_ledger_drift",
                "A previously retained smart-note snapshot is missing, invalid, or no longer linked.",
                details={"item_key": record.get("item_key")},
                exit_code=5,
            )
        verified.append((record, match))

    result: dict[str, Any] = {"ai_notes": None, "minutes": None}
    ai_candidates = [pair for pair in verified if pair[0].get("ai_note_create_time")]
    if ai_candidates:
        record, match = max(
            ai_candidates,
            key=lambda pair: (pair[0]["ai_note_create_time"], pair[0]["item_key"]),
        )
        created = record["ai_note_create_time"]
        result["ai_notes"] = {
            "doc_token": record.get("doc_token"),
            "note_id": record.get("note_id"),
            "create_time": created,
            "create_time_iso": datetime.fromtimestamp(created).astimezone().isoformat(),
            "source_url": record.get("ai_note_url") or record.get("source_url"),
            "local_source_path": match["path"],
            "local_structured_path": match["structured_path"],
            "ledger_item_key": record["item_key"],
        }
    minute_candidates = [pair for pair in verified if pair[0].get("minute_create_time")]
    if minute_candidates:
        record, match = max(
            minute_candidates,
            key=lambda pair: (pair[0]["minute_create_time"], pair[0]["item_key"]),
        )
        created = record["minute_create_time"]
        result["minutes"] = {
            "minute_token": record.get("minute_token"),
            "note_id": record.get("note_id"),
            "create_time": created,
            "create_time_iso": datetime.fromtimestamp(created).astimezone().isoformat(),
            "source_url": record.get("minutes_url") or record.get("source_url"),
            "local_source_path": match["path"],
            "local_structured_path": match["structured_path"],
            "ledger_item_key": record["item_key"],
        }
    if result["ai_notes"] is None and result["minutes"] is None:
        raise SyncError(
            "sync_ledger_no_watermark",
            "The Agent sync ledger contains no remote create-time watermark.",
            exit_code=5,
        )
    return result


def boundaries_from_local(
    cli: str,
    cwd: Path,
    inventory: dict[str, Any],
    ledger: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if ledger is None:
        loaded, _ = load_sync_ledger()
        if loaded.get("records"):
            result = boundaries_from_ledger(loaded, inventory)
        else:
            result = {"ai_notes": None, "minutes": None}
        bootstrap_path = AGENT_ROOT / SYNC_QUEUE_RELATIVE.parent / "bootstrap.json"
        if bootstrap_path.exists():
            start = json.loads(bootstrap_path.read_text(encoding="utf-8"))["start_timestamp"]
            for name in result:
                if result[name] is None:
                    result[name] = {"create_time": start, "bootstrap": True}
        if not any(result.values()):
            raise SyncError("start_from_required", "首次同步请明确 --start-from 日期，或从完整本地来源链初始化账本。", exit_code=5)
        return result
    complete = inventory["complete"]
    if not complete:
        raise SyncError(
            "local_baseline_unavailable",
            "No complete local transcript chain can establish an incremental boundary.",
            exit_code=5,
        )

    result: dict[str, Any] = {"ai_notes": None, "minutes": None}
    doc_tokens = sorted({item["doc_token"] for item in complete if item.get("doc_token")})
    if doc_tokens:
        metas = metadata_batches(cli, cwd, doc_tokens)
        by_token = {item["doc_token"]: item for item in complete if item.get("doc_token")}
        candidates: list[tuple[int, str, dict[str, Any], dict[str, Any]]] = []
        for token, meta in metas.items():
            try:
                candidates.append((timestamp(meta.get("create_time")), token, by_token[token], meta))
            except (KeyError, SyncError):
                continue
        if candidates:
            created, token, local, meta = max(candidates, key=lambda item: (item[0], item[1]))
            result["ai_notes"] = {
                "doc_token": token,
                "note_id": local.get("note_id"),
                "create_time": created,
                "create_time_iso": datetime.fromtimestamp(created).astimezone().isoformat(),
                "source_url": meta.get("url") or local.get("source_url"),
                "local_source_path": local["path"],
                "local_structured_path": local["structured_path"],
            }

    minute_candidates = [
        item for item in complete
        if item.get("minute_token") and isinstance(item.get("local_time"), int)
    ]
    if minute_candidates:
        local = max(
            minute_candidates,
            key=lambda item: (item["local_time"], item["minute_token"]),
        )
        meta = minute_metadata(cli, cwd, local["minute_token"])
        created = timestamp(meta.get("create_time"))
        result["minutes"] = {
            "minute_token": local["minute_token"],
            "note_id": local.get("note_id"),
            "create_time": created,
            "create_time_iso": datetime.fromtimestamp(created).astimezone().isoformat(),
            "source_url": meta.get("url") or local.get("source_url"),
            "local_source_path": local["path"],
            "local_structured_path": local["structured_path"],
        }

    if result["ai_notes"] is None and result["minutes"] is None:
        raise SyncError(
            "remote_baseline_unavailable",
            "No complete local Feishu chain could be verified against either remote source.",
            exit_code=5,
        )
    return result


def clean_highlight(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return html.unescape(re.sub(r"</?h[b]?>", "", value)).strip()


def search_result(result: dict[str, Any]) -> dict[str, Any] | None:
    token = recursive_value(result, "doc_token", "token", "document_id")
    raw_created = recursive_value(result, "create_time", "created_time")
    if not isinstance(token, str) or raw_created is None:
        return None
    title = clean_highlight(recursive_value(result, "title", "title_highlighted"))
    url = recursive_value(result, "url")
    return {
        "doc_token": token,
        "title": title,
        "source_url": url if isinstance(url, str) else "",
        "create_time": timestamp(raw_created),
    }


def ai_note_search_page(
    cli: str,
    cwd: Path,
    boundary: int,
    page_token: str | None,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    command = [
        "drive",
        "+search",
        "--query",
        "intitle:智能纪要：",
        "--only-title",
        "--doc-types",
        "docx",
        "--created-since",
        str(max(0, boundary - 1)),
        "--sort",
        "create_time",
        "--page-size",
        "20",
        "--as",
        "user",
        "--format",
        "json",
    ]
    if page_token:
        command.extend(["--page-token", page_token])
    data = envelope_data(run_lark(cli, command, cwd))
    raw_results = data.get("results", data.get("items", []))
    if not isinstance(raw_results, list):
        raise SyncError("fetch_failed", "Drive search response did not contain results.", exit_code=4)
    results = [parsed for raw in raw_results if isinstance(raw, dict) and (parsed := search_result(raw))]
    has_more = bool(data.get("has_more"))
    next_token = data.get("page_token")
    if has_more and not isinstance(next_token, str):
        raise SyncError("fetch_failed", "Drive search reported more pages without page_token.", exit_code=4)
    return results, has_more, next_token if isinstance(next_token, str) else None


def minute_search_result(result: dict[str, Any]) -> dict[str, Any] | None:
    token = result.get("token")
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        return None
    display = result.get("display_info")
    title = display.splitlines()[0].strip() if isinstance(display, str) and display else ""
    metadata = result.get("meta_data") if isinstance(result.get("meta_data"), dict) else {}
    url = metadata.get("app_link")
    return {
        "minute_token": token,
        "title": title,
        "source_url": url if isinstance(url, str) else "",
    }


def minute_windows(start: int, end: int) -> list[dict[str, Any]]:
    windows: list[dict[str, Any]] = []
    cursor = datetime.fromtimestamp(start).astimezone()
    finish = datetime.fromtimestamp(end).astimezone()
    while cursor < finish:
        window_end = min(cursor + timedelta(days=30), finish)
        windows.append(
            {
                "start": cursor.isoformat(timespec="seconds"),
                "end": window_end.isoformat(timespec="seconds"),
            }
        )
        cursor = window_end
    return windows or [{"start": cursor.isoformat(timespec="seconds"), "end": finish.isoformat(timespec="seconds")}]


def minutes_search_page(
    cli: str,
    cwd: Path,
    window: dict[str, str],
    page_token: str | None,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    command = [
        "minutes", "+search", "--owner-ids", "me",
        "--start", window["start"], "--end", window["end"],
        "--page-size", "30", "--as", "user", "--format", "json",
    ]
    if page_token:
        command.extend(["--page-token", page_token])
    data = envelope_data(run_lark(cli, command, cwd))
    raw_items = data.get("items", [])
    if not isinstance(raw_items, list):
        raise SyncError("fetch_failed", "Minutes search response did not contain items.", exit_code=4)
    items = [parsed for raw in raw_items if isinstance(raw, dict) and (parsed := minute_search_result(raw))]
    has_more = bool(data.get("has_more"))
    next_token = data.get("page_token")
    if has_more and not isinstance(next_token, str):
        raise SyncError("fetch_failed", "Minutes search reported more pages without page_token.", exit_code=4)
    return items, has_more, next_token if isinstance(next_token, str) else None


def document_content(envelope: dict[str, Any]) -> str:
    document = envelope_data(envelope).get("document", {})
    content = document.get("content") if isinstance(document, dict) else None
    if not isinstance(content, str):
        raise SyncError("fetch_failed", "Docx fetch response did not contain document content.", exit_code=4)
    return content


def unique(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def validate_remote_candidate(cli: str, cwd: Path, candidate: dict[str, Any]) -> dict[str, Any]:
    title = candidate["title"]
    if not (title.startswith("智能纪要：") or title.startswith("智能纪要:")):
        return {**candidate, "identity": "excluded_non_ai_note"}
    if not candidate["source_url"]:
        return {
            **candidate,
            "identity": "partial",
            "error_type": "source_url_missing",
            "gaps": ["source_url_missing"],
        }
    envelope = run_lark(
        cli,
        [
            "docs",
            "+fetch",
            "--doc",
            candidate["source_url"],
            "--doc-format",
            "xml",
            "--detail",
            "full",
            "--as",
            "user",
            "--format",
            "json",
        ],
        cwd,
    )
    content = html.unescape(document_content(envelope))
    minutes_urls = unique(match.group(0).split("?", 1)[0] for match in MINUTES_URL_RE.finditer(content))
    note_ids = unique(match.group(1) for match in NOTE_ID_RE.finditer(content))
    if len(minutes_urls) > 1 or (not minutes_urls and len(note_ids) > 1):
        return {
            **candidate,
            "identity": "partial",
            "error_type": "ambiguous_source",
            "minutes_urls": minutes_urls,
            "note_ids": note_ids,
            "gaps": ["ambiguous_source"],
        }
    if not minutes_urls and not note_ids:
        return {
            **candidate,
            "identity": "partial",
            "error_type": "raw_transcript_unavailable",
            "gaps": ["raw_transcript_unavailable"],
        }
    return {
        **candidate,
        "identity": "smart_note",
        "note_id": note_ids[0] if len(note_ids) == 1 else None,
        "minutes_url": minutes_urls[0] if minutes_urls else None,
        "gaps": [],
    }


def local_match(candidate: dict[str, Any], inventory: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("minute_token", "note_id", "doc_token"):
        value = candidate.get(key)
        if not value:
            continue
        matches = [
            state
            for state in inventory["transcript_states"]
            if state.get(key) == value
        ]
        if matches:
            return sorted(matches, key=lambda item: (not item["complete"], item["path"]))[0]
    return None


def resolve_output(value: str) -> tuple[Path, str]:
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise SyncError("unsafe_output", "--output must be relative to the Agent root.", exit_code=2)
    absolute = (AGENT_ROOT / relative).resolve()
    state_root = (AGENT_ROOT / SYNC_QUEUE_RELATIVE.parent).resolve()
    try:
        absolute.relative_to(state_root)
    except ValueError as exc:
        raise SyncError(
            "unsafe_output",
            "--output must stay inside 项目 .local/sync-feishu-recordings.",
            exit_code=2,
        ) from exc
    return absolute, f"agent:{relative.as_posix()}"


def read_queue(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError("queue_invalid", "The existing sync queue is unreadable.", exit_code=5) from exc
    if not isinstance(value, dict) or value.get("schema_version") != 2:
        raise SyncError("queue_invalid", "The existing sync queue has an unsupported schema.", exit_code=5)
    return value


def atomic_write(path: Path, payload: dict[str, Any], expected_sha256: str | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if expected_sha256 is None or sha256_file(path) != expected_sha256:
            raise SyncError("queue_changed", "The sync queue changed concurrently.", exit_code=5)
    elif expected_sha256 is not None:
        raise SyncError("queue_changed", "The sync queue disappeared concurrently.", exit_code=5)
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def queue_counts(items: list[dict[str, Any]]) -> dict[str, int]:
    counts = {status: 0 for status in sorted(ALLOWED_ITEM_STATUSES)}
    for item in items:
        status = item.get("status")
        if status in counts:
            counts[status] += 1
    counts["total"] = len(items)
    return counts


def queue_status(queue: dict[str, Any]) -> str:
    items = queue.get("items", [])
    if not queue.get("search", {}).get("complete"):
        return "partial"
    statuses = {item.get("status") for item in items}
    if not items:
        return "skipped"
    if statuses & {
        "pending",
        "staged",
        "awaiting_browser_login",
        "awaiting_transcription_confirmation",
        "awaiting_speaker_confirmation",
    }:
        return "partial"
    if statuses & {"partial", "blocked"}:
        return "partial"
    return "completed"


def finalize_queue(queue: dict[str, Any]) -> None:
    queue["updated_at"] = now_iso()
    queue["counts"] = queue_counts(queue.get("items", []))
    queue["status"] = queue_status(queue)
    awaiting_browser = [
        item for item in queue.get("items", [])
        if item.get("status") == "awaiting_browser_login"
    ]
    awaiting_transcription = [
        item for item in queue.get("items", [])
        if item.get("status") == "awaiting_transcription_confirmation"
    ]
    awaiting_speakers = [
        item for item in queue.get("items", []) if item.get("status") == "awaiting_speaker_confirmation"
    ]
    awaiting = awaiting_browser or awaiting_transcription or awaiting_speakers
    queue["next_confirmation"] = (
        {
            "item_key": awaiting[0]["item_key"],
            "minute_token": awaiting[0].get("minute_token"),
            "doc_token": awaiting[0].get("doc_token"),
            "title": awaiting[0]["title"],
            "source_url": awaiting[0]["source_url"],
            "kind": (
                "browser_login"
                if awaiting_browser
                else (
                    "transcription_provider"
                    if awaiting_transcription
                    else "speaker_identity"
                )
            ),
        }
        if awaiting
        else None
    )


def merge_record(items: list[dict[str, Any]], candidate: dict[str, Any]) -> bool:
    target = None
    for key in ("minute_token", "note_id", "doc_token"):
        value = candidate.get(key)
        if not value:
            continue
        target = next((item for item in items if item.get(key) == value), None)
        if target is not None:
            break
    if target is None:
        items.append(candidate)
        return False
    repeated_source = bool(
        set(target.get("sources", {})) & set(candidate.get("sources", {}))
    )
    for key in (
        "minute_token",
        "note_id",
        "doc_token",
        "minutes_url",
        "ai_note_url",
        "duration_ms",
        "recorded_start",
        "recorded_end",
        "duration",
    ):
        if not target.get(key) and candidate.get(key):
            target[key] = candidate[key]
    target.setdefault("sources", {}).update(candidate.get("sources", {}))
    target["create_times"] = {
        **target.get("create_times", {}),
        **candidate.get("create_times", {}),
    }
    if candidate.get("title") and not target.get("title"):
        target["title"] = candidate["title"]
    target["gaps"] = unique([*target.get("gaps", []), *candidate.get("gaps", [])])
    return repeated_source


def canonical_key(item: dict[str, Any]) -> str:
    if item.get("minute_token"):
        return f"minute:{item['minute_token']}"
    if item.get("note_id"):
        return f"note:{item['note_id']}"
    return f"doc:{item['doc_token']}"


def classify_items(items: list[dict[str, Any]], inventory: dict[str, Any]) -> list[dict[str, Any]]:
    classified: list[dict[str, Any]] = []
    for item in items:
        preserved_handoff = (
            {
                key: item[key]
                for key in ("status", "operation", "message", "updated_at")
                if key in item
            }
            if item.get("status") in HANDOFF_ITEM_STATUSES
            and item.get("operation") != "enrich_smart_note"
            else None
        )
        has_ai = "ai_notes" in item.get("sources", {})
        has_minutes = "minutes" in item.get("sources", {})
        item["source_state"] = (
            "ai_note_and_minutes" if has_ai and has_minutes
            else "ai_note_only" if has_ai
            else "minutes_only"
        )
        item["source_url"] = item.get("ai_note_url") or item.get("minutes_url") or ""
        item["item_key"] = canonical_key(item)
        match = local_match(item, inventory)
        item["local_match"] = match
        if match and match["complete"]:
            linked_smart_paths = set(match.get("smart_note_paths", []))
            locally_has_ai = any(
                smart.get("valid")
                and smart.get("doc_token") == item.get("doc_token")
                and smart.get("path") in linked_smart_paths
                for smart in inventory["smart_states"]
            )
            if has_ai and not locally_has_ai:
                item["status"] = "pending"
                # A late AI note only adds discovery metadata. It must not
                # trigger another source snapshot or transcript ingestion.
                item["operation"] = "refresh_source_metadata"
            else:
                item["status"] = "reused"
                item["operation"] = "reuse"
        elif item.get("error_type") and not has_minutes:
            item["status"] = "partial"
            item["operation"] = "ingest"
        else:
            item["status"] = "pending"
            item["operation"] = "ingest"
            if has_minutes:
                item["gaps"] = [gap for gap in item.get("gaps", []) if gap != "raw_transcript_unavailable"]
        item.setdefault("message", "")
        if preserved_handoff:
            item.update(preserved_handoff)
        else:
            item["updated_at"] = now_iso()
        classified.append(item)
    return sorted(
        classified,
        key=lambda item: (
            min(item.get("create_times", {}).values() or [0]),
            item["item_key"],
        ),
    )


def ledger_payload(records: list[dict[str, Any]]) -> dict[str, Any]:
    ai_times = [record["ai_note_create_time"] for record in records if record.get("ai_note_create_time")]
    minute_times = [record["minute_create_time"] for record in records if record.get("minute_create_time")]
    return {
        "schema_version": 1,
        "resource_type": "feishu_records_sync_ledger",
        "updated_at": now_iso(),
        "watermarks": {
            "ai_note_create_time": max(ai_times) if ai_times else None,
            "minute_create_time": max(minute_times) if minute_times else None,
        },
        "records": sorted(records, key=lambda record: record["item_key"]),
    }


def ledger_record(
    state: dict[str, Any],
    *,
    ai_note_create_time: int | None,
    minute_create_time: int | None,
    ai_note_url: str | None = None,
    minutes_url: str | None = None,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    value = dict(existing or {})
    value.update({
        "minute_token": state.get("minute_token"),
        "note_id": state.get("note_id"),
        "doc_token": state.get("doc_token"),
        "title": state.get("title"),
        "status": "completed",
        "transcript_sha256": state.get("transcript_sha256"),
        "transcript_bytes": state.get("transcript_bytes"),
        "local_transcript_path": state.get("path"),
        "local_structured_path": state.get("structured_path"),
        "local_smart_note_paths": list(state.get("smart_note_paths", [])),
        "indexed_at": now_iso(),
    })
    if state.get("route"):
        value["route"] = state["route"]
    if ai_note_create_time is not None:
        value["ai_note_create_time"] = ai_note_create_time
    else:
        value.setdefault("ai_note_create_time", None)
    if minute_create_time is not None:
        value["minute_create_time"] = minute_create_time
    else:
        value.setdefault("minute_create_time", None)
    if ai_note_url:
        value["ai_note_url"] = ai_note_url
    if minutes_url:
        value["minutes_url"] = minutes_url
    value["item_key"] = ledger_item_key(value)
    return value


def initialize_sync_ledger(args: argparse.Namespace) -> dict[str, Any]:
    vault_root = Path(args.vault_root)
    if not vault_root.is_absolute() or not vault_root.is_dir():
        raise SyncError("vault_unavailable", "--vault-root must be an existing absolute directory.", exit_code=2)
    vault_root = vault_root.resolve()
    if DEFAULT_SYNC_LEDGER.exists():
        raise SyncError(
            "sync_ledger_exists",
            "The Agent sync ledger already exists; initialization never overwrites it.",
            details={"path": agent_display_path(DEFAULT_SYNC_LEDGER)},
            exit_code=5,
        )
    cli = shutil.which(args.lark_cli)
    if not cli:
        raise SyncError("cli_unavailable", f"lark-cli executable not found: {args.lark_cli}", exit_code=127)
    auth_preflight(cli, vault_root)
    inventory = local_inventory(vault_root)
    complete = inventory["complete"]
    if not complete:
        raise SyncError("local_baseline_unavailable", "No complete local chain can initialize the ledger.", exit_code=5)

    gaps: list[dict[str, Any]] = []
    doc_tokens = sorted({state["doc_token"] for state in complete if state.get("doc_token")})
    try:
        doc_metas = metadata_batches(cli, vault_root, doc_tokens) if doc_tokens else {}
    except SyncError as exc:
        doc_metas = {}
        gaps.append({"source": "ai_notes", "error_type": exc.error_type, "message": exc.message})

    records: dict[str, dict[str, Any]] = {}
    excluded_without_remote_id = 0
    for state in sorted(complete, key=lambda item: item["path"]):
        if not any(state.get(field) for field in ("minute_token", "note_id", "doc_token")):
            excluded_without_remote_id += 1
            continue
        ai_time = None
        ai_url = None
        doc_token = state.get("doc_token")
        if doc_token and doc_token in doc_metas:
            try:
                ai_time = timestamp(doc_metas[doc_token].get("create_time"))
                ai_url = doc_metas[doc_token].get("url")
            except SyncError as exc:
                gaps.append({"item": state["path"], "source": "ai_notes", "error_type": exc.error_type})

        minute_time = None
        minutes_url = None
        minute_token = state.get("minute_token")
        if minute_token:
            try:
                meta = minute_metadata(cli, vault_root, minute_token)
                minute_time = timestamp(meta.get("create_time"))
                minutes_url = meta.get("url")
            except SyncError as exc:
                gaps.append({"item": state["path"], "source": "minutes", "error_type": exc.error_type})

        record = ledger_record(
            state,
            ai_note_create_time=ai_time,
            minute_create_time=minute_time,
            ai_note_url=ai_url,
            minutes_url=minutes_url,
        )
        previous = records.get(record["item_key"])
        if previous and previous["transcript_sha256"] != record["transcript_sha256"]:
            raise SyncError(
                "sync_ledger_conflict",
                "Two complete local chains claim the same remote identifier with different transcripts.",
                details={"item_key": record["item_key"]},
                exit_code=5,
            )
        records[record["item_key"]] = record

    payload = ledger_payload(list(records.values()))
    if not payload["watermarks"]["ai_note_create_time"] and not payload["watermarks"]["minute_create_time"]:
        raise SyncError("sync_ledger_no_watermark", "No remote create time could initialize the ledger.", exit_code=5)
    atomic_write(DEFAULT_SYNC_LEDGER, payload, None)
    return {
        "status": "completed" if not gaps else "partial",
        "owner": "sync-feishu-recordings",
        "inputs": {"vault_root": str(vault_root)},
        "outputs": {
            "ledger": agent_display_path(DEFAULT_SYNC_LEDGER),
            "records": len(payload["records"]),
            "excluded_without_remote_id": excluded_without_remote_id,
            "watermarks": payload["watermarks"],
        },
        "source_status": "complete" if not gaps else "partial",
        "validation": {"atomic_ledger_write": True, "local_complete_chains": len(complete)},
        "gaps": gaps,
        "next_confirmation": None,
    }


def upsert_completed_ledger_item(vault_root: Path, item: dict[str, Any]) -> str:
    ledger, display_path = load_sync_ledger()
    expected_sha = sha256_file(DEFAULT_SYNC_LEDGER) if DEFAULT_SYNC_LEDGER.exists() else None
    inventory = local_inventory(vault_root)
    match = local_match(item, inventory)
    if not match or not match.get("complete"):
        raise SyncError(
            "completion_gate_failed",
            "A completed queue item must have a verified protected transcript and derived page, or a routed personal thought.",
            details={"item_key": item.get("item_key")},
            exit_code=5,
        )
    existing = next(
        (
            record for record in ledger.get("records", [])
            if any(
                item.get(field) and item.get(field) == record.get(field)
                for field in ("minute_token", "note_id", "doc_token")
            )
        ),
        None,
    )
    if existing:
        retained_smart_paths = set(existing.get("local_smart_note_paths", []))
        if not retained_smart_paths.issubset(match.get("smart_note_paths", [])):
            raise SyncError(
                "sync_ledger_drift",
                "Updating discovery metadata must not drop a previously retained smart-note snapshot.",
                details={"item_key": existing["item_key"]},
                exit_code=5,
            )
    # Late AI notes can identify a transcript that was originally imported
    # through Minutes. Keep their identifiers in the Agent ledger without
    # editing the protected transcript to add metadata.
    state = {**match, "title": item.get("title") or match.get("title")}
    for field in ("minute_token", "note_id", "doc_token"):
        state[field] = state.get(field) or item.get(field) or (existing or {}).get(field)
    create_times = item.get("create_times", {})
    record = ledger_record(
        state,
        ai_note_create_time=create_times.get("ai_notes"),
        minute_create_time=create_times.get("minutes"),
        ai_note_url=item.get("ai_note_url"),
        minutes_url=item.get("minutes_url"),
        existing=existing,
    )
    records = [value for value in ledger.get("records", []) if value is not existing]
    records.append(record)
    atomic_write(DEFAULT_SYNC_LEDGER, ledger_payload(records), expected_sha)
    return display_path


def discover(args: argparse.Namespace) -> dict[str, Any]:
    vault_root = Path(args.vault_root)
    if not vault_root.is_absolute() or not vault_root.is_dir():
        raise SyncError("vault_unavailable", "--vault-root must be an existing absolute directory.", exit_code=2)
    vault_root = vault_root.resolve()
    output_path, output_relative = resolve_output(args.output)
    cli = shutil.which(args.lark_cli)
    if not cli:
        raise SyncError("cli_unavailable", f"lark-cli executable not found: {args.lark_cli}", exit_code=127)

    auth = auth_preflight(cli, vault_root)
    inventory = local_inventory(vault_root)
    boundaries = boundaries_from_local(cli, vault_root, inventory)
    user_exclusions, user_exclusions_path = load_user_exclusions()

    existing_sha: str | None = None
    if args.resume:
        if not output_path.is_file():
            raise SyncError("queue_missing", "--resume requires an existing queue.", exit_code=5)
        existing_sha = sha256_file(output_path)
        queue = read_queue(output_path)
        previous_boundaries = queue.get("boundaries", {})
        if any(
            (previous_boundaries.get(name) or {}).get("create_time")
            != (boundaries.get(name) or {}).get("create_time")
            for name in ("ai_notes", "minutes")
        ):
            raise SyncError(
                "stale_queue",
                "A local complete baseline changed; start a fresh discovery instead of resuming.",
                exit_code=5,
            )
        if queue.get("search", {}).get("complete"):
            raise SyncError("queue_complete", "The existing queue has no remaining search page.", exit_code=5)
    else:
        carried_items: list[dict[str, Any]] = []
        if output_path.exists():
            existing_sha = sha256_file(output_path)
            previous = read_queue(output_path)
            if not previous.get("search", {}).get("complete"):
                raise SyncError(
                    "resume_required",
                    "The existing queue has unfinished pagination; resume it before starting a new discovery window.",
                    details={"queue": output_relative},
                    exit_code=5,
                )
            carried_items = [
                item
                for item in previous.get("items", [])
                if item.get("status") not in TERMINAL_ITEM_STATUSES
            ]
        query_end = int(datetime.now().astimezone().timestamp())
        ai_boundary = boundaries.get("ai_notes")
        minute_boundary = boundaries.get("minutes")
        ai_boundary_error = (
            None
            if ai_boundary
            else {
                "type": "source_baseline_unavailable",
                "message": "No independent local AI Notes watermark is available.",
                "details": {},
            }
        )
        minute_boundary_error = (
            None
            if minute_boundary
            else {
                "type": "source_baseline_unavailable",
                "message": "No independent local Minutes watermark is available.",
                "details": {},
            }
        )
        queue = {
            "schema_version": 2,
            "resource_type": "feishu_records_sync_queue",
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "boundaries": boundaries,
            "watermarks": {
                "ai_note_create_time": ai_boundary["create_time"] if ai_boundary else None,
                "minute_create_time": minute_boundary["create_time"] if minute_boundary else None,
            },
            "auth": auth,
            "search": {
                "complete": False,
                "query_end": query_end,
                "ai_notes": {
                    "complete": False,
                    "pages_read": 0,
                    "next_page_token": None,
                    "error": ai_boundary_error,
                },
                "minutes": {
                    "complete": False,
                    "pages_read": 0,
                    "window_index": 0,
                    "next_page_token": None,
                    "windows": (
                        minute_windows(minute_boundary["create_time"], query_end)
                        if minute_boundary
                        else []
                    ),
                    "error": minute_boundary_error,
                },
            },
            "items": carried_items,
            "excluded": {"non_ai_notes": 0, "duplicates": 0, "user_excluded": 0},
            "user_exclusions": {
                "path": user_exclusions_path,
                "item_keys": sorted(user_exclusions),
            },
            "sync_ledger": {"path": agent_display_path(DEFAULT_SYNC_LEDGER)},
        }
    items = list(queue.get("items", []))
    ai_progress = queue["search"]["ai_notes"]
    minute_progress = queue["search"]["minutes"]

    if not ai_progress.get("complete") and not ai_progress.get("error"):
        pages = 0
        has_more = True
        next_token = ai_progress.get("next_page_token")
        try:
            while pages < args.max_pages and has_more:
                results, has_more, returned_token = ai_note_search_page(
                    cli, vault_root, boundaries["ai_notes"]["create_time"], next_token
                )
                pages += 1
                for result in results:
                    if result["create_time"] < boundaries["ai_notes"]["create_time"]:
                        continue
                    validated = validate_remote_candidate(cli, vault_root, result)
                    if validated["identity"] == "excluded_non_ai_note":
                        queue["excluded"]["non_ai_notes"] += 1
                        continue
                    minutes_url = validated.get("minutes_url")
                    minute_token = token_from_url(minutes_url, "minutes")
                    candidate = {
                        "doc_token": validated["doc_token"],
                        "note_id": validated.get("note_id"),
                        "minute_token": minute_token,
                        "title": validated["title"],
                        "ai_note_url": validated["source_url"],
                        "minutes_url": minutes_url,
                        "sources": {"ai_notes": {"doc_token": validated["doc_token"], "source_url": validated["source_url"]}},
                        "create_times": {"ai_notes": validated["create_time"]},
                        "gaps": list(validated.get("gaps", [])),
                        "error_type": validated.get("error_type"),
                    }
                    if merge_record(items, candidate):
                        queue["excluded"]["duplicates"] += 1
                next_token = returned_token
            ai_progress["pages_read"] += pages
            ai_progress["next_page_token"] = next_token if has_more else None
            ai_progress["complete"] = not has_more
        except SyncError as exc:
            ai_progress["error"] = {"type": exc.error_type, "message": exc.message, "details": exc.details}

    if not minute_progress.get("complete") and not minute_progress.get("error"):
        pages = 0
        try:
            windows = minute_progress["windows"]
            index = int(minute_progress.get("window_index", 0))
            next_token = minute_progress.get("next_page_token")
            while pages < args.max_pages and index < len(windows):
                results, has_more, returned_token = minutes_search_page(
                    cli, vault_root, windows[index], next_token
                )
                pages += 1
                for result in results:
                    meta = minute_metadata(cli, vault_root, result["minute_token"])
                    created = timestamp(meta.get("create_time"))
                    if created < boundaries["minutes"]["create_time"]:
                        continue
                    source_url = str(meta.get("url") or result.get("source_url") or "")
                    duration_ms = int(meta["duration"]) if str(meta.get("duration", "")).isdigit() else None
                    candidate = {
                        "doc_token": None,
                        "note_id": stable_value(meta, "note_id"),
                        "minute_token": result["minute_token"],
                        "title": str(meta.get("title") or result.get("title") or ""),
                        "ai_note_url": None,
                        "minutes_url": source_url,
                        "sources": {"minutes": {"minute_token": result["minute_token"], "source_url": source_url}},
                        "create_times": {"minutes": created},
                        "duration_ms": duration_ms,
                        "recorded_start": local_timestamp(created),
                        "recorded_end": (
                            local_timestamp(created + round(duration_ms / 1000))
                            if duration_ms is not None else None
                        ),
                        "duration": human_duration(duration_ms) if duration_ms is not None else None,
                        "gaps": [],
                        "error_type": None,
                    }
                    if merge_record(items, candidate):
                        queue["excluded"]["duplicates"] += 1
                if has_more:
                    next_token = returned_token
                else:
                    index += 1
                    next_token = None
            minute_progress["pages_read"] += pages
            minute_progress["window_index"] = index
            minute_progress["next_page_token"] = next_token
            minute_progress["complete"] = index >= len(windows)
        except SyncError as exc:
            minute_progress["error"] = {"type": exc.error_type, "message": exc.message, "details": exc.details}

    source_failures = {
        name: queue["search"][name]["error"]
        for name in ("ai_notes", "minutes")
        if queue["search"][name].get("error")
    }
    classified_items = classify_items(items, inventory)
    excluded_items = [
        item for item in classified_items if item.get("item_key") in user_exclusions
    ]
    queue.setdefault("excluded", {})["user_excluded"] = len(excluded_items)
    queue["user_exclusions"] = {
        "path": user_exclusions_path,
        "item_keys": sorted(user_exclusions),
    }
    queue["sync_ledger"] = {"path": agent_display_path(DEFAULT_SYNC_LEDGER)}
    queue["items"] = [
        item for item in classified_items if item.get("item_key") not in user_exclusions
    ]
    queue["search"]["complete"] = all(
        queue["search"][name].get("complete") or queue["search"][name].get("error")
        for name in ("ai_notes", "minutes")
    )
    finalize_queue(queue)
    if len(source_failures) == 2:
        queue["status"] = "blocked"
        queue["blocked_reason"] = "all_sources_unavailable"
    atomic_write(output_path, queue, existing_sha)
    if len(source_failures) == 2:
        raise SyncError(
            "all_sources_unavailable",
            "Neither Feishu AI Notes nor owned Minutes could be queried.",
            details={"sources": source_failures, "queue": output_relative},
            exit_code=4,
        )
    return {
        "status": queue["status"],
        "owner": "sync-feishu-recordings",
        "inputs": {
            "vault_root": str(vault_root),
            "boundaries": boundaries,
        },
        "outputs": {"queue": output_relative, "counts": queue["counts"]},
        "source_status": (
            "partial" if source_failures
            else "complete" if queue["search"]["complete"]
            else "incomplete"
        ),
        "validation": {
            "local_complete_chain": True,
            "sync_ledger_and_local_chain_verified": True,
            "search_complete": queue["search"]["complete"],
            "atomic_queue_write": True,
        },
        "gaps": [
            *(["search_incomplete: rerun with --resume before ingestion"] if not queue["search"]["complete"] else []),
            *[f"{name}_unavailable: {error['type']}" for name, error in source_failures.items()],
        ],
        "next_confirmation": queue["next_confirmation"],
        "queue": queue,
    }


def mark(args: argparse.Namespace) -> dict[str, Any]:
    vault_root = Path(args.vault_root)
    if not vault_root.is_absolute() or not vault_root.is_dir():
        raise SyncError("vault_unavailable", "--vault-root must be an existing absolute directory.", exit_code=2)
    vault_root = vault_root.resolve()
    output_path, output_relative = resolve_output(args.output)
    if not output_path.is_file():
        raise SyncError("queue_missing", "The sync queue does not exist.", exit_code=5)
    if args.item_status not in ALLOWED_ITEM_STATUSES:
        raise SyncError("invalid_status", "--item-status is invalid.", exit_code=2)
    expected_sha = sha256_file(output_path)
    queue = read_queue(output_path)
    target = next(
        (item for item in queue.get("items", []) if item.get("item_key") == args.mark),
        None,
    )
    if target is None:
        raise SyncError("item_missing", f"Queue item not found: {args.mark}", exit_code=5)
    if args.item_status in TERMINAL_ITEM_STATUSES and (
        target.get("transcript_strategy") == "browser_recording_asr"
        or target.get("transcription_bundle")
    ):
        inventory = local_inventory(vault_root)
        match = local_match(target, inventory)
        if not match or not match.get("complete"):
            raise SyncError(
                "completion_gate_failed",
                "External ASR cannot complete before a verified formal source and derived page exist.",
                exit_code=5,
            )
        entry_token = target.get("minute_token") or target.get("doc_token")
        meeting_bundle_path = (
            vault_root / ".临时/飞书下载/meetings" / str(entry_token) / "meeting-bundle.json"
        )
        try:
            meeting_bundle = json.loads(meeting_bundle_path.read_text(encoding="utf-8"))
            transcript = meeting_bundle["transcript"]
        except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise SyncError(
                "completion_gate_failed",
                "External ASR meeting Bundle is unavailable during completion.",
                exit_code=5,
            ) from exc
        if (
            transcript.get("source_kind") != "external_asr"
            or transcript.get("recording_cleanup_pending") is not False
            or not transcript.get("recording_cleaned_at")
            or transcript.get("temporary_artifacts_cleanup_complete") is not True
            or not transcript.get("external_bundle_cleaned_at")
        ):
            raise SyncError(
                "completion_gate_failed",
                "External ASR temporary-artifact cleanup has not completed.",
                exit_code=5,
            )
        external_bundle_relative = transcript.get("external_bundle_path")
        if isinstance(external_bundle_relative, str) and external_bundle_relative:
            external_bundle_path = (vault_root / external_bundle_relative).resolve()
            try:
                external_bundle_path.relative_to(vault_root / ".临时")
            except ValueError as exc:
                raise SyncError(
                    "completion_gate_failed",
                    "External ASR cleanup path escaped the temporary directory.",
                    exit_code=5,
                ) from exc
            if external_bundle_path.exists():
                raise SyncError(
                    "completion_gate_failed",
                    "The external ASR temporary Bundle still exists.",
                    exit_code=5,
                )
        media = target.get("media_acquisition") or {}
        recording_relative = media.get("recording_path")
        if isinstance(recording_relative, str) and recording_relative:
            recording_path = (vault_root / recording_relative).resolve()
            try:
                recording_path.relative_to(vault_root)
            except ValueError as exc:
                raise SyncError("completion_gate_failed", "Recording cleanup path escaped the vault.", exit_code=5) from exc
            if recording_path.exists():
                raise SyncError(
                    "completion_gate_failed",
                    "The staged recording still exists.",
                    exit_code=5,
                )
        target["completion_validation"] = {
            "local_complete_chain": True,
            "recording_cleanup": True,
            "temporary_artifacts_cleanup": True,
            "formal_source": match.get("path"),
            "structured_page": match.get("structured_path"),
            "meeting_bundle": meeting_bundle_path.relative_to(vault_root).as_posix(),
            "validated_at": now_iso(),
        }
    ledger_path = None
    if args.item_status in TERMINAL_ITEM_STATUSES:
        ledger_path = upsert_completed_ledger_item(vault_root, target)
    target["status"] = args.item_status
    target["message"] = args.message or ""
    if getattr(args, "transcription_provider", None):
        target["transcription_provider"] = args.transcription_provider
    if getattr(args, "transcription_mode", None):
        target["transcription_mode"] = args.transcription_mode
    if getattr(args, "transcription_bundle", None):
        target["transcription_bundle"] = args.transcription_bundle
    target["updated_at"] = now_iso()
    finalize_queue(queue)
    atomic_write(output_path, queue, expected_sha)
    return {
        "status": queue["status"],
        "owner": "sync-feishu-recordings",
        "inputs": {"item_key": args.mark, "item_status": args.item_status},
        "outputs": {"queue": output_relative, "counts": queue["counts"]},
        "source_status": "unchanged",
        "validation": {
            "queue_item_found": True,
            "atomic_queue_write": True,
            "sync_ledger_updated": args.item_status in TERMINAL_ITEM_STATUSES,
            "sync_ledger": ledger_path,
        },
        "gaps": [],
        "next_confirmation": queue["next_confirmation"],
    }


def prepare_sync(args: argparse.Namespace) -> None:
    global DEFAULT_SYNC_LEDGER, DEFAULT_USER_EXCLUSIONS
    try:
        args.vault_root = str(resolve_vault(args.vault_root))
        cli = shutil.which(args.lark_cli)
        if not cli:
            raise SyncError("cli_unavailable", "请安装 lark-cli", exit_code=127)
        auth = auth_preflight(cli, Path(args.vault_root))
        identity_id = auth.get("identity_id")
        if not isinstance(identity_id, str) or not identity_id:
            raise SyncError("identity_unavailable", "CLI 未返回稳定用户编号；请检查登录身份，不使用显示名称绑定同步状态。", exit_code=3)
        state = AGENT_ROOT / SYNC_QUEUE_RELATIVE.parent
        binding = {"vault_root": args.vault_root, "identity_id": identity_id, "tenant_id": auth.get("tenant_id")}
        binding_path = state / "binding.json"
        if binding_path.exists():
            if json.loads(binding_path.read_text(encoding="utf-8")) != binding:
                raise SyncError("state_binding_mismatch", "账号或知识库与既有状态不一致；请显式迁移或使用独立项目副本，不能混用账本。", exit_code=5)
        elif any((state / n).exists() for n in ("sync-ledger.json", "sync-queue.json")):
            raise SyncError("unbound_state", "存在未绑定的旧同步状态，需人工核对后迁移。", exit_code=5)
        else:
            atomic_json(binding_path, binding, create_only=True)
        DEFAULT_SYNC_LEDGER = state / "sync-ledger.json"
        DEFAULT_USER_EXCLUSIONS = state / "user-exclusions.json"
        start_from = args.start_from or settings().get("feishu", {}).get("start_from")
        if start_from:
            start = datetime.fromisoformat(start_from)
            if start.tzinfo is None: start = start.replace(tzinfo=ZoneInfo(timezone_name()))
            value = int(start.timestamp())
            if value <= 0 or value > int(datetime.now().timestamp()):
                raise ValueError("同步起始时间必须在过去且晚于 Unix 纪元")
            target = state / "bootstrap.json"
            if target.exists():
                if json.loads(target.read_text())["start_timestamp"] != value:
                    raise SyncError("bootstrap_conflict", "首次起点已固定，不能静默变更；请先处理已有状态。", exit_code=5)
            else:
                atomic_json(target, {"start_timestamp": value, "source": "user_selected"}, create_only=True)
    except (OSError, ValueError, KeyError) as exc:
        raise SyncError("configuration_error", str(exc), exit_code=2) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault-root", help="absolute knowledge-vault root; defaults to local configuration")
    parser.add_argument("--start-from", help="first synchronization start date or ISO datetime; never a completed watermark")
    parser.add_argument(
        "--output",
        default=SYNC_QUEUE_RELATIVE.as_posix(),
        help="Agent-root-relative queue path under .local/sync-feishu-recordings",
    )
    parser.add_argument("--lark-cli", default="lark-cli", help="lark-cli executable")
    parser.add_argument("--resume", action="store_true", help="continue unfinished source pagination")
    parser.add_argument(
        "--initialize-ledger",
        action="store_true",
        help="create the Agent sync ledger from all verified local Feishu chains",
    )
    parser.add_argument("--max-pages", type=int, default=5, choices=range(1, 6))
    parser.add_argument("--mark", metavar="ITEM_KEY", help="update one queue item")
    parser.add_argument("--item-status", choices=sorted(ALLOWED_ITEM_STATUSES))
    parser.add_argument("--message", default="")
    parser.add_argument("--transcription-provider", choices=("siliconflow", "aliyun"))
    parser.add_argument("--transcription-mode", choices=("single", "multi"))
    parser.add_argument("--transcription-bundle")
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if sum(bool(value) for value in (args.mark, args.resume, args.initialize_ledger)) > 1:
        parser.error("--mark, --resume, and --initialize-ledger are mutually exclusive")
    if bool(args.mark) != bool(args.item_status):
        parser.error("--mark and --item-status must be provided together")
    try:
        prepare_sync(args)
        result = (
            mark(args)
            if args.mark
            else initialize_sync_ledger(args)
            if args.initialize_ledger
            else discover(args)
        )
        emit({"ok": True, **result})
    except SyncError as error:
        status = (
            "blocked"
            if error.error_type in {
                "all_sources_unavailable",
                "local_baseline_unavailable",
                "remote_baseline_unavailable",
                "needs_user_auth",
                "missing_scope",
                "permission_denied",
            }
            else "failed"
        )
        emit(
            {
                "ok": False,
                "status": status,
                "error": {
                    "type": error.error_type,
                    "message": error.message,
                    "details": error.details,
                },
            }
        )
        raise SystemExit(error.exit_code)


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    from kb_runtime import activate_timezone
    activate_timezone()
    main()
