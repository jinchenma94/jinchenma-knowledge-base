#!/usr/bin/env python3
"""Fetch a Feishu Docx or Minutes entry and its raw transcript as one staging bundle."""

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
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


DEFAULT_OUTPUT_ROOT = Path(".临时/飞书下载/meetings")
DEFAULT_FETCH_MINUTES_SCRIPT = (
    Path(__file__).resolve().parents[2] / "feishu-fetch/scripts/fetch_minutes.py"
)
DEFAULT_TRANSCRIPTION_SCRIPT = (
    Path(__file__).resolve().parents[2] / "audio-transcription/scripts/transcribe_audio.py"
)
DEFAULT_CREDENTIALS = Path(__file__).resolve().parents[3] / "config/credentials.local.json"
SUPPORTED_HOST_SUFFIXES = (".feishu.cn", ".larksuite.com")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")
MINUTES_URL_RE = re.compile(
    r"https://[^\s\"'<>]+/(?:minutes)/[A-Za-z0-9_-]+(?:\?[^\s\"'<>]*)?",
    re.IGNORECASE,
)
NOTE_ID_RE = re.compile(
    r"<vc-transcribe-tab\b[^>]*\bvc-node-id=[\"']([A-Za-z0-9_-]+)[\"']",
    re.IGNORECASE,
)
DRIVE_FILE_RE = re.compile(
    r"https://[^\s\"'<>]+/drive/file/([A-Za-z0-9_-]+)", re.IGNORECASE
)
MEDIA_LABEL_RE = re.compile(
    r"(?:录音|录像|音频|视频|recording|audio|video|\.(?:mp3|m4a|wav|aac|flac|mp4|mov|webm))",
    re.IGNORECASE,
)
TRANSCRIPT_TIMESTAMP_RE = re.compile(r"\b(\d{2}):(\d{2}):(\d{2})\.(\d{3})\b")
TRANSCRIPT_DURATION_RE = re.compile(
    r"(?:(\d+)\s*(?:h|小时))?\s*(?:(\d+)\s*(?:min|分钟|分))?\s*(?:(\d+)\s*(?:s|秒))?",
    re.IGNORECASE,
)
TRANSCRIPT_FALLBACK_ERRORS = {
    "raw_transcript_unavailable", "incomplete_download",
    "integrity_mismatch", "fetch_failed", "incomplete_transcript",
}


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


def is_supported_host(host: str) -> bool:
    return host in {"feishu.cn", "larksuite.com"} or host.endswith(
        SUPPORTED_HOST_SUFFIXES
    )


def parse_docx_url(value: str) -> tuple[str, str]:
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    parts = [part for part in parsed.path.split("/") if part]
    if parsed.scheme != "https" or not is_supported_host(host):
        raise FetchError(
            "unsupported_resource",
            "Only HTTPS Feishu/Lark Docx URLs are supported by this entrypoint.",
            exit_code=2,
        )
    if len(parts) != 2 or parts[0] != "docx":
        raise FetchError(
            "unsupported_resource",
            "This entrypoint requires one /docx/<token> or /minutes/<token> record; /minutes/me is a list handled by sync-feishu-recordings.",
            details={"path": parsed.path},
            exit_code=2,
        )
    token = parts[1]
    if not TOKEN_RE.fullmatch(token):
        raise FetchError("invalid_token", "The Docx token contains unsupported characters.", exit_code=2)
    return value, token


def parse_minutes_url(value: str) -> tuple[str, str] | None:
    candidate = html.unescape(value).rstrip(".,;:!?，。；：！？)]}）】》")
    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    parts = [part for part in parsed.path.split("/") if part]
    if parsed.scheme != "https" or not is_supported_host(host):
        return None
    if (
        len(parts) != 2
        or parts[0] != "minutes"
        or parts[1] == "me"
        or not TOKEN_RE.fullmatch(parts[1])
    ):
        return None
    return f"https://{host}/minutes/{parts[1]}", parts[1]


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


