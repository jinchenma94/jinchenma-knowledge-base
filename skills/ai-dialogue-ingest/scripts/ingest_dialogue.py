#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from kb_runtime import resolve_vault, timezone_name
from typing import Any
from zoneinfo import ZoneInfo

SKILL_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = SKILL_ROOT.parents[1]
KNOWLEDGE_BASE_AGENT_ROOT = REPO_ROOT
SCHEMA_PATH = KNOWLEDGE_BASE_AGENT_ROOT / "config" / "knowledge-base" / "知识库Schema.json"
RESOLVER = KNOWLEDGE_BASE_AGENT_ROOT / "scripts" / "resolve-location.py"


class IngestError(ValueError):
    pass


@dataclass(frozen=True)
class Message:
    role: str
    text: str
    turn_number: int


def _load_json(path: Path) -> list[dict[str, Any]]:
    raw = path.read_bytes()
    data: Any = json.loads(raw.decode("utf-8"))
    while isinstance(data, str):
        data = json.loads(data)
    pages = data if isinstance(data, list) else [data]
    if not pages or not all(isinstance(page, dict) for page in pages):
        raise IngestError("source_json_must_contain_thread_pages")
    return pages


def _has_truncation_marker(value: Any) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower() in {"truncated", "istruncated", "is_truncated"} and item is True:
                return True
            if _has_truncation_marker(item):
                return True
    elif isinstance(value, list):
        return any(_has_truncation_marker(item) for item in value)
    return False


def _extract_source(
    pages: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[Message]]:
    if _has_truncation_marker(pages):
        raise IngestError("source_contains_truncated_items")
    if any(page.get("source_kind") == "codex_browser" for page in pages):
        if len(pages) != 1:
            raise IngestError("browser_source_must_be_one_capture")
        return _extract_browser_source(pages[0])
    thread_ids: set[str] = set()
    thread_meta: dict[str, Any] | None = None
    turns_by_id: dict[str, dict[str, Any]] = {}
    for index, response in enumerate(pages):
        page, thread, turns = response.get("page"), response.get("thread"), response.get("turns")
        if not isinstance(page, dict) or not isinstance(thread, dict) or not isinstance(turns, list):
            raise IngestError("source_page_shape_invalid")
        if page.get("order") not in {"newest_first", "oldest_first"}:
            raise IngestError("source_order_unknown")
        expected_has_more = index < len(pages) - 1
        if page.get("hasMore") is not expected_has_more:
            raise IngestError("source_pagination_incomplete")
        if not expected_has_more and page.get("nextCursor") is not None:
            raise IngestError("source_pagination_incomplete")
        thread_id = thread.get("id")
        if not isinstance(thread_id, str) or not thread_id:
            raise IngestError("source_thread_id_missing")
        thread_ids.add(thread_id)
        thread_meta = thread_meta or thread
        for turn in turns:
            if not isinstance(turn, dict) or not isinstance(turn.get("id"), str):
                raise IngestError("source_turn_shape_invalid")
            if turn["id"] in turns_by_id:
                raise IngestError("source_turn_duplicate")
            turns_by_id[turn["id"]] = turn
    if len(thread_ids) != 1 or thread_meta is None:
        raise IngestError("source_pages_mix_threads")

    turns = list(turns_by_id.values())
    completed = [turn for turn in turns if turn.get("status") == "completed"]
    incomplete = [turn for turn in turns if turn.get("status") != "completed"]
    if not completed:
        raise IngestError("source_has_no_completed_turns")
    if any(turn.get("error") for turn in completed):
        raise IngestError("source_completed_turn_has_error")
    completed.sort(key=lambda turn: (float(turn.get("startedAt", 0)), turn["id"]))
    newest_completed = float(completed[-1].get("startedAt", 0))
    if any(float(turn.get("startedAt", 0)) < newest_completed for turn in incomplete):
        raise IngestError("source_has_incomplete_turn_inside_saved_range")

    messages: list[Message] = []
    for turn_number, turn in enumerate(completed, start=1):
        items = turn.get("items")
        if not isinstance(items, list):
            raise IngestError("source_turn_items_missing")
        turn_roles: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                raise IngestError("source_item_shape_invalid")
            if item.get("type") == "userMessage":
                content = item.get("content")
                if not isinstance(content, list) or any(
                    not isinstance(block, dict)
                    or block.get("type") != "text"
                    or not isinstance(block.get("text"), str)
                    for block in content
                ):
                    raise IngestError("source_user_message_not_complete_text")
                messages.append(Message("用户", "".join(block["text"] for block in content), turn_number))
                turn_roles.add("用户")
            elif item.get("type") == "agentMessage":
                text = item.get("text")
                if not isinstance(text, str):
                    raise IngestError("source_agent_message_not_complete_text")
                messages.append(Message("AI", text, turn_number))
                turn_roles.add("AI")
        if turn_roles != {"用户", "AI"}:
            raise IngestError("source_completed_turn_missing_visible_role")
    return thread_meta, completed, messages


