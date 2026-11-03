#!/usr/bin/env python3
"""Validate meeting artifacts and the required propagation matrix."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any


TEACHING_REQUIRED_SECTIONS = ("活动信息", "课程摘要", "教学设计与现场反馈", "教学内容记录", "课后事项", "证据限制", "转写校正清单", "原始来源")
MEETING_REQUIRED_SECTIONS = ("Summary", "Key Decisions", "Action Items", "Discussion Notes")
EXCHANGE_REQUIRED_SECTIONS = (
    "摘要",
    "重点内容",
    "对你的启示",
    "未决问题与可能后续",
    "转写校正清单",
    "原始来源",
)


class PropagationError(Exception):
    def __init__(self, error_type: str, message: str, *, exit_code: int = 2) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.message = message
        self.exit_code = exit_code


def emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def resolve_root(raw: str) -> Path:
    candidate = Path(raw)
    if not candidate.is_absolute() or ".." in candidate.parts:
        raise PropagationError("unsafe_vault_root", "--vault-root must be absolute without '..'.")
    if candidate.is_symlink():
        raise PropagationError("symlink_root", "--vault-root must not be a symbolic link.")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise PropagationError("vault_unavailable", str(exc)) from exc
    if not resolved.is_dir():
        raise PropagationError("not_directory", f"Vault root is not a directory: {resolved}")
    return resolved


def resolve_relative(root: Path, raw: str, label: str) -> Path:
    relative = Path(raw)
    if relative.is_absolute() or ".." in relative.parts:
        raise PropagationError("unsafe_path", f"{label} must be a relative path inside the vault.")
    unresolved = root / relative
    if unresolved.is_symlink():
        raise PropagationError("symlink_artifact", f"{label} must not be a symbolic link: {raw}")
    try:
        path = unresolved.resolve(strict=True)
    except OSError as exc:
        raise PropagationError("artifact_missing", f"{label} is unavailable: {exc}") from exc
    if root not in path.parents or not path.is_file():
        raise PropagationError("path_escape", f"{label} is outside the vault: {raw}")
    return path


def receipt(
    *,
    status_value: str,
    inputs: dict[str, Any],
    outputs: dict[str, Any],
    validation: dict[str, Any],
    gaps: list[Any],
) -> dict[str, Any]:
    return {
        "status": status_value,
        "owner": "meeting-ingestion",
        "inputs": inputs,
        "outputs": outputs,
        "source_status": "protected_and_verified" if not any(
            isinstance(gap, dict) and gap.get("code", "").startswith("source_") for gap in gaps
        ) else "invalid",
        "validation": validation,
        "gaps": gaps,
        "next_confirmation": None,
    }


def backlink_present(text: str, meeting_relative: str) -> bool:
    target = meeting_relative[:-3] if meeting_relative.endswith(".md") else meeting_relative
    stem = Path(target).name
    patterns = (
        rf"\[\[{re.escape(target)}(?:[#|][^\]]+)?\]\]",
        rf"\[\[{re.escape(stem)}(?:[#|][^\]]+)?\]\]",
        rf"\]\([^)]*{re.escape(Path(meeting_relative).name)}\)",
    )
    return any(re.search(pattern, text) for pattern in patterns)


def validate(args: argparse.Namespace) -> dict[str, Any]:
    root = resolve_root(args.vault_root)
    receipt_path = resolve_relative(root, args.receipt, "receipt")
    try:
        plan = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise PropagationError("invalid_receipt", str(exc)) from exc
    if not isinstance(plan, dict):
        raise PropagationError("invalid_receipt", "Receipt must be a JSON object.")
    gaps: list[dict[str, Any]] = []

    meeting_relative = plan.get("meeting_page")
    if not isinstance(meeting_relative, str):
        raise PropagationError("invalid_receipt", "meeting_page is required.")
    meeting_path = resolve_relative(root, meeting_relative, "meeting page")
    meeting_text = meeting_path.read_text(encoding="utf-8")
    page_kind = plan.get("page_kind", "meeting")
    if page_kind not in {"meeting", "exchange", "teaching"}:
        raise PropagationError("invalid_receipt", "page_kind must be meeting, exchange or teaching.")
    required_sections = (
        TEACHING_REQUIRED_SECTIONS if page_kind == "teaching" else EXCHANGE_REQUIRED_SECTIONS if page_kind == "exchange" else MEETING_REQUIRED_SECTIONS
    )
    section_results: dict[str, bool] = {}
    for section in required_sections:
        found = bool(re.search(rf"(?m)^##\s+{re.escape(section)}\s*$", meeting_text))
        section_results[section] = found
        if not found:
            gaps.append({"code": "meeting_section_missing", "section": section})

    source_results: list[dict[str, Any]] = []
    sources = plan.get("protected_sources")
    if not isinstance(sources, list) or not sources:
        gaps.append({"code": "source_list_missing"})
        sources = []
    for source in sources:
        if not isinstance(source, dict) or not isinstance(source.get("path"), str):
            gaps.append({"code": "source_entry_invalid"})
            continue
        try:
            source_path = resolve_relative(root, source["path"], "protected source")
        except PropagationError as exc:
            gaps.append({"code": "source_missing", "path": source.get("path"), "message": exc.message})
            continue
        actual = digest(source_path.read_bytes())
        expected = source.get("sha256")
        valid = isinstance(expected, str) and expected == actual
        source_results.append({"path": source["path"], "sha256": actual, "valid": valid})
        if not valid:
            gaps.append(
                {
                    "code": "source_hash_mismatch",
                    "path": source["path"],
                    "expected": expected,
                    "actual": actual,
                }
            )

    entity_results: list[dict[str, Any]] = []
    entities = plan.get("entities")
    if not isinstance(entities, list):
        gaps.append({"code": "entity_matrix_missing"})
        entities = []
    for entity in entities:
        if not isinstance(entity, dict) or not isinstance(entity.get("entity_page"), str):
            gaps.append({"code": "entity_entry_invalid"})
            continue
        result = {"entity_page": entity["entity_page"]}
        try:
            entity_path = resolve_relative(root, entity["entity_page"], "entity page")
            entity_text = entity_path.read_text(encoding="utf-8")
            result["exists"] = True
        except (PropagationError, UnicodeError) as exc:
            result["exists"] = False
            gaps.append({"code": "entity_page_missing", "entity_page": entity["entity_page"], "message": str(exc)})
            entity_results.append(result)
            continue
        for field in ("relationship", "timeline"):
            evidence_field = f"{field}_evidence"
            evidence = entity.get(evidence_field)
            verified = isinstance(evidence, str) and bool(evidence.strip()) and evidence in entity_text
            result[f"{field}_verified"] = verified
            if not verified:
                gaps.append(
                    {
                        "code": f"entity_{field}_unverified",
                        "entity_page": entity["entity_page"],
                        "evidence": evidence,
                    }
                )
        actual_backlink = backlink_present(entity_text, meeting_relative)
        result["backlink_verified"] = actual_backlink
        if not actual_backlink:
            gaps.append({"code": "entity_backlink_unverified", "entity_page": entity["entity_page"]})
        entity_results.append(result)

    propagation_results: dict[str, list[dict[str, Any]]] = {"decisions": [], "action_items": []}
    for collection, page_field in (("decisions", "target_page"), ("action_items", "owner_page")):
        values = plan.get(collection)
        if not isinstance(values, list):
            gaps.append({"code": f"{collection}_matrix_missing"})
            values = []
        for item in values:
            if not isinstance(item, dict) or not isinstance(item.get(page_field), str):
                gaps.append({"code": f"{collection}_entry_invalid"})
                continue
            evidence = item.get("evidence")
            entry = {
                page_field: item[page_field],
                "evidence": evidence,
                "propagated": item.get("propagated") is True,
            }
            try:
                target_path = resolve_relative(root, item[page_field], page_field)
                target_text = target_path.read_text(encoding="utf-8")
                entry["target_exists"] = True
                entry["evidence_verified"] = (
                    isinstance(evidence, str)
                    and bool(evidence.strip())
                    and evidence in target_text
                )
            except (PropagationError, UnicodeError):
                entry["target_exists"] = False
                entry["evidence_verified"] = False
            if (
                not entry["propagated"]
                or not entry["target_exists"]
                or not entry["evidence_verified"]
            ):
                gaps.append(
                    {
                        "code": f"{collection}_propagation_incomplete",
                        page_field: item[page_field],
                        "evidence": evidence,
                    }
                )
            propagation_results[collection].append(entry)

    return receipt(
        status_value="completed" if not gaps else "partial",
        inputs={
            "receipt": receipt_path.relative_to(root).as_posix(),
            "meeting_page": meeting_relative,
        },
        outputs={
            "meeting_sections": section_results,
            "protected_sources": source_results,
            "entities": entity_results,
            **propagation_results,
        },
        validation={
            "meeting_page_sha256": digest(meeting_path.read_bytes()),
            "page_kind": page_kind,
            "required_sections": len(required_sections),
            "gaps": len(gaps),
        },
        gaps=gaps,
    )


def build_parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description=__doc__)
    value.add_argument("--vault-root", required=True)
    value.add_argument("--receipt", required=True, help="Receipt JSON relative to vault root.")
    return value


def main() -> int:
    try:
        result = validate(build_parser().parse_args())
        emit(result)
        return 0 if result["status"] == "completed" else 1
    except PropagationError as exc:
        emit(
            receipt(
                status_value="failed",
                inputs={},
                outputs={},
                validation={"error_type": exc.error_type},
                gaps=[exc.message],
            )
        )
        return exc.exit_code
    except Exception as exc:  # pragma: no cover
        print(f"meeting propagation validator internal error: {exc}", file=sys.stderr)
        emit(
            receipt(
                status_value="failed",
                inputs={},
                outputs={},
                validation={"error_type": "internal_error"},
                gaps=[str(exc)],
            )
        )
        return 70


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    from kb_runtime import activate_timezone
    activate_timezone()
    sys.exit(main())
