#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["requests==2.32.4"]
# ///
"""Transcribe local or HTTPS media into a provider-neutral, resumable bundle."""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import shutil
import stat
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, NoReturn
from urllib.parse import urlparse

import requests


AGENT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG = AGENT_ROOT / "config" / "credentials.local.json"
SILICONFLOW_URL = "https://api.siliconflow.cn/v1/audio/transcriptions"
SILICONFLOW_MODEL = "FunAudioLLM/SenseVoiceSmall"
ALIYUN_ROOT = "https://dashscope.aliyuncs.com/api/v1"
ALIYUN_MODEL = "paraformer-v2"
MAX_SILICONFLOW_BYTES = 50 * 1024 * 1024
MAX_MULTI_SEGMENT_SECONDS = 6600
POLL_LIMIT = 900
Runner = Callable[..., subprocess.CompletedProcess[str]]


class TranscriptionError(RuntimeError):
    def __init__(self, stage: str, message: str) -> None:
        super().__init__(message)
        self.stage = stage
        self.bundle: Path | None = None


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def fail(message: str) -> NoReturn:
    print(message, file=sys.stderr)
    raise SystemExit(1)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def atomic_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with temp.open("w", encoding="utf-8") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def load_credentials(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise TranscriptionError("credentials", f"未找到凭证文件：{path}")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise TranscriptionError("credentials", f"凭证文件权限必须为 600，当前为 {mode:o}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TranscriptionError("credentials", f"凭证文件无法解析：{exc}") from exc
    if not isinstance(raw, dict):
        raise TranscriptionError("credentials", "凭证文件必须是 JSON 对象")
    return {str(key): str(value).strip() for key, value in raw.items() if str(value).strip()}


def require_key(credentials: dict[str, str], provider: str) -> str:
    field = "siliconflow_api_key" if provider == "siliconflow" else "dashscope_api_key"
    value = credentials.get(field, "")
    if not value:
        raise TranscriptionError("credentials", f"凭证文件缺少非空字段 {field}")
    return value


def run_checked(args: list[str], stage: str, runner: Runner = subprocess.run) -> subprocess.CompletedProcess[str]:
    result = runner(args, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        lines = [line.strip() for line in (result.stderr or result.stdout).splitlines() if line.strip()]
        raise TranscriptionError(stage, lines[-1] if lines else f"命令退出码 {result.returncode}")
    return result


def require_media_tools() -> None:
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing:
        raise TranscriptionError("preflight", f"缺少媒体工具：{', '.join(missing)}")


def probe(path: Path, runner: Runner = subprocess.run) -> dict[str, Any]:
    result = run_checked([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=channels,codec_name:format=duration,format_name",
        "-of", "json", str(path),
    ], "ffprobe", runner)
    try:
        payload = json.loads(result.stdout)
        stream = payload["streams"][0]
        fmt = payload.get("format", {})
        return {
            "channels": int(stream.get("channels") or 0),
            "codec": str(stream.get("codec_name") or "unknown"),
            "format": str(fmt.get("format_name") or path.suffix.lstrip(".")),
            "duration_seconds": float(fmt.get("duration") or 0),
        }
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise TranscriptionError("ffprobe", "媒体中没有可解析的音轨") from exc


def safe_filename(value: str) -> str:
    name = Path(urlparse(value).path).name if value.startswith("https://") else Path(value).name
    suffix = Path(name).suffix.lower()
    return f"source{suffix}" if suffix else "source.bin"


def acquire_input(value: str, work: Path, session: requests.Session) -> tuple[Path, dict[str, Any]]:
    parsed = urlparse(value)
    target = work / safe_filename(value)
    if parsed.scheme:
        if parsed.scheme != "https":
            raise TranscriptionError("input", "远端输入只接受 HTTPS URL")
        try:
            with session.get(value, stream=True, timeout=600) as response:
                response.raise_for_status()
                with target.open("wb") as handle:
                    for chunk in response.iter_content(1024 * 1024):
                        if chunk:
                            handle.write(chunk)
        except requests.RequestException as exc:
            raise TranscriptionError("input-download", f"媒体下载失败：{exc}") from exc
        kind = "https"
        source_identifier = parsed._replace(query="", fragment="").geturl()
    else:
        source = Path(value).expanduser().resolve()
        if not source.is_file() or source.stat().st_size == 0:
            raise TranscriptionError("input", f"本地输入不存在或为空：{source}")
        shutil.copy2(source, target)
        kind = "local"
        source_identifier = str(source)
    if not target.is_file() or target.stat().st_size == 0:
        raise TranscriptionError("input", "取得的媒体文件为空")
    return target, {
        "kind": kind, "source": source_identifier, "local_path": target.name,
        "bytes": target.stat().st_size, "sha256": sha256_file(target),
        "cleanup_allowed": False,
    }


def normalize_audio(source: Path, work: Path, runner: Runner = subprocess.run) -> Path:
    target = work / "audio-mono-16k.mp3"
    run_checked([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source), "-vn", "-ac", "1", "-ar", "16000",
        "-codec:a", "libmp3lame", "-b:a", "64k", str(target),
    ], "ffmpeg-normalize", runner)
    if not target.is_file() or target.stat().st_size == 0:
        raise TranscriptionError("ffmpeg-normalize", "未生成非空标准化音频")
    return target


def split_audio(audio: Path, work: Path, provider: str, duration: float, runner: Runner = subprocess.run) -> list[Path]:
    if provider == "aliyun":
        seconds = MAX_MULTI_SEGMENT_SECONDS
        needs_split = duration > seconds
    else:
        if audio.stat().st_size <= MAX_SILICONFLOW_BYTES:
            return [audio]
        bytes_per_second = audio.stat().st_size / max(duration, 1)
        seconds = max(60, int((45 * 1024 * 1024) / bytes_per_second))
        needs_split = True
    if not needs_split:
        return [audio]
    pattern = work / "chunk-%02d.mp3"
    run_checked([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(audio), "-f", "segment", "-segment_time", str(seconds),
        "-reset_timestamps", "1", "-codec:a", "copy", str(pattern),
    ], "ffmpeg-segment", runner)
    chunks = sorted(work.glob("chunk-*.mp3"))
    if not chunks or any(path.stat().st_size == 0 for path in chunks):
        raise TranscriptionError("ffmpeg-segment", "没有生成完整非空分段")
    return chunks


def transcribe_siliconflow(chunks: list[Path], api_key: str, session: requests.Session) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    texts: list[str] = []
    responses: list[dict[str, Any]] = []
    for index, path in enumerate(chunks, start=1):
        try:
            with path.open("rb") as handle:
                response = session.post(
                    SILICONFLOW_URL,
                    files={"file": (path.name, handle, "audio/mpeg"), "model": (None, SILICONFLOW_MODEL)},
                    headers={"Authorization": f"Bearer {api_key}"}, timeout=600,
                )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, requests.JSONDecodeError) as exc:
            raise TranscriptionError("siliconflow-asr", f"第 {index} 段请求失败：{exc}") from exc
        text = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(text, str) or not text.strip():
            raise TranscriptionError("siliconflow-asr", f"第 {index} 段未返回非空 text")
        texts.append(text.strip())
        responses.append(payload)
    segments = [{
        "chunk_id": f"chunk-{index:02d}", "speaker_id": None,
        "begin_ms": None, "end_ms": None, "text": text,
    } for index, text in enumerate(texts, start=1)]
    return segments, {"provider": "siliconflow", "responses": responses}


def upload_aliyun(path: Path, api_key: str, session: requests.Session) -> str:
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        response = session.get(f"{ALIYUN_ROOT}/uploads", params={"action": "getPolicy", "model": ALIYUN_MODEL}, headers=headers, timeout=60)
        response.raise_for_status()
        data = response.json()["data"]
        key = f"{data['upload_dir']}/{uuid.uuid4().hex}{path.suffix.lower()}"
        fields = {
            "OSSAccessKeyId": data["oss_access_key_id"], "Signature": data["signature"],
            "policy": data["policy"], "x-oss-object-acl": data["x_oss_object_acl"],
            "x-oss-forbid-overwrite": data["x_oss_forbid_overwrite"], "key": key,
            "success_action_status": "200",
        }
        with path.open("rb") as handle:
            upload = session.post(data["upload_host"], data=fields, files={
                "file": (path.name, handle, mimetypes.guess_type(path.name)[0] or "audio/mpeg")
            }, timeout=600)
        upload.raise_for_status()
    except (requests.RequestException, requests.JSONDecodeError, KeyError, TypeError) as exc:
        raise TranscriptionError("aliyun-upload", f"临时文件上传失败：{exc}") from exc
    return f"oss://{key}"


def submit_aliyun(url: str, api_key: str, speaker_count: int | None, session: requests.Session) -> dict[str, Any]:
    parameters: dict[str, Any] = {
        "channel_id": [0], "language_hints": ["zh", "en"],
        "diarization_enabled": True,
        "special_word_filter": json.dumps({"system_reserved_filter": False}),
    }
    if speaker_count is not None:
        parameters["speaker_count"] = speaker_count
    headers = {
        "Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
        "X-DashScope-Async": "enable", "X-DashScope-OssResourceResolve": "enable",
    }
    try:
        response = session.post(f"{ALIYUN_ROOT}/services/audio/asr/transcription", headers=headers, json={
            "model": ALIYUN_MODEL, "input": {"file_urls": [url]}, "parameters": parameters,
        }, timeout=60)
        response.raise_for_status()
        payload = response.json()
        task_id = payload["output"]["task_id"]
    except (requests.RequestException, requests.JSONDecodeError, KeyError, TypeError) as exc:
        raise TranscriptionError("aliyun-submit", f"异步任务提交失败：{exc}") from exc
    return {"task_id": task_id, "submit_response": payload, "source_url": url, "status": "PENDING"}


def fetch_aliyun_task(task_id: str, api_key: str, session: requests.Session) -> dict[str, Any]:
    try:
        response = session.get(f"{ALIYUN_ROOT}/tasks/{task_id}", headers={"Authorization": f"Bearer {api_key}"}, timeout=60)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, requests.JSONDecodeError) as exc:
        raise TranscriptionError("aliyun-query", f"任务 {task_id} 查询失败：{exc}") from exc