def _extract_browser_source(
    source: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[Message]]:
    """Validate a browser capture without inventing API pages or turn times."""
    thread, capture, turns = source.get("thread"), source.get("capture"), source.get("turns")
    if not isinstance(thread, dict) or not isinstance(thread.get("id"), str) or not thread["id"]:
        raise IngestError("source_thread_id_missing")
    if not isinstance(capture, dict) or any(
        capture.get(key) is not True for key in ("top_reached", "bottom_reached", "no_gaps")
    ):
        raise IngestError("browser_source_range_unverified")
    if capture.get("browser") != "iab" or capture.get("text_format") not in {"copied_markdown", "rendered_text"}:
        raise IngestError("browser_source_method_invalid")
    if capture.get("url") != f"https://chatgpt.com/c/{thread['id']}":
        raise IngestError("browser_source_url_mismatch")
    if not isinstance(capture.get("captured_at"), (int, float)):
        raise IngestError("browser_source_capture_time_missing")
    if not isinstance(turns, list) or not turns:
        raise IngestError("source_has_no_completed_turns")
    messages: list[Message] = []
    ids: set[str] = set()
    for number, turn in enumerate(turns, 1):
        if not isinstance(turn, dict) or turn.get("position") != number:
            raise IngestError("browser_source_order_or_gap_invalid")
        items = turn.get("items")
        if not isinstance(items, list) or not items:
            raise IngestError("source_turn_items_missing")
        roles: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                raise IngestError("source_item_shape_invalid")
            role, message_id, value = item.get("role"), item.get("id"), item.get("text")
            if role not in {"用户", "AI"} or not isinstance(value, str) or not value:
                raise IngestError("browser_source_message_invalid")
            if not isinstance(message_id, str) or not message_id or message_id in ids:
                raise IngestError("browser_source_message_id_invalid_or_duplicate")
            ids.add(message_id)
            roles.add(role)
            messages.append(Message(role, value, number))
        if roles != {"用户", "AI"}:
            raise IngestError("source_completed_turn_missing_visible_role")
    return {**thread, "browser_capture": capture}, turns, messages


def _resolve_vault_root(explicit: Path | None) -> Path:
    if explicit is not None:
        return resolve_vault(explicit)
    result = subprocess.run(
        ["python3", str(RESOLVER), "brain_root"],
        check=True,
        capture_output=True,
        text=True,
    )
    return Path(result.stdout.strip()).resolve()


def _page_prefix(name: str) -> Path:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    page_type = next(item for item in schema["page_types"] if item["name"] == name)
    return Path(page_type["paths"][0])


def _local_time(timestamp: float, timezone: str) -> datetime:
    return datetime.fromtimestamp(timestamp, ZoneInfo(timezone)).replace(tzinfo=None)


def _safe_topic(title: str) -> str:
    topic = re.sub(r"\s+", "-", title.strip())
    topic = re.sub(r'[\\/:*?"<>|#\[\]]+', "-", topic)
    topic = re.sub(r"-+", "-", topic).strip("-.")
    if not topic:
        raise IngestError("source_title_cannot_form_filename")
    return topic[:80].rstrip("-.")


