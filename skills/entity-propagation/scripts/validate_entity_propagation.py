#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any


SOURCE_TYPES = {"随记", "日记", "AI对话", "逐字稿", "收藏"}
ENTITY_TYPES = {"人物", "组织", "媒体账号", "项目"}
PERSONAL_TARGETS = {
    "个人档案": "99-配置/10-个人资料/个人档案.md",
    "个人状态": "99-配置/10-个人资料/当前状态.md",
    "个人偏好": "99-配置/10-个人资料/价值观与偏好.md",
}
ALLOWED_STATUS = {"awaiting_confirmation", "approved", "partial", "completed"}
ALLOWED_RESOLUTION = {"matched", "new", "ambiguous", "blocked"}
ALLOWED_ACTION = {"create", "update", "skip"}
ALLOWED_TEMPORAL = {"current", "historical", "unknown"}
ALLOWED_CONFIDENCE = {"high", "medium", "low"}
ALLOWED_CONFLICT = {"none", "recorded", "unresolved"}
SENSITIVE_PATTERNS = (
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)\b(?:password|passwd|access[_ -]?token|api[_ -]?key|secret[_ -]?key)\b\s*[:=]"),
    re.compile(r"(?:密码|口令|访问令牌|API ?密钥|密钥|恢复码)\s*[:：]"),
    re.compile(r"(?:身份证|身份证号)\s*[:：]?\s*[1-9]\d{5}(?:19|20)\d{2}[01]\d[0-3]\d{4}[\dXx]"),
)


class ValidationError(Exception):
    pass


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def safe_root(raw: str) -> Path:
    root = Path(raw)
    if not root.is_absolute() or ".." in root.parts or root.is_symlink():
        raise ValidationError("--vault-root 必须是非符号链接的绝对目录")
    resolved = root.resolve(strict=True)
    if not resolved.is_dir():
        raise ValidationError("--vault-root 不是目录")
    return resolved


def safe_relative(root: Path, raw: str, *, must_exist: bool) -> Path:
    rel = Path(raw)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValidationError(f"不安全的知识库相对路径：{raw}")
    candidate = root / rel
    if candidate.is_symlink():
        raise ValidationError(f"不接受符号链接：{raw}")
    resolved = candidate.resolve(strict=must_exist)
    if root != resolved and root not in resolved.parents:
        raise ValidationError(f"路径越出知识库：{raw}")
    if must_exist and not resolved.is_file():
        raise ValidationError(f"文件不存在：{raw}")
    return resolved


def frontmatter_type(text: str) -> str | None:
    match = re.match(r"\A---\r?\n(.*?)\r?\n---\r?\n", text, re.DOTALL)
    if not match:
        return None
    type_match = re.search(r"(?m)^type:\s*[\"']?([^\n\"']+)", match.group(1))
    return type_match.group(1).strip() if type_match else None


def load_schema(path: Path) -> dict[str, tuple[str, ...]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"无法读取 Schema：{exc}") from exc
    pages = payload.get("page_types") if isinstance(payload, dict) else None
    if not isinstance(pages, list):
        raise ValidationError("Schema 缺少 page_types")
    prefixes: dict[str, tuple[str, ...]] = {}
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get("name"), str):
            continue
        values = page.get("paths")
        if isinstance(values, list) and values and all(isinstance(value, str) for value in values):
            prefixes[page["name"]] = tuple(values)
    missing = (SOURCE_TYPES | ENTITY_TYPES) - set(prefixes)
    if missing:
        raise ValidationError(f"Schema 缺少所需页面类型：{sorted(missing)}")
    return prefixes


def contains_sensitive(value: str) -> bool:
    return any(pattern.search(value) for pattern in SENSITIVE_PATTERNS)


def emit(status: str, mode: str, checks: list[dict[str, Any]], gaps: list[dict[str, Any]]) -> None:
    print(json.dumps({
        "status": status,
        "owner": "entity-propagation",
        "mode": mode,
        "checks": checks,
        "gaps": gaps,
        "next_confirmation": None if status == "completed" else "修复 gaps 后重新验证",
    }, ensure_ascii=False, indent=2, sort_keys=True))


