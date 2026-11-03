#!/usr/bin/env python3
"""Configure a separate vault; inspect optional tools without accessing accounts."""
from __future__ import annotations
import argparse
import importlib.util
import json
import shutil
from pathlib import Path
from zoneinfo import ZoneInfo
from kb_runtime import ROOT, CONFIG, atomic_json, external_vault, settings, feishu_url

TOOLS = {'base': [], 'feishu': ['lark-cli'], 'asr': ['ffmpeg', 'ffprobe'],
         'weixin': ['opencli'], 'douyin': ['uv', 'yt-dlp', 'ffmpeg', 'ffprobe'], 'images': []}

def configure(args):
    cfg = settings()
    if not args.vault_root and not cfg:
        raise ValueError('setup_required: 请提供 --vault-root、--mode create|attach 和 --timezone')
    if args.vault_root:
        if not args.mode:
            raise ValueError('指定知识库目录时必须选择 --mode create|attach')
        vault = external_vault(args.vault_root, must_exist=args.mode == 'attach')
        if args.mode == 'create':
            if vault.exists() and any(vault.iterdir()):
                raise ValueError('初始化目标必须不存在或为空；已有知识库请用 attach')
            # All option validation happens before the first write.
    else:
        vault = external_vault(cfg['brain_root'])
    zone = args.timezone or cfg.get('timezone')
    if not zone:
        raise ValueError('首次配置必须明确 --timezone（例如 Asia/Shanghai）')
    ZoneInfo(zone)
    cfg.update(brain_root=str(vault), timezone=zone)
    if args.day_start_hour is not None:
        cfg['diary_day_start_hour'] = args.day_start_hour
    cfg.setdefault('diary_day_start_hour', 6)
    cfg.setdefault('images', {'mode': 'local'})
    if args.feishu_start_from:
        from datetime import datetime
        date = datetime.fromisoformat(args.feishu_start_from)
        if date.tzinfo is None:
            date = date.replace(tzinfo=ZoneInfo(zone))
        if date.timestamp() > datetime.now().timestamp():
            raise ValueError('同步起始时间不能在未来')
        cfg.setdefault('feishu', {})['start_from'] = date.isoformat(timespec='seconds')
    if args.feishu_entry:
        cfg.setdefault('feishu', {})['entries'] = [
            {'url': value, 'kind': feishu_url(value)} for value in args.feishu_entry]
    if args.browser:
        cfg.setdefault('media', {})['cookies_from_browser'] = args.browser
    if args.image_mode:
        cfg['images']['mode'] = args.image_mode
    if args.picgo_url:
        from urllib.parse import urlparse
        p = urlparse(args.picgo_url)
        if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.query:
            raise ValueError('无效的 PicGo 服务地址')
        cfg['images']['picgo_url'] = args.picgo_url
    if cfg['images']['mode'] == 'picgo' and not cfg['images'].get('picgo_url'):
        raise ValueError('图床模式需要 --picgo-url')
    if args.vault_root and args.mode == 'create':
        vault.mkdir(parents=True, exist_ok=True)
        for source in (ROOT / 'vault-template').rglob('*'):
            target = vault / source.relative_to(ROOT / 'vault-template')
            if source.is_dir(): target.mkdir(exist_ok=True)
            elif source.name != '.gitkeep':
                target.parent.mkdir(parents=True, exist_ok=True)
                data = source.read_bytes()
                if source.suffix == '.md' and '11-模板' not in source.parts:
                    from datetime import datetime
                    data = data.replace(b'{{created}}', datetime.now(ZoneInfo(zone)).strftime('%Y-%m-%dT%H:%M:%S').encode())
                with target.open('xb') as out: out.write(data)
    if not CONFIG.exists() or cfg != settings():
        atomic_json(CONFIG, cfg)
    return {'status': 'configured', 'vault_root': str(vault), 'timezone': zone,
            'diary_day_start_hour': cfg['diary_day_start_hour']}

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--vault-root'); p.add_argument('--mode', choices=['create', 'attach'])
    p.add_argument('--timezone'); p.add_argument('--day-start-hour', type=int, choices=range(24))
    p.add_argument('--feishu-start-from'); p.add_argument('--feishu-entry', action='append')
    p.add_argument('--browser'); p.add_argument('--image-mode', choices=['local', 'picgo'])
    p.add_argument('--picgo-url'); p.add_argument('--check', choices=list(TOOLS))
    a = p.parse_args()
    try:
        if a.check:
            missing = [tool for tool in TOOLS[a.check] if not shutil.which(tool)]
            if a.check == 'asr' and importlib.util.find_spec('requests') is None: missing.append('requests')
            if a.check == 'feishu' and importlib.util.find_spec('yaml') is None: missing.append('PyYAML')
            result = {'status': 'ready' if not missing else 'missing_dependencies',
                      'feature': a.check, 'missing': missing,
                      'note': '只检查本机依赖；不验证远端授权、服务额度或账号可访问范围。'}
            print(json.dumps(result, ensure_ascii=False, indent=2)); return bool(missing)
        print(json.dumps(configure(a), ensure_ascii=False, indent=2)); return 0
    except (ValueError, OSError, KeyError) as exc:
        print(json.dumps({'status': 'setup_required', 'error': str(exc)}, ensure_ascii=False)); return 1
if __name__ == '__main__': raise SystemExit(main())