def _render_page(
    thread: dict[str, Any],
    turns: list[dict[str, Any]],
    messages: list[Message],
    timezone: str,
    title_override: str | None,
) -> tuple[str, bytes, datetime]:
    title = title_override or thread.get("title")
    if not isinstance(title, str) or not title.strip():
        raise IngestError("source_title_missing")
    title = title.strip()
    capture = thread.get("browser_capture")
    created_value = thread.get("createdAt", capture["captured_at"] if capture else turns[0].get("startedAt"))
    if not isinstance(created_value, (int, float)):
        raise IngestError("source_created_time_missing")
    created = _local_time(float(created_value), timezone)
    if capture:
        captured = _local_time(float(capture["captured_at"]), timezone)
        boundary = (
            f"完整保存网页当前分支全部 {len(turns)} 个已完成轮次。"
            f"来源：{capture['url']}；Codex 内置浏览器，采集于 {captured.isoformat(timespec='seconds')}（{timezone}）。"
            f"正文形式：{capture['text_format']}；未推测各轮消息时间或不可见分支。"
            + ("创建时间使用采集时间。" if "createdAt" not in thread else "")
        )
    else:
        started = _local_time(float(turns[0]["startedAt"]), timezone)
        ended = _local_time(float(turns[-1].get("completedAt", turns[-1]["startedAt"])), timezone)
        boundary = (
            f"完整保存该 AI 对话中全部 {len(turns)} 个已完成轮次"
            f"（{started.isoformat(timespec='seconds')} 至 {ended.isoformat(timespec='seconds')}，{timezone}）。"
        )
    body = (
        f"# {title} 原始对话\n\n"
        f"> 任务标题：{title}\n>\n"
        f"> 任务 ID：{thread['id']}\n>\n"
        f"> 保存边界：{boundary}"
        "仅保留用户与 AI 可见文本。\n\n"
    )
    sections: list[str] = []
    occurrences: dict[tuple[int, str], int] = {}
    for (turn_number, role), group in groupby(messages, key=lambda message: (message.turn_number, message.role)):
        key = (turn_number, role)
        occurrences[key] = occurrences.get(key, 0) + 1
        continuation = f"（续 {occurrences[key]}）" if occurrences[key] > 1 else ""
        # Group consecutive messages without changing visible text or message order.
        text = "\n\n".join(message.text for message in group)
        sections.append(f"## 第 {turn_number} 轮 · {role}{continuation}\n\n{text}\n")
    body += "\n".join(sections)
    body_bytes = body.encode("utf-8")
    frontmatter = (
        "---\n"
        'type: AI对话\n'
        'protected: true\n'
        f'created: {created.isoformat(timespec="seconds")}\n'
        "---\n"
    )
    return title, frontmatter.encode("utf-8") + body_bytes, created


def _atomic_create(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise IngestError("target_already_exists")
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=f".{target.name}.", delete=False
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o644)
        os.link(temp_path, target)
        temp_path.unlink()
        temp_path = None
        directory_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except FileExistsError as exc:
        raise IngestError("target_already_exists") from exc
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def ingest(
    source_json: Path,
    vault_root: Path | None = None,
    timezone: str = "Asia/Shanghai",
    title_override: str | None = None,
    commit: bool = False,
    push: bool = False,
) -> dict[str, Any]:
    if push and not commit:
        raise IngestError("push_requires_commit")
    pages = _load_json(source_json)
    thread, turns, messages = _extract_source(pages)
    vault = _resolve_vault_root(vault_root)
    title, page_bytes, created = _render_page(
        thread, turns, messages, timezone, title_override
    )
    relative = (
        _page_prefix("AI对话")
        / created.strftime("%Y")
        / created.strftime("%Y-%m")
        / f"{created.strftime('%Y%m%d')}-{_safe_topic(title)}-原始对话.md"
    )
    target = vault / relative
    _atomic_create(target, page_bytes)
    written = target.read_bytes()
    if written != page_bytes:
        raise IngestError("written_page_reread_mismatch")
    result: dict[str, Any] = {
        "status": "completed",
        "owner": "ai-dialogue-ingest",
        "inputs": {
            "thread_id": thread["id"],
            "turns": len(turns),
            "messages": len(messages),
        },
        "outputs": {"path": str(target)},
        "source_status": "complete",
        "validation": "atomic_create_and_bytes_verified",
        "gaps": [],
        "next_confirmation": None,
    }
    if commit:
        try:
            relative_text = relative.as_posix()
            _git(vault, "add", "--", relative_text)
            _git(vault, "commit", "--only", "-m", f"保存 {title} AI 原始对话", "--", relative_text)
            result["outputs"]["commit"] = _git(vault, "rev-parse", "HEAD")
            if push:
                branch = _git(vault, "branch", "--show-current")
                _git(vault, "push", "origin", branch)
                result["outputs"]["pushed"] = f"origin/{branch}"
        except subprocess.CalledProcessError as exc:
            result["status"] = "partial"
            result["gaps"] = [{
                "step": "push" if push and "commit" in result["outputs"] else "commit",
                "error": (exc.stderr or exc.stdout or str(exc)).strip(),
            }]
    return result


