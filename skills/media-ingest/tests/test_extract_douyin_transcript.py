import importlib.util
import json
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "extract_douyin_transcript.py"
SPEC = importlib.util.spec_from_file_location("extract_douyin_transcript", SCRIPT_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


def completed(
    command: list[str],
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)


def test_split_post_metadata_separates_platform_topics() -> None:
    result = MODULE.split_post_metadata(
        "视频标题\n第一行发布文案\n第二行发布文案\n#Codex #AI #Codex",
        ["Codex", "AI", "Codex"],
    )

    assert result == {
        "video_title": "视频标题",
        "post_text": "第一行发布文案\n第二行发布文案",
        "platform_topics": ["Codex", "AI"],
    }


def test_normalize_metadata_maps_yt_dlp_fields() -> None:
    timestamp = int(
        datetime(2026, 7, 29, 12, 30, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    )
    result = MODULE.normalize_metadata(
        {
            "id": "123",
            "webpage_url": "https://www.douyin.com/video/123",
            "uploader": "account_id",
            "channel": "测试账号",
            "timestamp": timestamp,
            "description": "视频标题\n发布文案\n#Codex #AI",
            "tags": ["Codex", "AI"],
        },
        "https://v.douyin.com/example/",
    )

    assert result == {
        "video_id": "123",
        "canonical_url": "https://www.douyin.com/video/123",
        "publisher": "测试账号",
        "published_at": "2026-07-29T12:30:00",
        "video_title": "视频标题",
        "post_text": "发布文案",
        "platform_topics": ["Codex", "AI"],
    }


def test_fetch_metadata_uses_yt_dlp_only() -> None:
    calls: list[list[str]] = []

    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return completed(command, stdout=json.dumps({"id": "123", "title": "标题"}))

    result = MODULE.fetch_metadata("https://v.douyin.com/example/", "chrome", runner)

    assert result["id"] == "123"
    assert calls == [[
        "yt-dlp",
        "--cookies-from-browser",
        "chrome",
        "--dump-single-json",
        "--skip-download",
        "--no-warnings",
        "--no-playlist",
        "https://v.douyin.com/example/",
    ]]


def test_fetch_metadata_fails_closed_on_yt_dlp_error() -> None:
    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return completed(
            command,
            returncode=1,
            stderr="ERROR: Fresh cookies (not necessarily logged in) are needed",
        )

    with pytest.raises(MODULE.PipelineError) as exc_info:
        MODULE.fetch_metadata("https://v.douyin.com/example/", "chrome", runner)

    assert exc_info.value.stage == "yt-dlp-metadata"
    assert "Fresh cookies" in str(exc_info.value)


def test_download_video_rejects_path_outside_staging(tmp_path: Path) -> None:
    outside_path = tmp_path.parent / "outside.mp4"
    outside_path.write_bytes(b"video")

    def runner(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        assert command[1:3] == ["--cookies-from-browser", "chrome"]
        return completed(command, stdout=f"{outside_path}\n")

    with pytest.raises(MODULE.PipelineError) as exc_info:
        MODULE.download_video(
            "https://v.douyin.com/example/",
            "123",
            tmp_path,
            "chrome",
            runner,
        )

    assert exc_info.value.stage == "yt-dlp-download"
    assert "越过暂存目录" in str(exc_info.value)


def test_write_output_does_not_keep_video_by_default(tmp_path: Path) -> None:
    video_path = tmp_path / "input.mp4"
    video_path.write_bytes(b"video")
    output_path = MODULE.write_output(
        tmp_path / "output",
        {
            "video_id": "123",
            "video_title": "测试标题",
        },
        "这是逐字稿。",
        video_path,
        save_video=False,
    )

    transcript_path = output_path / "transcript.md"
    assert transcript_path.is_file()
    assert "## 文案内容\n\n这是逐字稿。" in transcript_path.read_text(encoding="utf-8")
    assert not (output_path / "123.mp4").exists()