def require_string(value: Any, field: str, gaps: list[dict[str, Any]], candidate_id: str | None = None) -> str | None:
    if not isinstance(value, str) or not value.strip():
        gaps.append({"code": "invalid_field", "field": field, "candidate_id": candidate_id})
        return None
    return value.strip()


def validate(root: Path, receipt_path: Path, mode: str, schema_prefixes: dict[str, tuple[str, ...]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    try:
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"无法读取回执：{exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValidationError("回执必须是 schema_version=1 的 JSON 对象")

    gaps: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    status = payload.get("status")
    if status not in ALLOWED_STATUS:
        gaps.append({"code": "invalid_status", "value": status})

    sources = payload.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValidationError("sources 必须是非空数组")
    source_index: dict[str, dict[str, Any]] = {}
    for source in sources:
        if not isinstance(source, dict):
            gaps.append({"code": "invalid_source_entry"})
            continue
        path_value = require_string(source.get("path"), "sources.path", gaps)
        source_type = source.get("type")
        expected_hash = source.get("sha256")
        if not path_value:
            continue
        if path_value in source_index:
            gaps.append({"code": "duplicate_source", "path": path_value})
            continue
        try:
            source_path = safe_relative(root, path_value, must_exist=True)
            source_text = source_path.read_text(encoding="utf-8")
        except (ValidationError, UnicodeError) as exc:
            gaps.append({"code": "source_unavailable", "path": path_value, "message": str(exc)})
            continue
        actual_type = frontmatter_type(source_text)
        actual_hash = sha256(source_path)
        canonical_source_path = any(path_value.startswith(prefix) for prefix in schema_prefixes.get(source_type, ()))
        valid = source_type in SOURCE_TYPES and actual_type == source_type and actual_hash == expected_hash and canonical_source_path
        checks.append({"source": path_value, "type": actual_type, "sha256": actual_hash, "valid": valid})
        if source_type not in SOURCE_TYPES or actual_type != source_type:
            gaps.append({"code": "source_type_mismatch", "path": path_value, "expected": source_type, "actual": actual_type})
        if actual_hash != expected_hash:
            gaps.append({"code": "source_hash_mismatch", "path": path_value, "expected": expected_hash, "actual": actual_hash})
        if not canonical_source_path:
            gaps.append({"code": "source_path_mismatch", "path": path_value, "type": source_type})
        source_index[path_value] = {"path": source_path, "text": source_text, "sha256": actual_hash}

    candidates = payload.get("candidates")
    if not isinstance(candidates, list):
        raise ValidationError("candidates 必须是数组")
    approved = payload.get("approved_candidate_ids")
    if not isinstance(approved, list) or any(not isinstance(value, str) for value in approved):
        raise ValidationError("approved_candidate_ids 必须是字符串数组")
    if len(approved) != len(set(approved)):
        gaps.append({"code": "duplicate_approval"})
    if mode == "candidate" and approved:
        gaps.append({"code": "candidate_mode_has_approvals"})
    if mode in {"prewrite", "postwrite"} and status not in {"approved", "partial", "completed"}:
        gaps.append({"code": "confirmation_missing", "status": status})

    candidate_ids: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, dict):
            gaps.append({"code": "invalid_candidate_entry"})
            continue
        candidate_id = require_string(candidate.get("candidate_id"), "candidate_id", gaps)
        if not candidate_id:
            continue
        if candidate_id in candidate_ids:
            gaps.append({"code": "duplicate_candidate_id", "candidate_id": candidate_id})
            continue
        candidate_ids.add(candidate_id)
        entity_type = candidate.get("entity_type")
        resolution = candidate.get("resolution")
        action = candidate.get("action")
        claim = require_string(candidate.get("claim"), "claim", gaps, candidate_id)
        require_string(candidate.get("claim_kind"), "claim_kind", gaps, candidate_id)
        require_string(candidate.get("proposed_section"), "proposed_section", gaps, candidate_id)
        require_string(candidate.get("significance"), "significance", gaps, candidate_id)
        temporal_scope = candidate.get("temporal_scope")
        confidence = candidate.get("confidence")
        conflict = candidate.get("conflict")
        source = candidate.get("source")

        if entity_type not in ENTITY_TYPES | set(PERSONAL_TARGETS):
            gaps.append({"code": "invalid_entity_type", "candidate_id": candidate_id, "value": entity_type})
        if action not in ALLOWED_ACTION:
            gaps.append({"code": "invalid_action", "candidate_id": candidate_id, "value": action})
        if temporal_scope not in ALLOWED_TEMPORAL:
            gaps.append({"code": "invalid_temporal_scope", "candidate_id": candidate_id, "value": temporal_scope})
        if confidence not in ALLOWED_CONFIDENCE:
            gaps.append({"code": "invalid_confidence", "candidate_id": candidate_id, "value": confidence})
        if not isinstance(conflict, dict) or conflict.get("status") not in ALLOWED_CONFLICT:
            gaps.append({"code": "invalid_conflict", "candidate_id": candidate_id})
        if not isinstance(resolution, dict) or resolution.get("status") not in ALLOWED_RESOLUTION:
            gaps.append({"code": "invalid_resolution", "candidate_id": candidate_id})
            target_path = None
        else:
            target_path = resolution.get("target_path")
        if action != "skip":
            target_path = require_string(target_path, "resolution.target_path", gaps, candidate_id)
            if target_path and not target_path.endswith(".md"):
                gaps.append({"code": "target_not_markdown", "candidate_id": candidate_id, "target_path": target_path})
            if target_path and entity_type in PERSONAL_TARGETS and target_path != PERSONAL_TARGETS[entity_type]:
                gaps.append({"code": "invalid_personal_target", "candidate_id": candidate_id, "target_path": target_path})
            if target_path and not target_path.endswith(".md"):
                gaps.append({"code": "target_not_markdown", "candidate_id": candidate_id, "target_path": target_path})
            if target_path and entity_type in ENTITY_TYPES and not any(target_path.startswith(prefix) for prefix in schema_prefixes[entity_type]):
                gaps.append({"code": "invalid_entity_target", "candidate_id": candidate_id, "target_path": target_path})
            target_before = candidate.get("target_sha256_before")
            if target_before is not None and (not isinstance(target_before, str) or not re.fullmatch(r"[0-9a-f]{64}", target_before)):
                gaps.append({"code": "invalid_target_sha256_before", "candidate_id": candidate_id})
            target_exists = False
            target_actual_hash: str | None = None
            if target_path:
                try:
                    target_candidate = safe_relative(root, target_path, must_exist=False)
                    target_exists = target_candidate.is_file() and not target_candidate.is_symlink()
                    if target_exists:
                        target_actual_hash = sha256(target_candidate)
                    if mode == "postwrite" and candidate_id in approved and not target_exists:
                        raise ValidationError(f"文件不存在：{target_path}")
                except ValidationError as exc:
                    gaps.append({"code": "target_unavailable", "candidate_id": candidate_id, "message": str(exc)})
            if action == "create" and target_before is not None:
                gaps.append({"code": "create_target_has_prior_hash", "candidate_id": candidate_id})
            if action == "update" and target_before is None:
                gaps.append({"code": "update_target_hash_missing", "candidate_id": candidate_id})
            if mode == "prewrite" and candidate_id in approved:
                if action == "update" and target_exists:
                    target_parts = target_candidate.read_text(encoding="utf-8").split("---", 2)
                    target_header = target_parts[1] if len(target_parts) == 3 else ""
                    if len(target_parts) != 3 or re.search(r"(?m)^protected:", target_header):
                        gaps.append({"code": "protected_target", "candidate_id": candidate_id, "target_path": target_path})
                if action == "create" and target_exists:
                    gaps.append({"code": "create_target_exists", "candidate_id": candidate_id})
                if action == "update" and (not target_exists or target_actual_hash != target_before):
                    gaps.append({"code": "update_target_changed", "candidate_id": candidate_id, "expected": target_before, "actual": target_actual_hash})
            if mode == "postwrite" and candidate_id not in approved:
                if target_before is None and target_exists:
                    gaps.append({"code": "unapproved_target_created", "candidate_id": candidate_id})
                if target_before is not None and target_actual_hash != target_before:
                    gaps.append({"code": "unapproved_target_changed", "candidate_id": candidate_id, "expected": target_before, "actual": target_actual_hash})

        if not isinstance(source, dict):
            gaps.append({"code": "invalid_candidate_source", "candidate_id": candidate_id})
        else:
            source_path_value = source.get("path")
            excerpt = require_string(source.get("excerpt"), "source.excerpt", gaps, candidate_id)
            require_string(source.get("locator"), "source.locator", gaps, candidate_id)
            indexed = source_index.get(source_path_value)
            if indexed is None:
                gaps.append({"code": "candidate_source_not_declared", "candidate_id": candidate_id})
            else:
                if source.get("sha256") != indexed["sha256"]:
                    gaps.append({"code": "candidate_source_hash_mismatch", "candidate_id": candidate_id})
                if excerpt and excerpt not in indexed["text"]:
                    gaps.append({"code": "excerpt_not_verbatim", "candidate_id": candidate_id})

        sensitive_text = "\n".join(value for value in (claim, source.get("excerpt") if isinstance(source, dict) else None) if value)
        if candidate.get("contains_sensitive") is not False or contains_sensitive(sensitive_text):
            gaps.append({"code": "sensitive_candidate", "candidate_id": candidate_id})
        if mode in {"prewrite", "postwrite"} and candidate_id in approved:
            if action == "skip" or temporal_scope == "unknown" or resolution.get("status") in {"ambiguous", "blocked"}:
                gaps.append({"code": "approved_candidate_not_writable", "candidate_id": candidate_id})
        if mode == "postwrite" and candidate_id in approved and target_path:
            try:
                target = safe_relative(root, target_path, must_exist=True)
                target_text = target.read_text(encoding="utf-8")
                target_type = frontmatter_type(target_text)
                evidence = candidate.get("written_evidence")
                evidence_ok = isinstance(evidence, str) and bool(evidence.strip()) and evidence in target_text
                source_relative = source.get("path", "") if isinstance(source, dict) else ""
                source_stem = Path(source_relative).stem
                source_without_suffix = source_relative[:-3] if source_relative.endswith(".md") else source_relative
                link_ok = bool(source_stem) and (
                    f"[[{source_stem}" in target_text
                    or f"[[{source_without_suffix}" in target_text
                    or re.search(rf"\]\([^)]*{re.escape(Path(source_relative).name)}(?:[#?][^)]*)?\)", target_text) is not None
                )
                checks.append({"candidate_id": candidate_id, "target": target_path, "target_type": target_type, "written_evidence": evidence_ok, "source_link": link_ok})
                expected_type = "个人资料" if entity_type in PERSONAL_TARGETS else entity_type
                if target_type != expected_type:
                    gaps.append({"code": "target_type_mismatch", "candidate_id": candidate_id, "expected": expected_type, "actual": target_type})
                if not evidence_ok:
                    gaps.append({"code": "written_evidence_missing", "candidate_id": candidate_id})
                if not link_ok:
                    gaps.append({"code": "source_link_missing", "candidate_id": candidate_id})
            except (ValidationError, UnicodeError) as exc:
                gaps.append({"code": "postwrite_target_unavailable", "candidate_id": candidate_id, "message": str(exc)})

    for candidate_id in approved:
        if candidate_id not in candidate_ids:
            gaps.append({"code": "approved_candidate_missing", "candidate_id": candidate_id})
    return checks, gaps


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate an entity-propagation candidate receipt.")
    parser.add_argument("--vault-root", required=True)
    parser.add_argument("--schema", required=True)
    parser.add_argument("--receipt", required=True, help="Vault-relative receipt path")
    parser.add_argument("--mode", choices=("candidate", "prewrite", "postwrite"), required=True)
    args = parser.parse_args()
    try:
        root = safe_root(args.vault_root)
        schema_path = Path(args.schema).resolve(strict=True)
        schema_prefixes = load_schema(schema_path)
        receipt_path = safe_relative(root, args.receipt, must_exist=True)
        if not Path(args.receipt).as_posix().startswith(".临时/entity-propagation/"):
            raise ValidationError("回执必须位于 .临时/entity-propagation/ 下")
        checks, gaps = validate(root, receipt_path, args.mode, schema_prefixes)
    except (ValidationError, OSError) as exc:
        emit("blocked", args.mode, [], [{"code": "invalid_input", "message": str(exc)}])
        return 2
    status = "completed" if not gaps else "partial"
    emit(status, args.mode, checks, gaps)
    return 0 if not gaps else 1


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    from kb_runtime import activate_timezone
    activate_timezone()
    sys.exit(main())
