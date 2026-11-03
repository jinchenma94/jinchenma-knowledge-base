#!/usr/bin/env python3
"""Download a Feishu/Lark Minutes transcript and deterministic metadata bundle."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


DEFAULT_OUTPUT_ROOT = Path(".临时/飞书下载/minutes")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")
SUPPORTED_HOST_SUFFIXES = (".feishu.cn", ".larksuite.com")
REQUIRED_FILES = ("transcript.txt", "speakers.json", "detail.json", "manifest.json")


class FetchError(Exception):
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


def parse_minutes_url(value: str) -> tuple[str, str]:
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    host_ok = host in {"feishu.cn", "larksuite.com"} or host.endswith(
        SUPPORTED_HOST_SUFFIXES
    )
    if parsed.scheme != "https" or not host_ok:
        raise FetchError(
            "unsupported_resource",
            "Only HTTPS Feishu/Lark Minutes URLs are supported.",
            exit_code=2,
        )

    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) != 2 or parts[0] != "minutes":
        raise FetchError(
            "unsupported_resource",
            "feishu-fetch v1 only supports /minutes/<minute_token> URLs.",
            details={"path": parsed.path},
            exit_code=2,
        )

    token = parts[1]
    if not TOKEN_RE.fullmatch(token):
        raise FetchError(
            "invalid_token",
            "The Minutes token contains unsupported characters.",
            exit_code=2,
        )
    return value, token


def resolve_output_root(cwd: Path, value: str) -> tuple[Path, Path]:
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise FetchError(
            "unsafe_output_root",
            "--output-root must be a relative path inside the current vault.",
            exit_code=2,
        )
    absolute = (cwd / relative).resolve()
    try:
        absolute.relative_to(cwd)
    except ValueError as exc:
        raise FetchError(
            "unsafe_output_root",
            "--output-root resolves outside the current vault.",
            exit_code=2,
        ) from exc
    return relative, absolute


def extract_json(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    for index, char in enumerate(text):
        if char != "{":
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


def classify_cli_error(output: str, envelope: dict[str, Any] | None) -> FetchError:
    lowered = output.lower()
    error = envelope.get("error", {}) if envelope else {}
    subtype = str(error.get("subtype", ""))
    code = error.get("code")
    details: dict[str, Any] = {}
    for key in ("code", "subtype", "hint", "console_url", "missing_scopes"):
        if key in error:
            details[key] = error[key]

    if "need_user_authorization" in lowered or "token expired" in lowered:
        return FetchError(
            "needs_user_auth",
            "Feishu user authorization is missing or expired.",
            details=details,
            exit_code=3,
        )
    if subtype == "app_scope_not_applied" or code == 99991672 or "missing_scopes" in error:
        return FetchError(
            "missing_scope",
            "The configured Feishu app is missing a required Minutes scope.",
            details=details,
            exit_code=3,
        )
    if code == 2091005 or "permission deny" in lowered or "no_read_permission" in lowered:
        return FetchError(
            "permission_denied",
            "The current user cannot read this Minutes resource.",
            details=details,
            exit_code=3,
        )
    return FetchError(
        "fetch_failed",
        str(error.get("message") or "lark-cli failed to fetch the Minutes resource."),
        details=details,
        exit_code=4,
    )


def run_lark(cli: str, args: list[str], cwd: Path) -> dict[str, Any]:
    env = os.environ.copy()
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    process = subprocess.run(
        [cli, *args],
        cwd=cwd,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    combined = "\n".join(part for part in (process.stdout, process.stderr) if part)
    envelope = extract_json(combined)
    if process.returncode != 0 or not envelope or envelope.get("ok") is not True:
        raise classify_cli_error(combined, envelope)
    return envelope


def atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    content = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    atomic_write_bytes(path, content)


def fsync_directory(path: Path) -> None:
    directory_fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def install_bundle(
    staged: Path,
    target: Path,
    *,
    overwrite: bool,
    expected_manifest_sha256: str | None,
) -> Path | None:
    if not target.exists():
        os.replace(staged, target)
        fsync_directory(target.parent)
        return None
    if not overwrite:
        raise FetchError(
            "output_conflict",
            "The target directory exists. Review it before using --overwrite.",
            details={"output_dir": str(target)},
            exit_code=5,
        )

    manifest_path = target / "manifest.json"
    if not manifest_path.is_file():
        raise FetchError(
            "expected_hash_unavailable",
            "An existing bundle without manifest.json cannot be overwritten safely.",
            details={"output_dir": str(target)},
            exit_code=5,
        )
    actual_manifest_sha256 = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    if not expected_manifest_sha256:
        raise FetchError(
            "expected_hash_required",
            "--overwrite requires --expected-manifest-sha256 for the current manifest.json.",
            details={"actual_manifest_sha256": actual_manifest_sha256},
            exit_code=5,
        )
    if expected_manifest_sha256 != actual_manifest_sha256:
        raise FetchError(
            "hash_mismatch",
            "The existing manifest changed; the bundle was not overwritten.",
            details={
                "expected_manifest_sha256": expected_manifest_sha256,
                "actual_manifest_sha256": actual_manifest_sha256,
            },
            exit_code=5,
        )

    backup = target.parent / f"{target.name}.bak.{actual_manifest_sha256[:12]}"
    if backup.exists():
        raise FetchError(
            "backup_conflict",
            "The recoverable backup path already exists; review it before retrying.",
            details={"backup_dir": str(backup)},
            exit_code=5,
        )
    os.replace(target, backup)
    fsync_directory(target.parent)
    try:
        os.replace(staged, target)
        fsync_directory(target.parent)
    except Exception:
        os.replace(backup, target)
        fsync_directory(target.parent)
        raise
    return backup


def reusable_manifest(target: Path) -> dict[str, Any] | None:
    manifest_path = target / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if manifest.get("status") != "downloaded":
        return None
    if not all((target / name).is_file() for name in REQUIRED_FILES):
        return None
    if manifest.get("schema_version") != 1 or manifest.get("resource_type") != "minutes":
        return None
    try:
        json.loads((target / "detail.json").read_text(encoding="utf-8"))
        speaker_payload = json.loads((target / "speakers.json").read_text(encoding="utf-8"))
        transcript = (target / "transcript.txt").read_bytes()
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(speaker_payload, dict):
        return None
    speaker_items = speaker_payload.get("speakers")
    if not isinstance(speaker_items, list) or not speaker_items:
        return None
    if len(transcript) != manifest.get("transcript_bytes"):
        return None
    if hashlib.sha256(transcript).hexdigest() != manifest.get("transcript_sha256"):
        return None
    return manifest


def required_speakers(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    data = envelope.get("data")
    if not isinstance(data, dict):
        raise FetchError(
            "speaker_missing",
            "The Minutes response did not include a speaker payload.",
            exit_code=4,
        )
    value = data.get("speakers", data.get("speaker_list"))
    if not isinstance(value, list) or not value or not all(isinstance(item, dict) for item in value):
        raise FetchError(
            "speaker_missing",
            "The Minutes transcript has no usable speaker list.",
            exit_code=4,
        )
    return value


def fetch(args: argparse.Namespace) -> dict[str, Any]:
    source_url, token = parse_minutes_url(args.url)
    configured_root = Path(args.vault_root).expanduser()
    if not configured_root.is_absolute():
        raise FetchError(
            "vault_unavailable",
            "--vault-root must be an absolute path.",
            exit_code=2,
        )
    try:
        cwd = configured_root.resolve(strict=True)
    except OSError as exc:
        raise FetchError(
            "vault_unavailable",
            f"Knowledge vault root is unavailable: {exc}",
            exit_code=2,
        ) from exc
    if not cwd.is_dir():
        raise FetchError(
            "vault_unavailable",
            f"Knowledge vault root is not a directory: {cwd}",
            exit_code=2,
        )
    root_relative, root_absolute = resolve_output_root(cwd, args.output_root)
    target = root_absolute / token

    existing = reusable_manifest(target)
    if existing and not args.overwrite:
        return {
            "ok": True,
            "status": "reused",
            "owner": "feishu-fetch",
            "inputs": {"source_url": source_url, "minute_token": token},
            "outputs": {
                "output_dir": str((root_relative / token).as_posix()),
                "manifest_path": str((root_relative / token / "manifest.json").as_posix()),
            },
            "source_status": "complete",
            "validation": {
                "bundle_reused": True,
                "transcript_sha256": existing.get("transcript_sha256"),
                "transcript_bytes": existing.get("transcript_bytes"),
            },
            "gaps": [],
            "next_confirmation": None,
            "minute_token": token,
            "output_dir": str((root_relative / token).as_posix()),
            "manifest_path": str((root_relative / token / "manifest.json").as_posix()),
            "manifest": existing,
        }
    if target.exists() and not args.overwrite:
        raise FetchError(
            "incomplete_download",
            "The target directory exists but is not a complete reusable download. Review it before any authorized replacement.",
            details={"output_dir": str((root_relative / token).as_posix())},
            exit_code=5,
        )

    cli = shutil.which(args.lark_cli)
    if not cli:
        raise FetchError(
            "cli_unavailable",
            f"lark-cli executable not found: {args.lark_cli}",
            exit_code=127,
        )

    root_absolute.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{token}-", dir=root_absolute) as temp_name:
        temp_dir = Path(temp_name)
        temp_relative = temp_dir.relative_to(cwd)

        base = run_lark(
            cli,
            [
                "minutes",
                "minutes",
                "get",
                "--minute-token",
                token,
                "--as",
                "user",
                "--format",
                "json",
            ],
            cwd,
        )
        detail = run_lark(
            cli,
            [
                "minutes",
                "+detail",
                "--minute-tokens",
                token,
                "--transcript",
                "--overwrite",
                "--output-dir",
                str(temp_relative.as_posix()),
                "--as",
                "user",
                "--format",
                "json",
            ],
            cwd,
        )
        speakers = run_lark(
            cli,
            [
                "api",
                "GET",
                f"/open-apis/minutes/v1/minutes/{token}/transcript/speakerlist",
                "--as",
                "user",
                "--format",
                "json",
            ],
            cwd,
        )

        minutes = detail.get("data", {}).get("minutes", [])
        if len(minutes) != 1:
            raise FetchError(
                "fetch_failed",
                "lark-cli returned an unexpected Minutes detail payload.",
                exit_code=4,
            )
        minute_detail = minutes[0]
        artifact_path = minute_detail.get("artifacts", {}).get("transcript_file")
        transcript_candidates: list[Path] = []
        if artifact_path:
            candidate = Path(artifact_path)
            transcript_candidates.append(candidate if candidate.is_absolute() else cwd / candidate)
        transcript_candidates.extend(temp_dir.rglob("transcript.txt"))
        transcript_source = next((path for path in transcript_candidates if path.is_file()), None)
        if transcript_source is None:
            raise FetchError(
                "fetch_failed",
                "lark-cli reported success but no transcript.txt was produced.",
                exit_code=4,
            )

        transcript = transcript_source.read_bytes()
        transcript_sha256 = hashlib.sha256(transcript).hexdigest()
        minute_base = base.get("data", {}).get("minute", {})
        source_title = str(minute_detail.get("title") or minute_base.get("title") or "")
        note_id = str(minute_detail.get("note_id") or minute_base.get("note_id") or "")
        downloaded_at = datetime.now().astimezone().isoformat(timespec="seconds")

        speaker_items = required_speakers(speakers)
        staged = temp_dir / "bundle"
        staged.mkdir()
        atomic_write_bytes(staged / "transcript.txt", transcript)
        atomic_write_json(
            staged / "speakers.json",
            {
                "schema_version": 1,
                "minute_token": token,
                "speakers": speaker_items,
            },
        )
        atomic_write_json(
            staged / "detail.json",
            {
                "schema_version": 1,
                "minute_token": token,
                "minute": minute_base,
                "note_id": note_id,
                "source_title": source_title,
            },
        )
        manifest = {
            "schema_version": 1,
            "platform": "feishu",
            "resource_type": "minutes",
            "status": "downloaded",
            "source_url": source_url,
            "minute_token": token,
            "source_title": source_title,
            "note_id": note_id,
            "downloaded_at": downloaded_at,
            "identity": "user",
            "files": {
                "transcript": "transcript.txt",
                "speakers": "speakers.json",
                "detail": "detail.json",
                "manifest": "manifest.json",
            },
            "transcript_sha256": transcript_sha256,
            "transcript_bytes": len(transcript),
        }
        atomic_write_json(staged / "manifest.json", manifest)
        backup = install_bundle(
            staged,
            target,
            overwrite=args.overwrite,
            expected_manifest_sha256=getattr(args, "expected_manifest_sha256", None),
        )

    result = {
        "ok": True,
        "status": "completed",
        "owner": "feishu-fetch",
        "inputs": {"source_url": source_url, "minute_token": token},
        "outputs": {
            "output_dir": str((root_relative / token).as_posix()),
            "manifest_path": str((root_relative / token / "manifest.json").as_posix()),
            "files": list(REQUIRED_FILES),
        },
        "source_status": "complete",
        "validation": {
            "bundle_complete": True,
            "speaker_count": len(speaker_items),
            "transcript_sha256": transcript_sha256,
            "transcript_bytes": len(transcript),
            "atomic_replace": True,
        },
        "gaps": [],
        "next_confirmation": None,
        "minute_token": token,
        "output_dir": str((root_relative / token).as_posix()),
        "manifest_path": str((root_relative / token / "manifest.json").as_posix()),
        "manifest": manifest,
    }
    if backup is not None:
        result["backup_dir"] = backup.relative_to(cwd).as_posix()
        result["outputs"]["backup_dir"] = result["backup_dir"]
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download a Feishu/Lark Minutes transcript into the vault staging area."
    )
    parser.add_argument("url", help="HTTPS Feishu/Lark /minutes/<token> URL")
    parser.add_argument(
        "--vault-root",
        required=True,
        help="absolute path to the knowledge vault root",
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help=f"relative output root (default: {DEFAULT_OUTPUT_ROOT})",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace the bundle after explicit user authorization and hash verification",
    )
    parser.add_argument(
        "--expected-manifest-sha256",
        help="required with --overwrite; SHA-256 of the existing manifest.json",
    )
    parser.add_argument(
        "--lark-cli",
        default="lark-cli",
        help=argparse.SUPPRESS,
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        result = fetch(args)
    except FetchError as exc:
        emit(
            {
                "ok": False,
                "status": "failed",
                "owner": "feishu-fetch",
                "inputs": {"url": args.url},
                "outputs": {},
                "source_status": (
                    "permission_denied"
                    if exc.error_type in {"needs_user_auth", "missing_scope", "permission_denied"}
                    else "incomplete"
                ),
                "validation": {"error_type": exc.error_type, "details": exc.details},
                "gaps": [exc.message],
                "next_confirmation": (
                    "Complete the explicit Feishu authorization flow."
                    if exc.error_type == "needs_user_auth"
                    else None
                ),
                "error": {
                    "type": exc.error_type,
                    "message": exc.message,
                    "details": exc.details,
                },
            }
        )
        return exc.exit_code
    except Exception as exc:  # Defensive envelope for unexpected local failures.
        emit(
            {
                "ok": False,
                "status": "failed",
                "owner": "feishu-fetch",
                "inputs": {"url": args.url},
                "outputs": {},
                "source_status": "unknown",
                "validation": {"error_type": "local_failure"},
                "gaps": [str(exc)],
                "next_confirmation": None,
                "error": {
                    "type": "local_failure",
                    "message": str(exc),
                    "details": {},
                },
            }
        )
        return 70
    emit(result)
    return 0


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    from kb_runtime import activate_timezone
    activate_timezone()
    sys.exit(main())
