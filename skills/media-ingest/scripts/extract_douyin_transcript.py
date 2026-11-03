#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Extract a Douyin transcript and delegate ASR to audio-transcription."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from kb_runtime import settings
from typing import Callable, Sequence
from zoneinfo import ZoneInfo

AGENT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG_PATH = AGENT_ROOT / "config" / "credentials.local.json"
TRANSCRIPTION_SCRIPT = AGENT_ROOT / "skills" / "audio-transcription" / "scripts" / "transcribe_audio.py"
PUBLISH_TIMEZONE = ZoneInfo("Asia/Shanghai")
RunCommand = Callable[..., subprocess.CompletedProcess[str]]


class PipelineError(RuntimeError):
    """A fail-closed error tied to one deterministic pipeline stage."""

    def __init__(self, stage: str, message: str) -> None:
        super().__init__(message)
        self.stage = stage


def require_tools() -> None:
    missing = [name for name in ("uv", "yt-dlp", "ffmpeg", "ffprobe") if shutil.which(name) is None]
    if missing:
        raise PipelineError("preflight", f"缺少命令：{', '.join(missing)}")
    if not TRANSCRIPTION_SCRIPT.is_file():
        raise PipelineError("preflight", f"缺少统一转录入口：{TRANSCRIPTION_SCRIPT}")


def concise_error(stderr: str, stdout: str = "") -> str:
    lines = [line.strip() for line in (stderr or stdout).splitlines() if line.strip()]
    return lines[-1] if lines else "命令未返回错误详情"


