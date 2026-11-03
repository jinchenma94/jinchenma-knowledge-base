"""Project-local configuration. No account or private-vault discovery."""
from __future__ import annotations
import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / 'config/locations.local.json'

def settings(*, required=False):
    if not CONFIG.exists():
        if required:
            raise ValueError('setup_required: 请先运行 scripts/setup.py 配置外部知识库目录')
        return {}
    value = json.loads(CONFIG.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('本机配置必须是 JSON 对象')
    return value

def external_vault(raw, *, must_exist=True):
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError('知识库目录必须为绝对路径')
    path = path.resolve(strict=must_exist)
    if path == ROOT or ROOT in path.parents or path in ROOT.parents:
        raise ValueError('知识库必须是底座项目之外的独立目录，不能包含底座项目')
    if must_exist and not path.is_dir():
        raise ValueError('知识库目录不存在或不是目录')
    return path

def resolve_vault(explicit=None):
    return external_vault(explicit or settings(required=True).get('brain_root', ''))

def timezone_name():
    name = settings().get('timezone', 'Asia/Shanghai')
    ZoneInfo(name)
    return name

def diary_date(created, explicit=None):
    if explicit:
        return datetime.strptime(explicit, '%Y-%m-%d')
    hour = settings().get('diary_day_start_hour', 6)
    if not isinstance(hour, int) or not 0 <= hour <= 23:
        raise ValueError('diary_day_start_hour 必须为 0–23')
    return created - timedelta(days=1) if created.hour < hour else created

def atomic_json(path, value, *, create_only=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush(); os.fsync(stream.fileno())
        if create_only:
            os.link(temp, path)
        else:
            os.replace(temp, path)
        os.chmod(path, 0o600)
    finally:
        Path(temp).unlink(missing_ok=True)

def feishu_url(value):
    p = urlparse(value)
    if p.scheme != 'https' or not p.hostname or not p.hostname.endswith(('.feishu.cn', '.larksuite.com')) or p.username or p.password:
        raise ValueError('需要 HTTPS 飞书或 Lark 链接')
    if p.query or p.fragment:
        raise ValueError('配置入口请去除查询参数和片段，不保存签名或授权地址')
    if p.path.startswith('/minutes/'):
        return 'minutes_list' if p.path.rstrip('/') == '/minutes/me' else 'minute'
    if p.path.startswith('/docx/'):
        return 'docx'
    if p.path.startswith(('/drive/', '/wiki/', '/ai/')):
        return 'navigation_only'
    raise ValueError('无法识别的飞书入口类型；可省略入口，由 CLI 搜索')


def activate_timezone():
    import time
    os.environ['TZ'] = timezone_name()
    if hasattr(time, 'tzset'):
        time.tzset()
