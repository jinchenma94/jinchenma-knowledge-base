#!/usr/bin/env python3
"""Route a recording opened with an explicit personal-thought declaration to 10-随记/."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


SKILLS_ROOT = Path(__file__).resolve().parents[2]
AGENT_ROOT = SKILLS_ROOT.parent
VALIDATOR = AGENT_ROOT / "scripts" / "validate_frontmatter.py"
THOUGHT_ROOT = Path("10-随记")
TRANSCRIPT_ROOT = Path("12-逐字稿")
# discover_feishu_records.py recognizes routed pages by this exact Frontmatter value.
THOUGHT_SOURCE = "飞书录音"

OPENING_UTTERANCES = 3
OPENING_SECONDS = 30.0
OPENING_CHARS = 80

HEADING_RE = re.compile(r"^(?P<speaker>.+?)\s+(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})(?:\.\d{3})?\s*$")
HEADER_LINE_RE = re.compile(r"^(?P<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*\|")
CREATED_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}:\d{2})")
GAP = r"[^，。！？、,.!?]"
THOUGHT = r"(?:临时(?:的|性的?)?(?:想法|念头|思考|感想|灵感)|随想|随感|闪念|灵感|个人的?(?:想法|思考))"
DECLARATIONS = (
    re.compile(rf"(?:接下来|下面|以下|这段|这一段|这条|这是){GAP}{{0,10}}?{THOUGHT}"),
    re.compile(r"(?:^|[，。！？、,.!?])(?:我|现在)*(?:有|来?说|讲|记)?(?:一?个|点)?临时的?(?:想法|念头)"),
    re.compile(rf"记(?:录)?一?(?:下|个|点){GAP}{{0,8}}?(?:想法|念头|思考|灵感|随想)"),
)
NOT_MINE_RE = re.compile(r"他|她|你|您|别人|大家|我们|咱们|各位")
NEGATED_RE = re.compile(r"不是|不算|没有|并非")


class RouteError(RuntimeError):
    def __init__(self, error_type: str, message: str) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.message = message


def parse_utterances(text: str) -> list[dict[str, Any]]:
    """Read Feishu or ASR transcript text as speaker turns, without the export header."""
    lines = text.splitlines()
    if lines and HEADER_LINE_RE.match(lines[0]):
        lines = lines[1:]
    utterances: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    skip_next = False
    for raw in lines:
        line = raw.strip()
        if skip_next:
            skip_next = False
            continue
        if not line:
            continue
        if current is None and line.lower().startswith("keywords"):
            skip_next = True
            continue
        heading = HEADING_RE.match(line)
        if heading:
            current = {
                "speaker": heading["speaker"].strip(),
                "start": int(heading["h"]) * 3600 + int(heading["m"]) * 60 + int(heading["s"]),
                "lines": [],
            }
            utterances.append(current)
            continue
        if current is None:
            current = {"speaker": None, "start": 0, "lines": []}
            utterances.append(current)
        current["lines"].append(line)
    return [item for item in utterances if item["lines"]]


def opening_text(utterances: list[dict[str, Any]]) -> str:
    if not utterances:
        return ""
    first_start = utterances[0]["start"]
    selected = [
        item for item in utterances[:OPENING_UTTERANCES]
        if item["start"] - first_start <= OPENING_SECONDS
    ]
    compact = re.sub(r"\s+", "", "".join("".join(item["lines"]) for item in selected))
    return compact[:OPENING_CHARS]


def is_own_declaration(opening: str, start: int, end: int) -> bool:
    """Judge the whole clause, so a nearby clause like 没有，接下来… cannot veto it."""
    clause_start = max((opening.rfind(mark, 0, start + 1) for mark in "，。！？,.!?"), default=-1) + 1
    clause_end = re.search(r"[，。！？,.!?]", opening[end:])
    clause_tail = opening[end:end + clause_end.start()] if clause_end else opening[end:]
    terminator = clause_end.group(0) if clause_end else ""
    lead_in = opening[clause_start:end]
    return not (
        NOT_MINE_RE.search(lead_in)
        or NEGATED_RE.search(lead_in)
        or terminator in ("？", "?")
        or clause_tail.endswith("吗")
    )


def find_declaration(opening: str, declared_phrase: str | None) -> tuple[str | None, str | None]:
    for pattern in DECLARATIONS:
        for match in pattern.finditer(opening):
            if is_own_declaration(opening, match.start(), match.end()):
                return match.group(0).lstrip("，。！？、,.!?"), "pattern"
    if declared_phrase:
        # Near-synonyms need the agent to cite the speaker's exact words.
        phrase = re.sub(r"\s+", "", declared_phrase)
        index = opening.find(phrase) if len(phrase) >= 4 else -1
        if index >= 0 and is_own_declaration(opening, index, index + len(phrase)):
            return phrase, "cited_phrase"
    return None, None


def classify(text: str, declared_phrase: str | None = None) -> dict[str, Any]:
    utterances = parse_utterances(text)
    opening = opening_text(utterances)
    speakers = sorted({item["speaker"] for item in utterances if item["speaker"]})
    phrase, evidence = find_declaration(opening, declared_phrase)
    if not phrase:
        route = "standard"
    elif len(speakers) <= 1:
        route = "personal_thought"
    else:
        route = "needs_confirmation"
    return {
        "route": route,
        "declaration": phrase,
        "declaration_source": evidence,
        "speakers": speakers,
        "opening": opening,
    }


def spoken_body(text: str) -> str:
    """Keep only the spoken words: one paragraph per speaker turn, nothing rewritten."""
    return "\n\n".join("\n".join(item["lines"]) for item in parse_utterances(text)) + "\n"


def load_sibling(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(module)
    return module


def load_bundle(vault: Path, bundle_arg: str) -> tuple[Path, dict[str, Any], dict[str, Any], str]:
    bundle_path = (vault / bundle_arg).resolve()
    try:
        bundle_path.relative_to(vault / ".临时")
    except ValueError as exc:
        raise RouteError("bundle_invalid", "meeting-bundle.json must stay inside .临时.") from exc
    try:
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        transcript = bundle["transcript"]
        transcript_path = (bundle_path.parent / transcript["content_path"]).resolve()
        transcript_path.relative_to(bundle_path.parent)
        raw = transcript_path.read_bytes()
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise RouteError("bundle_invalid", f"Meeting Bundle is unreadable: {exc}") from exc
    if hashlib.sha256(raw).hexdigest() != transcript.get("sha256") or len(raw) != transcript.get("bytes"):
        raise RouteError("bundle_invalid", "Transcript does not match the Meeting Bundle fingerprint.")
    return bundle_path, bundle, transcript, raw.decode("utf-8")


def resolve_source(bundle: dict[str, Any], transcript: dict[str, Any]) -> tuple[str, list[str]]:
    urls = [transcript.get("source_url"), bundle.get("entry_url")]
    source_url = next((url for url in urls if isinstance(url, str) and "/minutes/" in url), None)
    source_url = source_url or next((url for url in urls if isinstance(url, str) and url), None)
    if not source_url:
        raise RouteError("source_missing", "The Meeting Bundle has no source URL.")
    tail = source_url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    tokens = {tail, bundle.get("minute_token"), transcript.get("minute_token"), bundle.get("doc_token")}
    return source_url, sorted(token for token in tokens if isinstance(token, str) and token)


def resolve_created(
    explicit: str | None, bundle: dict[str, Any], transcript: dict[str, Any], text: str
) -> tuple[str, str]:
    for value, origin in (
        (explicit, "argument"),
        (bundle.get("recorded_start"), "recorded_start"),
        (transcript.get("recorded_start"), "recorded_start"),
    ):
        match = CREATED_RE.match(str(value or ""))
        if match:
            return f"{match[1]}T{match[2]}", origin
    first_line = text.splitlines()[0] if text else ""
    header = HEADER_LINE_RE.match(first_line)
    if header:
        return header["time"].replace(" ", "T"), "transcript_header"
    raise RouteError("created_missing", "No recording time is available; pass --recorded-start.")


def existing_pages(vault: Path, root: Path, tokens: list[str], *, frontmatter_only: bool) -> list[str]:
    found = []
    directory = vault / root
    if directory.is_dir():
        for path in sorted(directory.rglob("*.md")):
            with path.open("rb") as handle:
                head = handle.read(4096).decode("utf-8", errors="ignore")
            if frontmatter_only:
                closing = head.find("\n---", 4)
                head = head[:closing] if head.startswith("---\n") and closing > 0 else ""
            if any(token in head for token in tokens):
                found.append(path.relative_to(vault).as_posix())
    return found


def cleanup_temporary(vault: Path, bundle_path: Path, transcript: dict[str, Any], page: Path) -> str:
    if transcript.get("source_kind") == "external_asr":
        cleaner = load_sibling(Path(__file__).with_name("cleanup_external_asr_recording.py"), "cleanup_external_asr")
        # The page keeps spoken words, not the raw ASR text; publish already verified its bytes.
        cleaner.cleanup(vault, bundle_path, page, payload_verified=True)
        return "external_asr"
    shutil.rmtree(bundle_path.parent)
    return "bundle_directory"


def publish(args: argparse.Namespace) -> dict[str, Any]:
    vault = Path(args.vault_root).expanduser().resolve(strict=True)
    bundle_path, bundle, transcript, text = load_bundle(vault, args.meeting_bundle)
    decision = classify(text, args.declared_phrase)
    if decision["route"] != "personal_thought" and not args.user_confirmed:
        raise RouteError(
            f"route_{decision['route']}",
            "This recording does not qualify for automatic routing; no page was written.",
        )
    source_url, tokens = resolve_source(bundle, transcript)
    # Transcripts keep some IDs in the body metadata block; a 随记 body may quote any link.
    transcripts = existing_pages(vault, TRANSCRIPT_ROOT, tokens, frontmatter_only=False)
    if transcripts:
        raise RouteError("already_ingested", f"A protected transcript already exists: {transcripts[0]}")
    reused = existing_pages(vault, THOUGHT_ROOT, tokens, frontmatter_only=True)
    if reused:
        return {"status": "reused", "route": "personal_thought", "path": reused[0], "write_verified": True}

    created, created_origin = resolve_created(args.recorded_start, bundle, transcript, text)
    body = (
        Path(args.body_file).expanduser().read_bytes()
        if args.body_file
        else spoken_body(text).encode("utf-8")
    )
    if not body.strip():
        raise RouteError("body_empty", "The recording has no spoken text to save.")
    capture = load_sibling(SKILLS_ROOT / "capture/scripts/save_capture.py", "save_capture")
    moment = capture.parse_created(created)
    _, filename_title = capture.normalize_title(args.title, "随记")
    parent = vault / THOUGHT_ROOT / f"{moment:%Y}" / f"{moment:%Y-%m}"
    parent.mkdir(parents=True, exist_ok=True)
    target = capture.choose_target(parent, f"{moment:%Y%m%d}-{moment:%H%M%S}-{filename_title}.md")
    frontmatter = "\n".join([
        "---",
        "type: 随记",
        f"created: {created}",
        "protected: true",
        f"source: {THOUGHT_SOURCE}",
        f"source_url: {json.dumps(source_url, ensure_ascii=False)}",
        "---",
        "",
    ]).encode("utf-8")
    capture.atomic_create(target, frontmatter + body)
    if target.read_bytes() != frontmatter + body:
        raise RouteError("write_unverified", f"Written page differs from prepared bytes: {target}")
    relative = target.relative_to(vault).as_posix()
    validation = subprocess.run(
        [sys.executable, str(VALIDATOR), "--new-page", "--vault-root", str(vault), relative],
        capture_output=True, text=True,
    )
    if validation.returncode != 0:
        raise RouteError("frontmatter_invalid", validation.stdout or validation.stderr)
    return {
        "status": "completed",
        "route": "personal_thought",
        "path": relative,
        "created": created,
        "created_origin": created_origin,
        "source_url": source_url,
        "body_sha256": hashlib.sha256(body).hexdigest(),
        "body_bytes": len(body),
        "write_verified": True,
        "frontmatter_valid": True,
        "declaration": decision["declaration"],
        "user_confirmed": bool(args.user_confirmed),
        "temporary_cleanup": cleanup_temporary(vault, bundle_path, transcript, target),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault-root", required=True)
    parser.add_argument("--meeting-bundle", required=True, help="vault-relative meeting-bundle.json")
    parser.add_argument("--declared-phrase", help="exact opening words that declare a personal thought")
    parser.add_argument("--publish", action="store_true", help="save to 10-随记/ instead of only classifying")
    parser.add_argument("--title", help="neutral short title, used only in the filename")
    parser.add_argument("--recorded-start")
    parser.add_argument("--body-file", help="spoken text with clear ASR corrections applied")
    parser.add_argument("--user-confirmed", action="store_true", help="the user confirmed this route in chat")
    args = parser.parse_args()
    try:
        if not args.publish:
            vault = Path(args.vault_root).expanduser().resolve(strict=True)
            result = classify(load_bundle(vault, args.meeting_bundle)[3], args.declared_phrase)
        elif not args.title:
            raise RouteError("title_missing", "--publish requires --title.")
        else:
            result = publish(args)
    except (RouteError, OSError) as exc:
        print(json.dumps({
            "status": "failed",
            "error_type": getattr(exc, "error_type", "os_error"),
            "message": str(exc),
        }, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