def run_checked(
    command: Sequence[str],
    stage: str,
    runner: RunCommand = subprocess.run,
) -> subprocess.CompletedProcess[str]:
    result = runner(
        list(command),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise PipelineError(stage, concise_error(result.stderr, result.stdout))
    return result


def yt_dlp_version(runner: RunCommand = subprocess.run) -> str:
    result = run_checked(["yt-dlp", "--version"], "yt-dlp-preflight", runner)
    version = result.stdout.strip()
    if not version:
        raise PipelineError("yt-dlp-preflight", "yt-dlp 未返回版本号")
    return version


def cookie_args(cookie_source: str) -> list[str]:
    source = cookie_source.strip()
    if not source:
        raise PipelineError("yt-dlp-preflight", "Cookie 浏览器来源不能为空")
    return ["--cookies-from-browser", source]


def fetch_metadata(
    link: str,
    cookie_source: str,
    runner: RunCommand = subprocess.run,
) -> dict[str, object]:
    result = run_checked(
        [
            "yt-dlp",
            *cookie_args(cookie_source),
            "--dump-single-json",
            "--skip-download",
            "--no-warnings",
            "--no-playlist",
            link,
        ],
        "yt-dlp-metadata",
        runner,
    )
    try:
        metadata = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PipelineError("yt-dlp-metadata", f"yt-dlp JSON 无法解析：{exc}") from exc
    if not isinstance(metadata, dict) or not str(metadata.get("id", "")).strip():
        raise PipelineError("yt-dlp-metadata", "yt-dlp 未返回稳定视频 ID")
    return metadata


def download_video(
    link: str,
    video_id: str,
    work_dir: Path,
    cookie_source: str,
    runner: RunCommand = subprocess.run,
) -> Path:
    output_template = str(work_dir / "%(id)s.%(ext)s")
    result = run_checked(
        [
            "yt-dlp",
            *cookie_args(cookie_source),
            "--no-warnings",
            "--no-playlist",
            "--no-progress",
            "-t",
            "mp4",
            "--print",
            "after_move:filepath",
            "-o",
            output_template,
            link,
        ],
        "yt-dlp-download",
        runner,
    )
    printed_paths = [Path(line.strip()) for line in result.stdout.splitlines() if line.strip()]
    candidates = printed_paths or list(work_dir.glob(f"{video_id}.*"))
    if len(candidates) != 1:
        raise PipelineError(
            "yt-dlp-download",
            f"无法唯一确定下载文件；候选数量：{len(candidates)}",
        )

    video_path = candidates[0].resolve()
    try:
        video_path.relative_to(work_dir.resolve())
    except ValueError as exc:
        raise PipelineError("yt-dlp-download", "yt-dlp 输出路径越过暂存目录") from exc
    if not video_path.is_file() or video_path.stat().st_size == 0:
        raise PipelineError("yt-dlp-download", "yt-dlp 未生成非空视频文件")
    return video_path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_transcription_bundle(bundle: Path) -> tuple[str, dict[str, object]]:
    try:
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
        artifact = manifest["artifacts"]["transcript"]
        transcript_path = (bundle / artifact["path"]).resolve()
        transcript_path.relative_to(bundle.resolve())
        transcript = transcript_path.read_text(encoding="utf-8")
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise PipelineError("audio-transcription", f"统一转录 Bundle 无法解析：{exc}") from exc
    if manifest.get("status") != "completed" or not transcript.strip():
        raise PipelineError("audio-transcription", "统一转录 Bundle 未完成或正文为空")
    if transcript_path.stat().st_size != artifact.get("bytes") or sha256_file(transcript_path) != artifact.get("sha256"):
        raise PipelineError("audio-transcription", "统一转录 Transcript 完整性校验失败")
    return transcript.strip(), manifest


def run_audio_transcription(
    video_path: Path,
    output_root: Path,
    provider: str,
    mode: str,
    config_path: Path,
    runner: RunCommand = subprocess.run,
) -> tuple[str, Path, dict[str, object]]:
    result = run_checked([
        "uv", "run", str(TRANSCRIPTION_SCRIPT),
        "--input", str(video_path), "--provider", provider, "--mode", mode,
        "--output-root", str(output_root), "--config", str(config_path),
    ], "audio-transcription", runner)
    try:
        envelope = json.loads(result.stdout)
        bundle = Path(envelope["bundle"]).resolve()
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise PipelineError("audio-transcription", "统一转录入口未返回有效 JSON") from exc
    transcript, manifest = read_transcription_bundle(bundle)
    return transcript, bundle, manifest


def split_post_metadata(description: str, raw_tags: object) -> dict[str, object]:
    lines = [line.strip() for line in description.splitlines() if line.strip()]
    video_title = ""
    if lines:
        video_title = re.sub(r"(?<!\w)#[^#\s]+", "", lines[0]).strip() or lines[0]

    topics: list[str] = []
    if isinstance(raw_tags, list):
        for value in raw_tags:
            if isinstance(value, str):
                normalized = value.strip().lstrip("#")
                if normalized and normalized not in topics:
                    topics.append(normalized)
    if not topics:
        for topic in re.findall(r"(?<!\w)#([^#\s]+)", description):
            normalized = topic.strip().lstrip("#")
            if normalized and normalized not in topics:
                topics.append(normalized)

    post_lines: list[str] = []
    for line in lines[1:]:
        without_topics = re.sub(r"(?<!\w)#[^#\s]+", "", line).strip()
        if without_topics:
            post_lines.append(without_topics)
    return {
        "video_title": video_title,
        "post_text": "\n".join(post_lines),
        "platform_topics": topics,
    }


def normalize_metadata(metadata: dict[str, object], source_url: str) -> dict[str, object]:
    video_id = str(metadata.get("id", "")).strip()
    description = str(metadata.get("description") or metadata.get("title") or "").strip()
    post_metadata = split_post_metadata(description, metadata.get("tags"))
    if not post_metadata["video_title"]:
        post_metadata["video_title"] = str(metadata.get("title") or f"douyin_{video_id}").strip()

    publisher = str(
        metadata.get("channel")
        or metadata.get("uploader")
        or metadata.get("creator")
        or ""
    ).strip()
    published_at = ""
    timestamp = metadata.get("timestamp")
    if isinstance(timestamp, (int, float)) and timestamp > 0:
        published_at = datetime.fromtimestamp(timestamp, PUBLISH_TIMEZONE).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
    else:
        upload_date = str(metadata.get("upload_date") or "")
        if re.fullmatch(r"\d{8}", upload_date):
            published_at = datetime.strptime(upload_date, "%Y%m%d").strftime("%Y-%m-%d")

    return {
        "video_id": video_id,
        "canonical_url": str(metadata.get("webpage_url") or source_url),
        "publisher": publisher,
        "published_at": published_at,
        **post_metadata,
    }


def write_output(
    output_dir: Path,
    video_info: dict[str, object],
    transcript: str,
    video_path: Path,
    save_video: bool,
    transcription_bundle: Path | None = None,
) -> Path:
    video_folder = output_dir / str(video_info["video_id"])
    video_folder.mkdir(parents=True, exist_ok=True)
    transcript_path = video_folder / "transcript.md"
    transcript_path.write_text(
        "\n".join(
            [
                f"# {video_info['video_title']}",
                "",
                "| 属性 | 值 |",
                "|------|----|",
                f"| 视频ID | `{video_info['video_id']}` |",
                f"| 提取时间 | {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} |",
                "",
                "---",
                "",
                "## 文案内容",
                "",
                transcript,
            ]
        ),
        encoding="utf-8",
    )
    if save_video:
        shutil.copy2(video_path, video_folder / f"{video_info['video_id']}.mp4")
    if transcription_bundle is not None:
        audit = video_folder / "transcription-bundle"
        audit.mkdir(exist_ok=True)
        for name in ("manifest.json", "transcript.txt", "segments.json", "provider-response.json"):
            shutil.copy2(transcription_bundle / name, audit / name)
    return video_folder


def extract_transcript(
    link: str,
    output_dir: Path,
    config_path: Path,
    save_video: bool,
    cookie_source: str,
    provider: str,
    mode: str,
    runner: RunCommand = subprocess.run,
) -> dict[str, object]:
    require_tools()
    downloader_version = yt_dlp_version(runner)
    metadata = fetch_metadata(link, cookie_source, runner)
    video_info = normalize_metadata(metadata, link)

    with tempfile.TemporaryDirectory(prefix="media-ingest-douyin-") as temp_dir:
        work_dir = Path(temp_dir)
        video_path = download_video(
            link,
            str(video_info["video_id"]),
            work_dir,
            cookie_source,
            runner,
        )
        transcript, bundle, manifest = run_audio_transcription(
            video_path, work_dir / "asr", provider, mode, config_path, runner,
        )
        output_path = write_output(
            output_dir, video_info, transcript, video_path, save_video, bundle,
        )

    return {
        **video_info,
        "output_path": str(output_path),
        "downloader": "yt-dlp",
        "downloader_version": downloader_version,
        "asr_provider": manifest["provider"],
        "asr_model": manifest["model"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="使用 yt-dlp 和统一 ASR Skill 提取抖音文字稿")
    parser.add_argument("--link", "-l", required=True, help="抖音分享链接")
    parser.add_argument("--output", "-o", required=True, type=Path, help="文字稿输出目录")
    parser.add_argument("--save-video", action="store_true", help="同时保留 MP4 视频")
    parser.add_argument("--provider", choices=("siliconflow", "aliyun"), required=True)
    parser.add_argument("--mode", choices=("single", "multi"), required=True)
    parser.add_argument(
        "--cookies-from-browser",
        default=None,
        help="使用者明确选择的 Cookie 浏览器来源；不导出或保存 Cookie",
    )
    parser.add_argument("--quiet", action="store_true", help="只输出结果 JSON 或单行错误")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (args.provider, args.mode) not in {("siliconflow", "single"), ("aliyun", "multi")}:
        parser.error("只允许 siliconflow/single 或 aliyun/multi")

    args.cookies_from_browser = args.cookies_from_browser or settings().get("media", {}).get("cookies_from_browser")
    if not args.cookies_from_browser:
        parser.error("首次使用请指定 --cookies-from-browser，或用 setup.py --browser 配置；不猜测浏览器")
    try:
        result = extract_transcript(
            args.link,
            args.output.resolve(),
            args.config.resolve(),
            args.save_video,
            args.cookies_from_browser,
            args.provider,
            args.mode,
        )
    except PipelineError as exc:
        print(f"抖音转写失败 [{exc.stage}]：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    print(json.dumps(result, ensure_ascii=False) if args.quiet else f"文案已保存到：{result['output_path']}")


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    from kb_runtime import activate_timezone
    activate_timezone()
    main()