def wait_aliyun_task(task: dict[str, Any], api_key: str, session: requests.Session, poll_interval: float, sleeper: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    for _ in range(POLL_LIMIT):
        payload = fetch_aliyun_task(str(task["task_id"]), api_key, session)
        output = payload.get("output", {}) if isinstance(payload, dict) else {}
        status = output.get("task_status")
        task["status_response"] = payload
        task["status"] = status
        if status == "SUCCEEDED":
            results = output.get("results") or []
            if len(results) != 1 or results[0].get("subtask_status") != "SUCCEEDED" or not results[0].get("transcription_url"):
                raise TranscriptionError("aliyun-result", f"任务 {task['task_id']} 子任务未成功")
            try:
                response = session.get(results[0]["transcription_url"], timeout=120)
                response.raise_for_status()
                task["transcription"] = response.json()
            except (requests.RequestException, requests.JSONDecodeError) as exc:
                raise TranscriptionError("aliyun-result", f"识别结果下载失败：{exc}") from exc
            return task
        if status in {"FAILED", "CANCELED", "UNKNOWN"}:
            raise TranscriptionError("aliyun-result", f"任务 {task['task_id']} 状态为 {status}")
        sleeper(poll_interval)
    raise TranscriptionError("aliyun-query", f"任务 {task['task_id']} 轮询超时，可使用 --resume 继续")


def milliseconds(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def aliyun_segments(tasks: list[dict[str, Any]], offsets: list[int]) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    for chunk_index, (task, offset) in enumerate(zip(tasks, offsets), start=1):
        for transcript in (task.get("transcription") or {}).get("transcripts") or []:
            for sentence in transcript.get("sentences") or []:
                text = str(sentence.get("text") or "").strip()
                begin, end = milliseconds(sentence.get("begin_time")), milliseconds(sentence.get("end_time"))
                speaker = sentence.get("speaker_id")
                if not text or begin is None or end is None or speaker is None:
                    raise TranscriptionError("aliyun-normalize", "识别结果缺少正文、时间或 speaker_id")
                segments.append({
                    "chunk_id": f"chunk-{chunk_index:02d}",
                    "speaker_id": f"chunk-{chunk_index:02d}/speaker-{speaker}",
                    "begin_ms": offset + begin, "end_ms": offset + end, "text": text,
                })
    if not segments:
        raise TranscriptionError("aliyun-normalize", "识别结果没有可用句子")
    return segments


def timestamp(ms: int | None) -> str:
    value = max(0, int(ms or 0))
    hours, remainder = divmod(value, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def render_transcript(mode: str, segments: list[dict[str, Any]]) -> str:
    if mode == "single":
        body = "".join(str(item.get("text") or "").strip() for item in segments if str(item.get("text") or "").strip())
    else:
        body = "\n\n".join(
            f"Speaker {item['speaker_id']} {timestamp(item['begin_ms'])}\n{str(item['text']).strip()}"
            for item in segments
        )
    return body.strip() + "\n"


def file_artifact(path: Path, root: Path) -> dict[str, Any]:
    return {"path": path.relative_to(root).as_posix(), "bytes": path.stat().st_size, "sha256": sha256_file(path)}


def detected_language(provider_response: dict[str, Any]) -> str | None:
    values: list[Any] = []
    if provider_response.get("provider") == "siliconflow":
        values.extend(
            item.get("language")
            for item in provider_response.get("responses", [])
            if isinstance(item, dict)
        )
    else:
        for task in provider_response.get("tasks", []):
            for transcript in (task.get("transcription") or {}).get("transcripts") or []:
                values.append(transcript.get("language") or transcript.get("language_code"))
    languages = sorted({str(value).strip() for value in values if value})
    return ",".join(languages) if languages else None


def complete_bundle(bundle: Path, manifest: dict[str, Any], segments: list[dict[str, Any]], provider_response: dict[str, Any]) -> dict[str, Any]:
    transcript_path, segments_path = bundle / "transcript.txt", bundle / "segments.json"
    response_path = bundle / "provider-response.json"
    transcript = render_transcript(str(manifest["mode"]), segments)
    if not transcript.strip():
        raise TranscriptionError("bundle", "规范化 Transcript 为空")
    atomic_text(transcript_path, transcript)
    atomic_json(segments_path, segments)
    atomic_json(response_path, provider_response)
    manifest.update({
        "status": "completed", "completed_at": now(), "segment_count": len(segments),
        "detected_language": detected_language(provider_response),
        "detected_speaker_count": len({item["speaker_id"] for item in segments if item.get("speaker_id") is not None}),
        "artifacts": {
            "transcript": file_artifact(transcript_path, bundle),
            "segments": file_artifact(segments_path, bundle),
            "provider_response": file_artifact(response_path, bundle),
        }, "failure": None,
    })
    if isinstance(manifest.get("source"), dict):
        manifest["source"]["cleanup_allowed"] = True
    atomic_json(bundle / "manifest.json", manifest)
    return manifest


def create_bundle(args: argparse.Namespace, session: requests.Session, runner: Runner = subprocess.run) -> tuple[Path, dict[str, Any], list[Path], list[int]]:
    require_media_tools()
    root = args.output_root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    bundle = root / f"transcription-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
    work = bundle / "work"
    work.mkdir(parents=True)
    source, source_meta = acquire_input(args.input, work, session)
    original_probe = probe(source, runner)
    normalized = normalize_audio(source, work, runner)
    normalized_probe = probe(normalized, runner)
    chunks = split_audio(normalized, work, args.provider, normalized_probe["duration_seconds"], runner)
    offsets: list[int] = []
    elapsed = 0
    chunk_meta: list[dict[str, Any]] = []
    for index, chunk in enumerate(chunks, start=1):
        info = probe(chunk, runner)
        offsets.append(elapsed)
        elapsed += round(info["duration_seconds"] * 1000)
        chunk_meta.append({
            "id": f"chunk-{index:02d}", "path": chunk.relative_to(bundle).as_posix(),
            "bytes": chunk.stat().st_size, "sha256": sha256_file(chunk), **info,
        })
    manifest = {
        "schema_version": 1, "status": "prepared", "provider": args.provider,
        "model": SILICONFLOW_MODEL if args.provider == "siliconflow" else ALIYUN_MODEL,
        "mode": args.mode, "speaker_count_requested": args.speaker_count,
        "task_id": None, "tasks": [], "created_at": now(), "started_at": now(), "completed_at": None,
        "source": {**source_meta, "probe": original_probe},
        "asr_input": {
            "path": normalized.relative_to(bundle).as_posix(), "bytes": normalized.stat().st_size,
            "sha256": sha256_file(normalized), **normalized_probe,
        }, "chunks": chunk_meta, "segment_count": 0, "detected_language": None,
        "detected_speaker_count": 0,
        "artifacts": {}, "failure": None,
        "resume": {"command": f"python3 {Path(__file__).resolve()} --resume {bundle}"},
    }
    atomic_json(bundle / "manifest.json", manifest)
    return bundle, manifest, chunks, offsets


def process_new(args: argparse.Namespace, session: requests.Session, runner: Runner = subprocess.run) -> tuple[Path, dict[str, Any]]:
    if (args.provider == "siliconflow") != (args.mode == "single"):
        raise TranscriptionError("selection", "当前契约只允许 siliconflow/single 或 aliyun/multi")
    if args.speaker_count is not None and not 2 <= args.speaker_count <= 100:
        raise TranscriptionError("selection", "speaker-count 必须在 2–100")
    bundle, manifest, chunks, offsets = create_bundle(args, session, runner)
    try:
        api_key = require_key(load_credentials(args.config.resolve()), args.provider)
        if args.provider == "siliconflow":
            segments, response = transcribe_siliconflow(chunks, api_key, session)
        else:
            tasks: list[dict[str, Any]] = []
            for chunk in chunks:
                tasks.append(submit_aliyun(upload_aliyun(chunk, api_key, session), api_key, args.speaker_count, session))
                manifest.update({"tasks": tasks, "task_id": tasks[0]["task_id"] if len(tasks) == 1 else None, "status": "submitted"})
                atomic_json(bundle / "manifest.json", manifest)
            for index, task in enumerate(tasks):
                tasks[index] = wait_aliyun_task(task, api_key, session, args.poll_interval)
                manifest["tasks"] = tasks
                atomic_json(bundle / "manifest.json", manifest)
            segments, response = aliyun_segments(tasks, offsets), {"provider": "aliyun", "tasks": tasks}
        return bundle, complete_bundle(bundle, manifest, segments, response)
    except TranscriptionError as exc:
        manifest.update({"status": "failed", "failure": {"stage": exc.stage, "message": str(exc), "at": now()}})
        atomic_json(bundle / "manifest.json", manifest)
        exc.bundle = bundle
        raise


def resume_bundle(path: Path, config: Path, poll_interval: float, session: requests.Session) -> tuple[Path, dict[str, Any]]:
    bundle = path.expanduser().resolve()
    try:
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TranscriptionError("resume", f"无法读取 Manifest：{exc}") from exc
    if manifest.get("status") == "completed":
        artifacts = manifest.get("artifacts") or {}
        for name in ("transcript", "segments", "provider_response"):
            artifact = artifacts.get(name) or {}
            relative = artifact.get("path")
            if not isinstance(relative, str) or not relative:
                raise TranscriptionError("resume", f"已完成 Bundle 缺少 {name} Artifact")
            target = (bundle / relative).resolve()
            try:
                target.relative_to(bundle)
            except ValueError as exc:
                raise TranscriptionError("resume", f"{name} Artifact 越过 Bundle") from exc
            if (
                not target.is_file()
                or target.stat().st_size != artifact.get("bytes")
                or sha256_file(target) != artifact.get("sha256")
            ):
                raise TranscriptionError("resume", f"已完成 Bundle 的 {name} Artifact 校验失败")
        return bundle, manifest
    if manifest.get("provider") != "aliyun" or not manifest.get("tasks"):
        raise TranscriptionError("resume", "只有已完成 Bundle 或已提交的阿里云 Bundle 可以恢复")
    try:
        api_key = require_key(load_credentials(config.resolve()), "aliyun")
        tasks = list(manifest["tasks"])
        for index, task in enumerate(tasks):
            tasks[index] = wait_aliyun_task(task, api_key, session, poll_interval)
            manifest["tasks"] = tasks
            atomic_json(bundle / "manifest.json", manifest)
        offsets, elapsed = [], 0
        for chunk in manifest.get("chunks") or []:
            offsets.append(elapsed)
            elapsed += round(float(chunk.get("duration_seconds") or 0) * 1000)
        return bundle, complete_bundle(bundle, manifest, aliyun_segments(tasks, offsets), {"provider": "aliyun", "tasks": tasks})
    except TranscriptionError as exc:
        manifest.update({"status": "failed", "failure": {"stage": exc.stage, "message": str(exc), "at": now()}})
        atomic_json(bundle / "manifest.json", manifest)
        exc.bundle = bundle
        raise


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="将音视频转写为统一可校验 Bundle")
    result.add_argument("--input", help="本地文件路径或 HTTPS URL")
    result.add_argument("--provider", choices=("siliconflow", "aliyun"))
    result.add_argument("--mode", choices=("single", "multi"))
    result.add_argument("--output-root", type=Path)
    result.add_argument("--speaker-count", type=int)
    result.add_argument("--resume", type=Path)
    result.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help=argparse.SUPPRESS)
    result.add_argument("--poll-interval", type=float, default=2.0, help=argparse.SUPPRESS)
    return result


def main() -> int:
    args = parser().parse_args()
    if args.resume:
        if args.input or args.provider or args.mode or args.output_root or args.speaker_count is not None:
            fail("--resume 不能与首次提交参数混用")
    elif not all((args.input, args.provider, args.mode, args.output_root)):
        fail("首次提交必须显式提供 --input、--provider、--mode 和 --output-root")
    session = requests.Session()
    try:
        bundle, manifest = resume_bundle(args.resume, args.config, args.poll_interval, session) if args.resume else process_new(args, session)
    except TranscriptionError as exc:
        print(json.dumps({
            "ok": False,
            "bundle": str(exc.bundle) if exc.bundle else None,
            "error": {"stage": exc.stage, "message": str(exc)},
        }, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "bundle": str(bundle), "manifest": manifest}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    from kb_runtime import activate_timezone
    activate_timezone()
    raise SystemExit(main())
