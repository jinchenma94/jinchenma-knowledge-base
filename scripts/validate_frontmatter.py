#!/usr/bin/env python3
"""Validate note metadata and check existing-note write permission without editing."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

AGENT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCHEMA = AGENT_ROOT / "config" / "knowledge-base" / "知识库Schema.json"
DEFAULT_WHITELIST = AGENT_ROOT / "config" / "knowledge-base" / "tag-whitelist.json"
KEY_RE = re.compile(r"^([A-Za-z_][\w-]*):(.*)$")
DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
# 来源时间按来源精度保留：可只到日或分钟，可带「约」和说明，但日期时间之间只能用 T
SOURCE_TIME_RE = re.compile(r"^约?\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2})?)?(?![ t]?\d)")


def frontmatter(text: str) -> dict[str, object] | None:
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end < 0:
        return None
    values: dict[str, object] = {}
    key = None
    for line in text[4:end].split("\n"):
        match = KEY_RE.match(line)
        if match:
            key = match.group(1)
            raw = match.group(2).strip()
            if key in values:
                raise ValueError(f"重复字段 {key}")
            if raw in ("true", "false"):
                values[key] = raw == "true"
            elif raw.startswith("[") and raw.endswith("]"):
                try:
                    values[key] = json.loads(raw)
                except ValueError:
                    values[key] = [item.strip().strip("\"'") for item in raw[1:-1].split(",") if item.strip()]
            else:
                values[key] = raw.strip("\"'") if raw else []
        elif key and line.strip().startswith("-") and isinstance(values[key], list):
            values[key].append(line.strip()[1:].strip().strip("\"'"))
    return values


def check_write(path: Path) -> dict:
    """Fail closed for malformed protection metadata; absence means editable."""
    try:
        values = frontmatter(path.read_text(encoding="utf-8"))
        if values is None:
            raise ValueError("缺少或无效的 Frontmatter")
        if "protected" in values and values["protected"] is not True:
            raise ValueError("protected 只允许布尔值 true；可编辑文件请省略该字段")
        if values.get("protected") is True:
            raise ValueError("原件受保护：不得修改正文、元数据、覆盖或删除；整理结果另存并回链")
    except (OSError, UnicodeError, ValueError) as exc:
        return {"path": str(path), "writable": False, "reason": str(exc)}
    return {"path": str(path), "writable": True}


def page_type_for(path: str, schema: dict) -> dict | None:
    matches = [(p, t) for t in schema["page_types"] for p in t["paths"] if path.startswith(p)]
    return max(matches, key=lambda item: len(item[0]))[1] if matches else None


def check(path: Path, relative: str, schema: dict, tags: set[str], new_page: bool) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    try:
        values = frontmatter(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return {"path": relative, "errors": [str(exc)], "warnings": []}
    if values is None:
        return {"path": relative, "errors": ["缺少 Frontmatter"], "warnings": []}
    fields = schema["fields"]
    page_type = values.get("type")
    spec = next((t for t in schema["page_types"] if t["name"] == page_type), None)
    if spec is None:
        errors.append(f"未登记的 type：{page_type}")
    for key in schema["frontmatter"]["required"]:
        if not values.get(key):
            errors.append(f"缺少必填字段 {key}")
    for key, value in values.items():
        if key not in fields:
            errors.append(f"未登记字段 {key}")
        elif value in ("", []):
            warnings.append(f"空值字段 {key}，没有值就不写")
        elif key == "protected" and value is not True:
            errors.append("protected 只允许布尔值 true；其他文件省略该字段")
        elif fields[key]["kind"] == "datetime" and key != "created" and str(value).startswith(("未确认", "未知", "待确认")):
            warnings.append(f"{key} 保留来源的不确定性说明，后续核实再补齐")
        elif fields[key]["kind"] == "datetime" and not SOURCE_TIME_RE.match(str(value)):
            errors.append(f"{key} 要用 YYYY-MM-DDTHH:mm:ss，只知道日期时写 YYYY-MM-DD")
        elif fields[key]["kind"] == "date" and not DATE_RE.match(str(value)):
            errors.append(f"{key} 要用 YYYY-MM-DD")
        kind = fields.get(key, {}).get("kind")
        if kind in {"list", "link_list"} and not isinstance(value, list):
            errors.append(f"{key} 必须是列表")
        if kind in {"datetime", "date"} and isinstance(value, str):
            prefix = re.match(r"^约?(\d{4}-\d{2}-\d{2})", value)
            if prefix:
                try:
                    date.fromisoformat(prefix.group(1))
                except ValueError:
                    errors.append(f"{key} 包含无效日期")
        enum = fields.get(key, {}).get("enum")
        if enum and isinstance(value, list):
            errors.extend(f"{key} 取值未登记：{item}" for item in value if item not in enum)
    if spec:
        allowed = set(schema["frontmatter"]["required"]) | set(schema["frontmatter"]["optional_everywhere"])
        allowed |= set(spec["required"]) | set(spec["optional"])
        extra = sorted(set(values) - allowed)
        if extra:
            warnings.append(f"{page_type} 一般不用这些字段：{', '.join(extra)}")
        in_draft = relative.startswith("50-内容创作/11-草稿/")
        for key in spec["required"]:
            if not values.get(key) and not in_draft:
                (errors if new_page else warnings).append(f"{page_type} 缺少 {key}")
        if new_page and not in_draft and not any(relative == prefix or relative.startswith(prefix) for prefix in spec["paths"]):
            errors.append(f"{page_type} 应放在 {spec['paths'][0]}")
        protection = schema.get("protection", {})
        original = page_type in protection.get("original_types", []) or any(relative.startswith(p) for p in protection.get("original_paths", []))
        if original and values.get("protected") is not True:
            errors.append("原件缺少 protected: true")
    for tag in values.get("tags") or []:
        if tags and tag not in tags:
            warnings.append(f"标签不在词表：{tag}")
    return {"path": relative, "errors": errors, "warnings": warnings}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", help="Markdown paths inside the vault")
    parser.add_argument("--vault-root", required=True)
    parser.add_argument("--schema", default=str(DEFAULT_SCHEMA))
    parser.add_argument("--new-page", action="store_true", help="also check the page sits in its type's directory")
    parser.add_argument("--check-write", action="store_true", help="check existing-note edit/overwrite/delete permission")
    args = parser.parse_args()
    vault = Path(args.vault_root).resolve(strict=True)
    schema = json.loads(Path(args.schema).read_text(encoding="utf-8"))
    try:
        whitelist = json.loads(DEFAULT_WHITELIST.read_text(encoding="utf-8"))
        tags = {item["tag"] for item in whitelist.get("active_tags", []) if item.get("status") == "active"}
    except (OSError, ValueError, KeyError):
        tags = set()
    results = []
    for raw in args.paths:
        path = (vault / raw).resolve()
        relative = path.relative_to(vault).as_posix()
        if args.check_write:
            result = check_write(path)
            if result["writable"]:
                metadata = check(path, relative, schema, tags, False)
                if metadata["errors"]:
                    result = {"path": relative, "writable": False, "reason": "; ".join(metadata["errors"])}
            results.append(result)
        else:
            results.append(check(path, relative, schema, tags, args.new_page))
    failed = any(not item["writable"] if args.check_write else item["errors"] for item in results)
    print(json.dumps({"ok": not failed, "results": results}, ensure_ascii=False, indent=2))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