def save_note(
    dialogue_file: Path,
    note_body_file: Path,
    vault_root: Path | None = None,
    timezone: str = "Asia/Shanghai",
    title_override: str | None = None,
    topics: list[str] | None = None,
) -> dict[str, Any]:
    """Save model-organized prose separately from its protected source."""
    vault = _resolve_vault_root(vault_root)
    dialogue = dialogue_file.resolve()
    if not dialogue.is_relative_to((vault / _page_prefix("AI对话")).resolve()):
        raise IngestError("dialogue_outside_source_directory")
    source = dialogue.read_text(encoding="utf-8")
    head, _, rest = source.removeprefix("---\n").partition("\n---\n")
    if not source.startswith("---\n") or not re.search(r'^type: "?AI对话"?$', head, re.M):
        raise IngestError("dialogue_not_ingested_source")
    heading = next((line for line in rest.splitlines() if line.startswith("# ")), None)
    if heading is None:
        raise IngestError("dialogue_title_missing")
    source_title = heading.removeprefix("# ").strip()
    if not source_title:
        raise IngestError("dialogue_title_missing")
    title = title_override or source_title.removesuffix(" 原始对话") + " 讨论笔记"
    if not title.strip():
        raise IngestError("note_title_missing")
    prose = note_body_file.read_text(encoding="utf-8")
    if not prose.strip():
        raise IngestError("note_body_empty")
    created = datetime.now(ZoneInfo(timezone)).replace(tzinfo=None)
    link = dialogue.relative_to(vault).with_suffix("").as_posix()
    topic_lines = "".join(f"  - {json.dumps(topic, ensure_ascii=False)}\n" for topic in topics or [])
    page_bytes = (
        "---\n"
        "type: 知识\n"
        f'created: {created.isoformat(timespec="seconds")}\n'
        + (f"topics:\n{topic_lines}" if topic_lines else "")
        + "derived_from:\n"
        f"  - {json.dumps(f'[[{dialogue.stem}]]', ensure_ascii=False)}\n"
        "---\n"
        f"# {title}\n\n"
        f"来源：[[{link}|完整原始对话]]。本页为创作素材整理，原话以原稿为准。\n\n"
        + prose
    ).encode("utf-8")
    target = vault / _page_prefix("知识") / f"{_safe_topic(title)}.md"
    _atomic_create(target, page_bytes)
    if target.read_bytes() != page_bytes:
        raise IngestError("written_note_reread_mismatch")
    return {
        "status": "completed",
        "owner": "ai-dialogue-ingest",
        "inputs": {"dialogue_path": str(dialogue)},
        "outputs": {"path": str(target)},
        "source_status": "saved_dialogue",
        "validation": "atomic_create_and_bytes_verified",
        "gaps": [],
        "next_confirmation": None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Save an AI dialogue or its organized note into the Markdown vault.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--source-json", type=Path)
    mode.add_argument("--dialogue-file", type=Path)
    parser.add_argument("--note-body-file", type=Path)
    parser.add_argument("--vault-root", type=Path)
    parser.add_argument("--timezone", default=timezone_name())
    parser.add_argument("--title")
    parser.add_argument("--topic", action="append", default=[], help="Wiki link to an existing 主题 page; repeatable")
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--push", action="store_true")
    args = parser.parse_args()
    if args.dialogue_file and (not args.note_body_file or args.commit or args.push):
        parser.error("--dialogue-file requires --note-body-file; commit both outputs after organizing")
    if args.source_json and args.note_body_file:
        parser.error("--note-body-file requires --dialogue-file")
    try:
        if args.dialogue_file:
            result = save_note(
                dialogue_file=args.dialogue_file,
                note_body_file=args.note_body_file,
                vault_root=args.vault_root,
                timezone=args.timezone,
                title_override=args.title,
                topics=args.topic,
            )
        else:
            result = ingest(
                source_json=args.source_json,
                vault_root=args.vault_root,
                timezone=args.timezone,
                title_override=args.title,
                commit=args.commit,
                push=args.push,
            )
    except (IngestError, OSError, json.JSONDecodeError, subprocess.CalledProcessError) as exc:
        result = {
            "status": "blocked" if isinstance(exc, IngestError) else "failed",
            "owner": "ai-dialogue-ingest",
            "gaps": [str(exc)],
            "next_confirmation": None,
        }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "completed" else 1


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    from kb_runtime import activate_timezone
    activate_timezone()
    raise SystemExit(main())