def classify_cli_error(output: str, envelope: dict[str, Any] | None) -> FetchError:
    lowered = output.lower()
    error = envelope.get("error", {}) if envelope else {}
    subtype = str(error.get("subtype", ""))
    code = error.get("code")
    details: dict[str, Any] = {}
    for key in (
        "code",
        "subtype",
        "hint",
        "console_url",
        "missing_scopes",
        "permission_violations",
    ):
        if key in error:
            details[key] = error[key]

    if "need_user_authorization" in lowered or "token expired" in lowered:
        return FetchError(
            "needs_user_auth",
            "Feishu user authorization is missing or expired.",
            details=details,
            exit_code=3,
        )
    if (
        subtype == "app_scope_not_applied"
        or code == 99991672
        or "missing_scopes" in error
        or "permission_violations" in error
    ):
        return FetchError(
            "missing_scope",
            "The configured Feishu app or user authorization is missing a required read scope.",
            details=details,
            exit_code=3,
        )
    if code in {2091005, 99991663} or "permission deny" in lowered or "no_read_permission" in lowered:
        return FetchError(
            "permission_denied",
            "The current user cannot read this Feishu resource.",
            details=details,
            exit_code=3,
        )
    return FetchError(
        "fetch_failed",
        str(error.get("message") or "lark-cli failed to fetch the Feishu resource."),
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


def run_fetch_minutes(
    script: Path,
    minute_url: str,
    *,
    output_root: Path,
    lark_cli: str,
    cwd: Path,
) -> dict[str, Any]:
    process = subprocess.run(
        [
            sys.executable,
            str(script),
            minute_url,
            "--vault-root",
            str(cwd),
            "--output-root",
            output_root.as_posix(),
            "--lark-cli",
            lark_cli,
        ],
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    combined = "\n".join(part for part in (process.stdout, process.stderr) if part)
    envelope = extract_json(combined)
    if process.returncode != 0 or not envelope or envelope.get("ok") is not True:
        error = envelope.get("error", {}) if envelope else {}
        raise FetchError(
            str(error.get("type") or "fetch_failed"),
            str(error.get("message") or "feishu-fetch failed to download the Minutes transcript."),
            details=error.get("details") if isinstance(error.get("details"), dict) else {},
            exit_code=process.returncode or 4,
        )
    return envelope


def document_payload(envelope: dict[str, Any]) -> dict[str, Any]:
    document = envelope.get("data", {}).get("document", {})
    if not isinstance(document, dict) or not isinstance(document.get("content"), str):
        raise FetchError(
            "fetch_failed",
            "lark-cli returned an unexpected Docx payload.",
            exit_code=4,
        )
    return document


def recursive_value(value: Any, key: str) -> Any:
    if isinstance(value, dict):
        if key in value:
            return value[key]
        for child in value.values():
            result = recursive_value(child, key)
            if result is not None:
                return result
    elif isinstance(value, list):
        for child in value:
            result = recursive_value(child, key)
            if result is not None:
                return result
    return None


def extract_title(xml_content: str) -> str:
    try:
        root = ET.fromstring(f"<root>{xml_content}</root>")
        title = root.find(".//title")
        if title is not None:
            return "".join(title.itertext()).strip()
    except ET.ParseError:
        pass
    match = re.search(r"<title(?:\s[^>]*)?>(.*?)</title>", xml_content, re.I | re.S)
    return html.unescape(re.sub(r"<[^>]+>", "", match.group(1))).strip() if match else ""


def unique(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def extract_sources(xml_content: str) -> tuple[list[str], list[str]]:
    decoded = html.unescape(xml_content)
    minutes: list[str] = []
    minute_tokens: set[str] = set()
    for match in MINUTES_URL_RE.finditer(decoded):
        parsed = parse_minutes_url(match.group(0))
        if parsed and parsed[1] not in minute_tokens:
            minute_tokens.add(parsed[1])
            minutes.append(parsed[0])
    note_ids = [match.group(1) for match in NOTE_ID_RE.finditer(decoded)]
    return unique(minutes), unique(note_ids)


def extract_recording_attachments(xml_content: str) -> list[dict[str, str]]:
    """Return only explicit Drive-file candidates labelled as audio/video recordings."""
    decoded = html.unescape(xml_content)
    candidates: list[dict[str, str]] = []
    seen: set[str] = set()
    try:
        root = ET.fromstring(f"<root>{decoded}</root>")
        for element in root.iter():
            label = " ".join(
                part for part in (
                    "".join(element.itertext()).strip(),
                    str(element.attrib.get("name") or ""),
                    str(element.attrib.get("title") or ""),
                ) if part
            )
            href = str(element.attrib.get("href") or element.attrib.get("url") or "")
            match = DRIVE_FILE_RE.search(href)
            token = match.group(1) if match else str(
                element.attrib.get("file-token") or element.attrib.get("file_token") or ""
            )
            if token and TOKEN_RE.fullmatch(token) and MEDIA_LABEL_RE.search(label) and token not in seen:
                seen.add(token)
                candidates.append({"file_token": token, "label": label, "source": "docx_attachment"})
    except ET.ParseError:
        pass
    return candidates


def write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())


def write_json(path: Path, payload: dict[str, Any]) -> None:
    write_bytes(
        path,
        (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )


def file_fingerprint(path: Path) -> tuple[str, int]:
    content = path.read_bytes()
    return hashlib.sha256(content).hexdigest(), len(content)


def relative_inside(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError as exc:
        raise FetchError(
            "unsafe_artifact_path",
            "A fetched artifact resolves outside the meeting bundle.",
            details={"path": str(path)},
            exit_code=4,
        ) from exc


def artifact_inside(root: Path, relative_value: str) -> Path:
    relative = Path(relative_value)
    if relative.is_absolute() or ".." in relative.parts:
        raise FetchError(
            "unsafe_artifact_path",
            "Bundle artifact paths must be relative and remain inside the bundle.",
            details={"path": relative_value},
            exit_code=4,
        )
    path = (root / relative).resolve()
    relative_inside(root, path)
    return path


def validate_fingerprint(path: Path, sha256: Any, byte_count: Any) -> bool:
    if not path.is_file():
        return False
    actual_sha, actual_bytes = file_fingerprint(path)
    return actual_sha == sha256 and actual_bytes == byte_count


def reusable_bundle(target: Path, entry_token: str) -> dict[str, Any] | None:
    bundle_path = target / "meeting-bundle.json"
    if not bundle_path.is_file():
        return None
    try:
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        if (
            bundle.get("schema_version") != 1
            or bundle.get("resource_type") != "feishu_meeting_bundle"
            or bundle.get("status") != "downloaded"
            or bundle.get("entry_token", bundle.get("doc_token")) != entry_token
        ):
            return None
        for key in ("transcript",):
            artifact = bundle[key]
            path = artifact_inside(target, artifact["content_path"])
            if not validate_fingerprint(path, artifact.get("sha256"), artifact.get("bytes")):
                return None
            if key == "transcript" and path.stat().st_size == 0:
                return None
        smart_note = bundle.get("smart_note")
        if smart_note is not None:
            path = artifact_inside(target, smart_note["content_path"])
            if not validate_fingerprint(path, smart_note.get("sha256"), smart_note.get("bytes")):
                return None
    except (OSError, KeyError, TypeError, json.JSONDecodeError, FetchError):
        return None
    return bundle


def minutes_transcript(
    *,
    minute_url: str,
    temp_dir: Path,
    temp_relative: Path,
    fetch_minutes_script: Path,
    lark_cli: str,
    cwd: Path,
) -> dict[str, Any]:
    result = run_fetch_minutes(
        fetch_minutes_script,
        minute_url,
        output_root=temp_relative / "minutes",
        lark_cli=lark_cli,
        cwd=cwd,
    )
    manifest_value = result.get("manifest_path")
    if not isinstance(manifest_value, str):
        raise FetchError("fetch_failed", "feishu-fetch did not return a manifest path.", exit_code=4)
    manifest_path = (cwd / manifest_value).resolve()
    relative_inside(temp_dir, manifest_path)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_dir = manifest_path.parent
        transcript_path = artifact_inside(manifest_dir, manifest["files"]["transcript"])
        speakers_path = artifact_inside(manifest_dir, manifest["files"]["speakers"])
        detail_path = artifact_inside(manifest_dir, manifest["files"]["detail"])
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise FetchError("fetch_failed", "The Minutes handoff manifest is incomplete.", exit_code=4) from exc
    if not manifest.get("transcript_bytes") or not validate_fingerprint(
        transcript_path,
        manifest.get("transcript_sha256"),
        manifest.get("transcript_bytes"),
    ):
        raise FetchError(
            "integrity_mismatch",
            "The Minutes transcript does not match its handoff manifest.",
            exit_code=4,
        )
    coverage = transcript_coverage(transcript_path)
    return {
        "source_kind": "minutes",
        "source_url": manifest.get("source_url", minute_url),
        "source_title": manifest.get("source_title", ""),
        "minute_token": manifest.get("minute_token", ""),
        "note_id": manifest.get("note_id", ""),
        "content_path": relative_inside(temp_dir, transcript_path),
        "speakers_path": relative_inside(temp_dir, speakers_path),
        "detail_path": relative_inside(temp_dir, detail_path),
        "manifest_path": relative_inside(temp_dir, manifest_path),
        "sha256": manifest.get("transcript_sha256"),
        "bytes": manifest.get("transcript_bytes"),
        "coverage": coverage,
    }


def transcript_coverage(path: Path) -> dict[str, Any] | None:
    """Report timestamp coverage only; a silent recording tail is not truncation."""
    content = path.read_text(encoding="utf-8", errors="replace")
    first_line = content.splitlines()[0] if content else ""
    duration_text = first_line.partition("|")[2]
    duration_match = TRANSCRIPT_DURATION_RE.fullmatch(duration_text.strip())
    if not duration_match or not any(duration_match.groups()):
        return None
    hours, minutes, seconds = (int(value or 0) for value in duration_match.groups())
    duration_seconds = hours * 3600 + minutes * 60 + seconds
    timestamps = [
        int(hour) * 3600 + int(minute) * 60 + int(second) + int(millis) / 1000
        for hour, minute, second, millis in TRANSCRIPT_TIMESTAMP_RE.findall(content)
    ]
    if duration_seconds <= 0 or not timestamps:
        return None
    last_timestamp_seconds = max(timestamps)
    gap_seconds = max(0.0, duration_seconds - last_timestamp_seconds)
    tolerance_seconds = max(60.0, duration_seconds * 0.05)
    return {
        "duration_seconds": duration_seconds,
        "last_timestamp_seconds": round(last_timestamp_seconds, 3),
        "gap_seconds": round(gap_seconds, 3),
        "tolerance_seconds": round(tolerance_seconds, 3),
        "tail_gap_detected": gap_seconds > tolerance_seconds,
    }


def note_transcript(
    *,
    note_id: str,
    temp_dir: Path,
    temp_relative: Path,
    lark_cli: str,
    cwd: Path,
) -> dict[str, Any]:
    note_dir = temp_dir / "note" / note_id
    note_dir.mkdir(parents=True, exist_ok=True)
    detail = run_lark(
        lark_cli,
        ["note", "+detail", "--note-id", note_id, "--as", "user", "--format", "json"],
        cwd,
    )
    write_json(note_dir / "detail.json", detail)
    display_type = str(recursive_value(detail.get("data", {}), "note_display_type") or "unknown")
    verbatim_token = str(recursive_value(detail.get("data", {}), "verbatim_doc_token") or "")
    transcript_path = note_dir / "transcript.txt"

    if display_type == "unified":
        output_relative = temp_relative / "note" / note_id / "transcript.txt"
        run_lark(
            lark_cli,
            [
                "note",
                "+transcript",
                "--note-id",
                note_id,
                "--output",
                output_relative.as_posix(),
                "--transcript-format",
                "plain_text",
                "--as",
                "user",
                "--format",
                "json",
            ],
            cwd,
        )
        source_kind = "note_unified"
    elif verbatim_token and display_type in {"normal", "unknown"}:
        transcript_envelope = run_lark(
            lark_cli,
            [
                "docs",
                "+fetch",
                "--doc",
                verbatim_token,
                "--doc-format",
                "markdown",
                "--detail",
                "simple",
                "--as",
                "user",
                "--format",
                "json",
            ],
            cwd,
        )
        transcript_document = document_payload(transcript_envelope)
        write_bytes(transcript_path, transcript_document["content"].encode("utf-8"))
        source_kind = "note_normal" if display_type == "normal" else "note_unknown"
    else:
        raise FetchError(
            "raw_transcript_unavailable",
            "The smart note exposes a Note ID but no supported raw transcript.",
            details={"note_id": note_id, "note_display_type": display_type},
            exit_code=6,
        )

    if not transcript_path.is_file():
        raise FetchError(
            "fetch_failed",
            "lark-cli reported success but did not produce the Note transcript.",
            exit_code=4,
        )
    sha256, byte_count = file_fingerprint(transcript_path)
    if byte_count == 0:
        raise FetchError(
            "incomplete_download",
            "lark-cli produced an empty Note transcript.",
            exit_code=4,
        )
    speakers_path = note_dir / "speakers.json"
    write_json(
        speakers_path,
        {
            "schema_version": 1,
            "source_kind": source_kind,
            "note_id": note_id,
            "speakers": [],
            "note": "Parse speaker labels and time ranges from transcript.txt before the mandatory user confirmation gate.",
        },
    )
    manifest_path = note_dir / "manifest.json"
    manifest = {
        "schema_version": 1,
        "platform": "feishu",
        "resource_type": "note_transcript",
        "status": "downloaded",
        "source_kind": source_kind,
        "note_id": note_id,
        "note_display_type": display_type,
        "verbatim_doc_token": verbatim_token,
        "downloaded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "identity": "user",
        "files": {
            "transcript": "transcript.txt",
            "speakers": "speakers.json",
            "detail": "detail.json",
            "manifest": "manifest.json",
        },
        "transcript_sha256": sha256,
        "transcript_bytes": byte_count,
    }
    write_json(manifest_path, manifest)
    return {
        "source_kind": source_kind,
        "source_url": "",
        "source_title": "",
        "minute_token": "",
        "note_id": note_id,
        "content_path": relative_inside(temp_dir, transcript_path),
        "speakers_path": relative_inside(temp_dir, speakers_path),
        "detail_path": relative_inside(temp_dir, note_dir / "detail.json"),
        "manifest_path": relative_inside(temp_dir, manifest_path),
        "sha256": sha256,
        "bytes": byte_count,
    }


def download_recording(
    *, minute_url: str | None, attachment: dict[str, str] | None,
    temp_dir: Path, temp_relative: Path, lark_cli: str, cwd: Path,
) -> tuple[Path | str, dict[str, Any]]:
    if minute_url:
        parsed = parse_minutes_url(minute_url)
        if not parsed:
            raise FetchError("recording_unavailable", "The Minutes URL is invalid.", exit_code=6)
        envelope = run_lark(lark_cli, [
            "minutes", "+download", "--minute-tokens", parsed[1],
            "--url-only", "--as", "user", "--format", "json",
        ], cwd)
        data = envelope.get("data", {})
        downloads = data.get("downloads", []) if isinstance(data, dict) else []
        item = data if isinstance(data, dict) and data.get("minute_token") == parsed[1] else None
        if item is None and isinstance(downloads, list):
            item = next(
                (
                    value for value in downloads
                    if isinstance(value, dict) and value.get("minute_token") == parsed[1]
                ),
                None,
            )
        download_url = item.get("download_url") if isinstance(item, dict) else None
        parsed_download = urlparse(str(download_url or ""))
        if (
            parsed_download.scheme != "https"
            or not is_supported_host(parsed_download.hostname or "")
            or not parsed_download.path.startswith("/space/api/box/stream/download/authcode/")
        ):
            raise FetchError(
                "recording_unavailable",
                "Feishu did not return a valid official signed recording URL.",
                exit_code=6,
            )
        return str(download_url), {
            "kind": "minutes_media_signed_url",
            "minute_token": parsed[1],
            "source_url": minute_url,
            "download_host": parsed_download.hostname,
        }
    elif attachment:
        recording_dir = temp_dir / "recording"
        recording_dir.mkdir(parents=True, exist_ok=True)
        output_relative = temp_relative / "recording" / "source.media"
        envelope = run_lark(lark_cli, [
            "drive", "+download", "--file-token", attachment["file_token"],
            "--output", output_relative.as_posix(), "--as", "user", "--format", "json",
        ], cwd)
        source = {"kind": "docx_attachment", **attachment}
    else:
        raise FetchError(
            "recording_unavailable",
            "The transcript is unavailable and the smart note exposes no downloadable recording.",
            exit_code=6,
        )
    recording = cwd / output_relative
    if not recording.is_file():
        saved = recursive_value(envelope.get("data", {}), "saved_path")
        if isinstance(saved, str):
            recording = Path(saved).resolve()
    relative_inside(temp_dir, recording)
    if not recording.is_file() or recording.stat().st_size == 0:
        raise FetchError("recording_unavailable", "lark-cli did not produce a non-empty recording.", exit_code=6)
    source.update({"path": relative_inside(temp_dir, recording), "bytes": recording.stat().st_size, "sha256": file_fingerprint(recording)[0]})
    return recording, source


def run_external_transcription(
    *, recording: Path | str | None, provider: str, mode: str, speaker_count: int | None,
    script: Path, config: Path, cwd: Path, temp_dir: Path,
    resume_bundle: Path | None = None,
) -> dict[str, Any]:
    output_root = cwd / ".临时/音频转录"
    if resume_bundle is not None:
        resolved_resume = resume_bundle.expanduser()
        if not resolved_resume.is_absolute():
            resolved_resume = cwd / resolved_resume
        resolved_resume = resolved_resume.resolve()
        try:
            resolved_resume.relative_to(output_root.resolve())
        except ValueError as exc:
            raise FetchError("external_asr_invalid", "The resume Bundle is outside the transcription root.", exit_code=7) from exc
        command = [sys.executable, str(script), "--resume", str(resolved_resume), "--config", str(config)]
    else:
        if recording is None:
            raise FetchError("external_asr_invalid", "A new transcription requires a recording.", exit_code=7)
        command = [
            sys.executable, str(script), "--input", str(recording),
            "--provider", provider, "--mode", mode,
            "--output-root", str(output_root), "--config", str(config),
        ]
        if speaker_count is not None:
            command.extend(["--speaker-count", str(speaker_count)])
    process = subprocess.run(command, cwd=cwd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    combined = "\n".join(part for part in (process.stdout, process.stderr) if part)
    envelope = extract_json(combined)
    if process.returncode != 0 or not envelope or envelope.get("ok") is not True:
        error = envelope.get("error", {}) if envelope else {}
        raise FetchError(
            "external_asr_failed",
            str(error.get("message") or "The external transcription task failed."),
            details={"stage": error.get("stage"), "bundle": envelope.get("bundle") if envelope else None},
            exit_code=7,
        )
    bundle_path = Path(str(envelope.get("bundle") or "")).resolve()
    try:
        bundle_path.relative_to(output_root.resolve())
        manifest = json.loads((bundle_path / "manifest.json").read_text(encoding="utf-8"))
        artifact = manifest["artifacts"]["transcript"]
        transcript_path = artifact_inside(bundle_path, artifact["path"])
    except (ValueError, OSError, KeyError, TypeError, json.JSONDecodeError, FetchError) as exc:
        raise FetchError("external_asr_invalid", "The external transcription Bundle is invalid.", exit_code=7) from exc
    if manifest.get("status") != "completed" or not validate_fingerprint(transcript_path, artifact.get("sha256"), artifact.get("bytes")):
        raise FetchError("external_asr_invalid", "The external Transcript failed integrity validation.", exit_code=7)
    audit_dir = temp_dir / "external-asr"
    audit_dir.mkdir(parents=True, exist_ok=True)
    for name in ("manifest.json", "transcript.txt", "segments.json", "provider-response.json"):
        shutil.copy2(bundle_path / name, audit_dir / name)
    try:
        segments = json.loads((audit_dir / "segments.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FetchError("external_asr_invalid", "The external Segments file is invalid.", exit_code=7) from exc
    speakers = sorted({str(item.get("speaker_id")) for item in segments if item.get("speaker_id") is not None})
    write_json(audit_dir / "speakers.json", {"schema_version": 1, "speakers": [{"id": value, "name": value} for value in speakers]})
    digest, size = file_fingerprint(audit_dir / "transcript.txt")
    actual_provider = manifest.get("provider")
    actual_mode = manifest.get("mode")
    if actual_provider != provider or actual_mode != mode:
        raise FetchError(
            "external_asr_invalid",
            "The external transcription Bundle provider or mode changed during handoff.",
            details={
                "expected_provider": provider,
                "actual_provider": actual_provider,
                "expected_mode": mode,
                "actual_mode": actual_mode,
            },
            exit_code=7,
        )
    return {
        "source_kind": "external_asr", "source_url": "", "source_title": "",
        "minute_token": "", "note_id": "",
        "content_path": relative_inside(temp_dir, audit_dir / "transcript.txt"),
        "speakers_path": relative_inside(temp_dir, audit_dir / "speakers.json"),
        "detail_path": relative_inside(temp_dir, audit_dir / "provider-response.json"),
        "manifest_path": relative_inside(temp_dir, audit_dir / "manifest.json"),
        "external_bundle_path": bundle_path.relative_to(cwd).as_posix(),
        "sha256": digest, "bytes": size, "provider": actual_provider,
        "mode": actual_mode, "model": manifest.get("model"),
        "recording_cleanup_pending": True,
    }


def transcription_bundle_selection(cwd: Path, raw: str) -> tuple[Path, str, str]:
    output_root = (cwd / ".临时/音频转录").resolve()
    bundle = Path(raw).expanduser()
    if not bundle.is_absolute():
        bundle = cwd / bundle
    bundle = bundle.resolve()
    try:
        bundle.relative_to(output_root)
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        raise FetchError(
            "external_asr_invalid",
            "The transcription Bundle is unavailable or outside the transcription root.",
            exit_code=7,
        ) from exc
    provider = manifest.get("provider")
    mode = manifest.get("mode")
    if (provider, mode) not in {("siliconflow", "single"), ("aliyun", "multi")}:
        raise FetchError(
            "external_asr_invalid",
            "The transcription Bundle has an unsupported provider/mode pair.",
            details={"provider": provider, "mode": mode},
            exit_code=7,
        )
    return bundle, str(provider), str(mode)


def apply_explicit_source_metadata(
    transcript: dict[str, Any], args: argparse.Namespace, minute_url: str | None,
    note_ids: list[str],
) -> None:
    if minute_url:
        parsed_minute = parse_minutes_url(minute_url)
        if parsed_minute:
            transcript["source_url"] = minute_url
            transcript["minute_token"] = parsed_minute[1]
    if note_ids:
        transcript["note_id"] = note_ids[0]
    for target, argument in (
        ("source_title", "source_title"),
        ("recorded_start", "recorded_start"),
        ("recorded_end", "recorded_end"),
        ("duration", "duration"),
        ("duration_ms", "duration_ms"),
        ("queue_item_key", "queue_item_key"),
    ):
        value = getattr(args, argument, None)
        if value is not None and value != "":
            transcript[target] = value


def transcript_with_fallback(
    *, minutes_urls: list[str], note_ids: list[str], attachments: list[dict[str, str]],
    temp_dir: Path, temp_relative: Path, fetch_minutes_script: Path,
    lark_cli: str, cwd: Path, args: argparse.Namespace,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    resume_value = getattr(args, "transcription_bundle", None)
    if resume_value:
        resume_bundle, bundle_provider, bundle_mode = transcription_bundle_selection(cwd, resume_value)
        provider = getattr(args, "transcription_provider", None)
        mode = getattr(args, "transcription_mode", None)
        if (provider and provider != bundle_provider) or (mode and mode != bundle_mode):
            raise FetchError(
                "external_asr_invalid",
                "Explicit provider/mode does not match the transcription Bundle.",
                details={"bundle_provider": bundle_provider, "bundle_mode": bundle_mode},
                exit_code=7,
            )
        transcript = run_external_transcription(
            recording=None, provider=bundle_provider, mode=bundle_mode,
            speaker_count=getattr(args, "speaker_count", None),
            script=Path(getattr(args, "transcription_script", DEFAULT_TRANSCRIPTION_SCRIPT)).resolve(),
            config=Path(getattr(args, "credentials", DEFAULT_CREDENTIALS)).resolve(),
            cwd=cwd, temp_dir=temp_dir,
            resume_bundle=resume_bundle,
        )
        apply_explicit_source_metadata(
            transcript, args, minutes_urls[0] if minutes_urls else None, note_ids
        )
        return transcript, {
            "trigger": "explicit_external_asr_bundle",
            "recording": {"kind": "resumed_bundle", "bundle": str(resume_value)},
        }

    try:
        if getattr(args, "skip_native_transcript", False):
            raise FetchError(
                "incomplete_transcript",
                "The caller has already confirmed that the native transcript is incomplete.",
                details={"native_transcript_skipped": True},
                exit_code=6,
            )
        if minutes_urls:
            return minutes_transcript(
                minute_url=minutes_urls[0], temp_dir=temp_dir, temp_relative=temp_relative,
                fetch_minutes_script=fetch_minutes_script, lark_cli=lark_cli, cwd=cwd,
            ), None
        if note_ids:
            return note_transcript(
                note_id=note_ids[0], temp_dir=temp_dir, temp_relative=temp_relative,
                lark_cli=lark_cli, cwd=cwd,
            ), None
        raise FetchError(
            "raw_transcript_unavailable",
            "The smart note exposes a recording attachment but no Transcript entry.",
            exit_code=6,
        )
    except FetchError as original:
        if original.error_type not in TRANSCRIPT_FALLBACK_ERRORS:
            raise
        minute_url = minutes_urls[0] if minutes_urls else None
        attachment = attachments[0] if attachments else None
        if not minute_url and not attachment:
            raise FetchError(
                "recording_unavailable",
                "The transcript is unavailable and no explicit recording can be exported.",
                details={"transcript_error": original.error_type}, exit_code=6,
            ) from original
        if minute_url:
            shutil.rmtree(temp_dir / "minutes", ignore_errors=True)
        provider = getattr(args, "transcription_provider", None)
        mode = getattr(args, "transcription_mode", None)
        if not resume_value and (not provider or not mode):
            raise FetchError(
                "transcription_confirmation_required",
                "The Feishu transcript is unavailable; confirm single/SiliconFlow or multi/Aliyun for the recording fallback.",
                details={
                    "transcript_error": original.error_type,
                    "recording_source": "minutes_media" if minute_url else "docx_attachment",
                    "recommended": {"provider": "aliyun", "mode": "multi"},
                }, exit_code=8,
            ) from original
        if resume_value:
            recording = None
            recording_source = {"kind": "resumed_bundle", "bundle": str(resume_value)}
            resume_bundle, bundle_provider, bundle_mode = transcription_bundle_selection(cwd, resume_value)
            if (provider and provider != bundle_provider) or (mode and mode != bundle_mode):
                raise FetchError(
                    "external_asr_invalid",
                    "Explicit provider/mode does not match the transcription Bundle.",
                    details={"bundle_provider": bundle_provider, "bundle_mode": bundle_mode},
                    exit_code=7,
                )
            provider, mode = bundle_provider, bundle_mode
        else:
            recording, recording_source = download_recording(
                minute_url=minute_url, attachment=attachment, temp_dir=temp_dir,
                temp_relative=temp_relative, lark_cli=lark_cli, cwd=cwd,
            )
        transcript = run_external_transcription(
            recording=recording, provider=provider, mode=mode,
            speaker_count=getattr(args, "speaker_count", None),
            script=Path(getattr(args, "transcription_script", DEFAULT_TRANSCRIPTION_SCRIPT)).resolve(),
            config=Path(getattr(args, "credentials", DEFAULT_CREDENTIALS)).resolve(),
            cwd=cwd, temp_dir=temp_dir,
            resume_bundle=resume_bundle if resume_value else None,
        )
        apply_explicit_source_metadata(transcript, args, minute_url, note_ids)
        return transcript, {"trigger": original.error_type, "recording": recording_source}


def fsync_directory(path: Path) -> None:
    directory_fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def install_bundle(
    temp_dir: Path,
    target: Path,
    overwrite: bool,
    expected_bundle_sha256: str | None,
) -> Path | None:
    if not target.exists():
        os.replace(temp_dir, target)
        fsync_directory(target.parent)
        return None
    if not overwrite:
        raise FetchError(
            "output_conflict",
            "The target directory exists but is not a complete reusable bundle. Review it before using --overwrite.",
            details={"output_dir": str(target)},
            exit_code=5,
        )

    bundle_path = target / "meeting-bundle.json"
    if not bundle_path.is_file():
        raise FetchError(
            "expected_hash_unavailable",
            "An existing directory without meeting-bundle.json cannot be overwritten safely.",
            details={"output_dir": str(target)},
            exit_code=5,
        )
    actual_bundle_sha256 = hashlib.sha256(bundle_path.read_bytes()).hexdigest()
    if not expected_bundle_sha256:
        raise FetchError(
            "expected_hash_required",
            "--overwrite requires --expected-bundle-sha256 for the current meeting-bundle.json.",
            details={"actual_bundle_sha256": actual_bundle_sha256},
            exit_code=5,
        )
    if expected_bundle_sha256 != actual_bundle_sha256:
        raise FetchError(
            "hash_mismatch",
            "The existing meeting bundle changed; it was not overwritten.",
            details={
                "expected_bundle_sha256": expected_bundle_sha256,
                "actual_bundle_sha256": actual_bundle_sha256,
            },
            exit_code=5,
        )

    backup = target.parent / f"{target.name}.bak.{actual_bundle_sha256[:12]}"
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
        os.replace(temp_dir, target)
        fsync_directory(target.parent)
    except Exception:
        os.replace(backup, target)
        fsync_directory(target.parent)
        raise
    return backup


def fetch_direct_minutes(
    args: argparse.Namespace,
    source_url: str,
    minute_token: str,
) -> dict[str, Any]:
    configured_root = Path(args.vault_root).expanduser()
    if not configured_root.is_absolute():
        raise FetchError("vault_unavailable", "--vault-root must be an absolute path.", exit_code=2)
    try:
        cwd = configured_root.resolve(strict=True)
    except OSError as exc:
        raise FetchError("vault_unavailable", f"Knowledge vault root is unavailable: {exc}", exit_code=2) from exc
    if not cwd.is_dir():
        raise FetchError("vault_unavailable", f"Knowledge vault root is not a directory: {cwd}", exit_code=2)
    root_relative, root_absolute = resolve_output_root(cwd, args.output_root)
    target = root_absolute / minute_token
    existing = reusable_bundle(target, minute_token)
    if existing and not args.overwrite:
        return {
            "ok": True,
            "status": "reused",
            "owner": "meeting-ingestion",
            "inputs": {"source_url": source_url, "minute_token": minute_token},
            "outputs": {
                "output_dir": (root_relative / minute_token).as_posix(),
                "bundle_path": (root_relative / minute_token / "meeting-bundle.json").as_posix(),
            },
            "source_status": "complete",
            "validation": {"bundle_reused": True, "transcript_sha256": existing["transcript"]["sha256"]},
            "gaps": [],
            "next_confirmation": None,
            "minute_token": minute_token,
            "bundle": existing,
        }
    if target.exists() and not args.overwrite:
        raise FetchError(
            "output_conflict",
            "The target directory exists but is not a complete reusable bundle. Review it before using --overwrite.",
            details={"output_dir": (root_relative / minute_token).as_posix()},
            exit_code=5,
        )
    cli = shutil.which(args.lark_cli)
    if not cli and not getattr(args, "transcription_bundle", None):
        raise FetchError("cli_unavailable", f"lark-cli executable not found: {args.lark_cli}", exit_code=127)
    cli = cli or args.lark_cli
    fetch_minutes_script = Path(args.fetch_minutes_script).resolve()
    if not fetch_minutes_script.is_file() and not getattr(args, "transcription_bundle", None):
        raise FetchError("local_failure", f"feishu-fetch script not found: {fetch_minutes_script}", exit_code=127)

    root_absolute.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=f".{minute_token}-", dir=root_absolute))
    try:
        temp_relative = temp_dir.relative_to(cwd)
        transcript, fallback = transcript_with_fallback(
            minutes_urls=[source_url],
            note_ids=[],
            attachments=[],
            temp_dir=temp_dir,
            temp_relative=temp_relative,
            fetch_minutes_script=fetch_minutes_script,
            lark_cli=cli,
            cwd=cwd,
            args=args,
        )
        source_title = str(transcript.get("source_title") or "")
        bundle = {
            "schema_version": 1,
            "platform": "feishu",
            "resource_type": "feishu_meeting_bundle",
            "status": "downloaded",
            "entry_kind": "minutes",
            "entry_token": minute_token,
            "entry_url": source_url,
            "doc_token": None,
            "minute_token": minute_token,
            "source_title": source_title,
            "recorded_start": transcript.get("recorded_start"),
            "recorded_end": transcript.get("recorded_end"),
            "duration": transcript.get("duration"),
            "duration_ms": transcript.get("duration_ms"),
            "queue_item_key": transcript.get("queue_item_key"),
            "downloaded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "identity": "user",
            "smart_note": None,
            "transcript": transcript,
            "transcription_fallback": fallback,
            "files": {"bundle": "meeting-bundle.json"},
        }
        write_json(temp_dir / "meeting-bundle.json", bundle)
        backup = install_bundle(
            temp_dir,
            target,
            args.overwrite,
            getattr(args, "expected_bundle_sha256", None),
        )
    finally:
        if temp_dir.exists():
            shutil.rmtree(temp_dir)

    result = {
        "ok": True,
        "status": "completed",
        "owner": "meeting-ingestion",
        "inputs": {"source_url": source_url, "minute_token": minute_token},
        "outputs": {
            "output_dir": (root_relative / minute_token).as_posix(),
            "bundle_path": (root_relative / minute_token / "meeting-bundle.json").as_posix(),
        },
        "source_status": "complete",
        "validation": {"transcript_sha256": bundle["transcript"]["sha256"], "atomic_replace": True},
        "gaps": [],
        "next_confirmation": None,
        "minute_token": minute_token,
        "bundle": bundle,
    }
    if backup is not None:
        result["backup_dir"] = backup.relative_to(cwd).as_posix()
        result["outputs"]["backup_dir"] = result["backup_dir"]
    return result


def fetch(args: argparse.Namespace) -> dict[str, Any]:
    parsed_minute = parse_minutes_url(args.url)
    if parsed_minute:
        return fetch_direct_minutes(args, parsed_minute[0], parsed_minute[1])
    source_url, doc_token = parse_docx_url(args.url)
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
    target = root_absolute / doc_token

    existing = reusable_bundle(target, doc_token)
    if existing and not args.overwrite:
        return {
            "ok": True,
            "status": "reused",
            "owner": "meeting-ingestion",
            "inputs": {"source_url": source_url, "doc_token": doc_token},
            "outputs": {
                "output_dir": (root_relative / doc_token).as_posix(),
                "bundle_path": (root_relative / doc_token / "meeting-bundle.json").as_posix(),
            },
            "source_status": "complete",
            "validation": {
                "bundle_reused": True,
                "smart_note_sha256": existing.get("smart_note", {}).get("sha256"),
                "transcript_sha256": existing.get("transcript", {}).get("sha256"),
            },
            "gaps": [],
            "next_confirmation": None,
            "doc_token": doc_token,
            "output_dir": (root_relative / doc_token).as_posix(),
            "bundle_path": (root_relative / doc_token / "meeting-bundle.json").as_posix(),
            "bundle": existing,
        }
    if target.exists() and not args.overwrite:
        raise FetchError(
            "output_conflict",
            "The target directory exists but is not a complete reusable bundle. Review it before using --overwrite.",
            details={"output_dir": (root_relative / doc_token).as_posix()},
            exit_code=5,
        )

    cli = shutil.which(args.lark_cli)
    if not cli:
        raise FetchError(
            "cli_unavailable",
            f"lark-cli executable not found: {args.lark_cli}",
            exit_code=127,
        )
    fetch_minutes_script = Path(args.fetch_minutes_script).resolve()
    if not fetch_minutes_script.is_file():
        raise FetchError(
            "local_failure",
            f"feishu-fetch script not found: {fetch_minutes_script}",
            exit_code=127,
        )

    root_absolute.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=f".{doc_token}-", dir=root_absolute))
    try:
        temp_relative = temp_dir.relative_to(cwd)
        xml_envelope = run_lark(
            cli,
            [
                "docs",
                "+fetch",
                "--doc",
                source_url,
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
        xml_document = document_payload(xml_envelope)
        revision_id = xml_document.get("revision_id")
        if not isinstance(revision_id, int):
            raise FetchError(
                "fetch_failed",
                "The Docx response did not include an integer revision_id.",
                exit_code=4,
            )
        xml_content = xml_document["content"]
        minutes_urls, note_ids = extract_sources(xml_content)
        recording_attachments = extract_recording_attachments(xml_content)
        if len(minutes_urls) > 1:
            raise FetchError(
                "ambiguous_source",
                "The smart note contains multiple Minutes links.",
                details={"minutes_urls": minutes_urls},
                exit_code=6,
            )
        if not minutes_urls and len(note_ids) > 1:
            raise FetchError(
                "ambiguous_source",
                "The smart note contains multiple Note IDs.",
                details={"note_ids": note_ids},
                exit_code=6,
            )
        if not minutes_urls and not note_ids and len(recording_attachments) > 1:
            raise FetchError(
                "ambiguous_source",
                "The smart note contains multiple explicit recording attachments.",
                details={"recording_attachments": recording_attachments},
                exit_code=6,
            )
        if not minutes_urls and not note_ids and not recording_attachments:
            raise FetchError(
                "raw_transcript_unavailable",
                "The smart note contains neither a Transcript entry nor an explicit recording attachment.",
                exit_code=6,
            )

        markdown_envelope = run_lark(
            cli,
            [
                "docs",
                "+fetch",
                "--doc",
                source_url,
                "--doc-format",
                "markdown",
                "--detail",
                "simple",
                "--revision-id",
                str(revision_id),
                "--as",
                "user",
                "--format",
                "json",
            ],
            cwd,
        )
        markdown_document = document_payload(markdown_envelope)
        if markdown_document.get("revision_id") != revision_id:
            raise FetchError(
                "revision_mismatch",
                "The saved smart-note snapshot does not match the inspected Docx revision.",
                details={
                    "inspected_revision": revision_id,
                    "saved_revision": markdown_document.get("revision_id"),
                },
                exit_code=4,
            )
        smart_note_path = temp_dir / "smart-note.md"
        write_bytes(smart_note_path, markdown_document["content"].encode("utf-8"))
        smart_sha256, smart_bytes = file_fingerprint(smart_note_path)
        source_title = extract_title(xml_content)
        write_json(
            temp_dir / "smart-note-detail.json",
            {
                "schema_version": 1,
                "platform": "feishu",
                "resource_type": "smart_note",
                "source_url": source_url,
                "doc_token": doc_token,
                "document_id": xml_document.get("document_id", ""),
                "revision_id": revision_id,
                "source_title": source_title,
            },
        )

        transcript, transcription_fallback = transcript_with_fallback(
            minutes_urls=minutes_urls,
            note_ids=note_ids,
            attachments=recording_attachments,
            temp_dir=temp_dir,
            temp_relative=temp_relative,
            fetch_minutes_script=fetch_minutes_script,
            lark_cli=cli,
            cwd=cwd,
            args=args,
        )

        bundle = {
            "schema_version": 1,
            "platform": "feishu",
            "resource_type": "feishu_meeting_bundle",
            "status": "downloaded",
            "entry_kind": "docx",
            "entry_token": doc_token,
            "entry_url": source_url,
            "doc_token": doc_token,
            "source_title": source_title,
            "recorded_start": transcript.get("recorded_start"),
            "recorded_end": transcript.get("recorded_end"),
            "duration": transcript.get("duration"),
            "duration_ms": transcript.get("duration_ms"),
            "queue_item_key": transcript.get("queue_item_key"),
            "downloaded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "identity": "user",
            "smart_note": {
                "source_kind": "smart_note",
                "source_url": source_url,
                "doc_token": doc_token,
                "revision_id": revision_id,
                "source_title": source_title,
                "content_path": "smart-note.md",
                "detail_path": "smart-note-detail.json",
                "sha256": smart_sha256,
                "bytes": smart_bytes,
            },
            "transcript": transcript,
            "transcription_fallback": transcription_fallback,
            "files": {"bundle": "meeting-bundle.json"},
        }
        write_json(temp_dir / "meeting-bundle.json", bundle)
        backup = install_bundle(
            temp_dir,
            target,
            args.overwrite,
            getattr(args, "expected_bundle_sha256", None),
        )
    finally:
        if temp_dir.exists():
            shutil.rmtree(temp_dir)

    result = {
        "ok": True,
        "status": "completed",
        "owner": "meeting-ingestion",
        "inputs": {"source_url": source_url, "doc_token": doc_token},
        "outputs": {
            "output_dir": (root_relative / doc_token).as_posix(),
            "bundle_path": (root_relative / doc_token / "meeting-bundle.json").as_posix(),
        },
        "source_status": "complete",
        "validation": {
            "smart_note_sha256": bundle["smart_note"]["sha256"],
            "transcript_sha256": bundle["transcript"]["sha256"],
            "atomic_replace": True,
        },
        "gaps": [],
        "next_confirmation": None,
        "doc_token": doc_token,
        "output_dir": (root_relative / doc_token).as_posix(),
        "bundle_path": (root_relative / doc_token / "meeting-bundle.json").as_posix(),
        "bundle": bundle,
    }
    if backup is not None:
        result["backup_dir"] = backup.relative_to(cwd).as_posix()
        result["outputs"]["backup_dir"] = result["backup_dir"]
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch a Feishu Docx or Minutes entry and its raw transcript into vault staging."
    )
    parser.add_argument("url", help="HTTPS Feishu/Lark /docx/<token> or /minutes/<token> URL")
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
        help="replace an existing bundle after explicit authorization and hash verification",
    )
    parser.add_argument(
        "--expected-bundle-sha256",
        help="required with --overwrite; SHA-256 of the existing meeting-bundle.json",
    )
    parser.add_argument("--lark-cli", default="lark-cli", help=argparse.SUPPRESS)
    parser.add_argument(
        "--fetch-minutes-script",
        default=str(DEFAULT_FETCH_MINUTES_SCRIPT),
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--transcription-provider", choices=("siliconflow", "aliyun"))
    parser.add_argument("--transcription-mode", choices=("single", "multi"))
    parser.add_argument(
        "--skip-native-transcript",
        action="store_true",
        help="skip a native transcript already confirmed incomplete and use the recording fallback",
    )
    parser.add_argument("--speaker-count", type=int)
    parser.add_argument("--transcription-bundle", help="consume or resume an existing transcription Bundle")
    parser.add_argument("--source-title")
    parser.add_argument("--recorded-start")
    parser.add_argument("--recorded-end")
    parser.add_argument("--duration")
    parser.add_argument("--duration-ms", type=int)
    parser.add_argument("--queue-item-key")
    parser.add_argument(
        "--transcription-script",
        default=str(DEFAULT_TRANSCRIPTION_SCRIPT),
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--credentials",
        default=str(DEFAULT_CREDENTIALS),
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
                "owner": "meeting-ingestion",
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
                    else (
                        "Confirm transcription provider and mode for the recording fallback."
                        if exc.error_type == "transcription_confirmation_required"
                        else None
                    )
                ),
                "error": {
                    "type": exc.error_type,
                    "message": exc.message,
                    "details": exc.details,
                },
            }
        )
        return exc.exit_code
    except Exception as exc:
        emit(
            {
                "ok": False,
                "status": "failed",
                "owner": "meeting-ingestion",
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
