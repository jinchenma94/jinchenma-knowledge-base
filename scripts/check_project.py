#!/usr/bin/env python3
"""Offline package checks: skills, local references and accidental private paths."""
import json
import re
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
EXPECTED = set('capture query media-ingest ai-dialogue-ingest knowledge-analysis entity-propagation enrich sync-feishu-recordings feishu-fetch audio-transcription meeting-ingestion'.split())
errors = []
skills = {p.parent.name for p in (ROOT / 'skills').glob('*/SKILL.md')}
if skills != EXPECTED: errors.append('Skill 集合不等于预期 11 个')
manifest = json.loads((ROOT / 'skills/manifest.json').read_text())
if {s['name'] for s in manifest['skills']} != EXPECTED: errors.append('manifest 不一致')
for p in ROOT.rglob('*'):
    if any(part in {'.venv', '.local', '__pycache__', '.git', '.pytest_cache'} for part in p.relative_to(ROOT).parts): continue
    if p.is_symlink(): errors.append(f'禁止分发软链: {p.relative_to(ROOT)}')
    if not p.is_file() or p.suffix not in {'.md', '.py', '.json', '.yaml', '.sh'}: continue
    text = p.read_text()
    if p.name != 'check_project.py' and '/Users/' in text: errors.append(f'个人绝对路径: {p.relative_to(ROOT)}')
    if p.suffix == '.md':
        for target in re.findall(r'\]\(([^)]+)\)', text):
            target = target.split('#')[0]
            if not target or '://' in target or '<' in target or '${' in target or '{{' in target: continue
            if not (p.parent / target).exists(): errors.append(f'断链: {p.relative_to(ROOT)} -> {target}')
print(json.dumps({'ok': not errors, 'skill_count': len(skills), 'errors': errors}, ensure_ascii=False, indent=2))
raise SystemExit(bool(errors))
