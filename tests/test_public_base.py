from __future__ import annotations
import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock
import pytest

ROOT = Path(__file__).resolve().parents[1]

def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m

def run(root, *args):
    return subprocess.run([sys.executable, *map(str, args)], cwd=root, text=True, capture_output=True)

@pytest.fixture
def project(tmp_path):
    target = tmp_path / 'relocated-base'
    shutil.copytree(ROOT, target, ignore=shutil.ignore_patterns('.venv', '.local', '*.local.json', '__pycache__', '.pytest_cache'))
    return target

def test_first_setup_attach_and_original_protection(project, tmp_path):
    vault = tmp_path / 'my-vault'
    args = ['scripts/setup.py', '--vault-root', vault, '--mode', 'create', '--timezone', 'Asia/Shanghai']
    first = run(project, *args)
    assert first.returncode == 0, first.stdout + first.stderr
    before = {p.relative_to(vault):p.read_bytes() for p in vault.rglob('*') if p.is_file()}
    assert '{{created}}' not in (vault/'99-配置/10-个人资料/个人档案.md').read_text()
    assert run(project, *args).returncode != 0
    assert run(project, 'scripts/setup.py').returncode == 0
    assert run(project, 'scripts/setup.py', '--vault-root', vault, '--mode', 'attach').returncode == 0
    assert before == {p.relative_to(vault):p.read_bytes() for p in vault.rglob('*') if p.is_file()}
    body = tmp_path / 'body.txt';body.write_bytes('原文  \n重复，重复。\n'.encode())
    result = run(project, 'skills/capture/scripts/save_capture.py', '--body-file',body,'--type','日记','--title','测试','--created','2026-01-02T01:30:00')
    assert result.returncode == 0, result.stdout+result.stderr
    note = vault/json.loads(result.stdout)['path']
    assert note.name.startswith('20260101-')
    assert note.read_bytes().endswith(body.read_bytes())
    saved = note.read_bytes()
    check = run(project, 'scripts/validate_frontmatter.py', '--vault-root',vault,'--check-write',note.relative_to(vault))
    assert check.returncode != 0
    assert note.read_bytes() == saved
    explicit = run(project, 'skills/capture/scripts/save_capture.py', '--body-file',body,'--type','日记','--title','指定日期','--created','2026-01-02T01:30:00','--record-date','2026-01-02')
    assert Path(json.loads(explicit.stdout)['path']).name.startswith('20260102-')

def test_setup_rejects_invalid_options_before_writing(project,tmp_path):
    vault = tmp_path/'no-write'
    result = run(project,'scripts/setup.py','--vault-root',vault,'--mode','create','--timezone','Invalid/Zone')
    assert result.returncode != 0
    assert not vault.exists()
    assert not (project/'config/locations.local.json').exists()
    result = run(project,'scripts/setup.py','--vault-root',project/'inside','--mode','create','--timezone','UTC')
    assert result.returncode != 0
    assert not (project/'inside').exists()

def test_url_optional_and_signed_url_not_saved(project,tmp_path):
    vault = tmp_path/'vault';vault.mkdir()
    assert run(project,'scripts/setup.py','--vault-root',vault,'--mode','attach','--timezone','UTC').returncode == 0
    before=(project/'config/locations.local.json').read_bytes()
    assert run(project,'scripts/setup.py','--feishu-entry','https://example.feishu.cn/minutes/me?signature=example').returncode != 0
    assert (project/'config/locations.local.json').read_bytes()==before
    assert run(project,'scripts/setup.py','--feishu-entry','https://example.feishu.cn/minutes/me').returncode == 0
    assert json.loads((project/'config/locations.local.json').read_text())['feishu']['entries'][0]['kind']=='minutes_list'

def test_empty_sync_bootstrap_binding_and_same_timestamp(tmp_path):
    m=load(ROOT/'skills/sync-feishu-recordings/scripts/discover_feishu_records.py','public_sync')
    base=tmp_path/'base';base.mkdir();vault=tmp_path/'vault';vault.mkdir()
    m.AGENT_ROOT=base
    args=m.build_parser().parse_args(['--vault-root',str(vault),'--start-from','2026-01-01'])
    with mock.patch.object(m.shutil,'which',return_value='/mock/lark-cli'), mock.patch.object(m,'auth_preflight',return_value={'identity_id':'test-id','tenant_id':'tenant'}):
        m.prepare_sync(args)
        assert not m.DEFAULT_SYNC_LEDGER.exists()
        boundary=m.boundaries_from_local('mock',vault,{'complete':[]})
        start=boundary['ai_notes']['create_time']
        assert boundary['minutes']['create_time']==start
        ai={'doc_token':'sameTime','title':'智能纪要：虚构','source_url':'https://example.feishu.cn/docx/sameTime','create_time':start,'identity':'smart_note','minutes_url':None,'gaps':[]}
        with mock.patch.object(m,'ai_note_search_page',return_value=([ai],False,None)),mock.patch.object(m,'validate_remote_candidate',side_effect=lambda _c,_v,x:x),mock.patch.object(m,'minutes_search_page',return_value=([],False,None)):
            result=m.discover(args)
        queue=json.loads((base/args.output).read_text())
        assert any(item.get('doc_token')=='sameTime' for item in queue['items'])
        assert not m.DEFAULT_SYNC_LEDGER.exists()
        args2=m.build_parser().parse_args(['--vault-root',str(vault)])
        with mock.patch.object(m,'auth_preflight',return_value={'identity_id':'other-id','tenant_id':'tenant'}):
            with pytest.raises(m.SyncError,match='账号或知识库'):
                m.prepare_sync(args2)
        newvault=tmp_path/'other-vault';newvault.mkdir();args2.vault_root=str(newvault)
        with pytest.raises(m.SyncError,match='账号或知识库'):m.prepare_sync(args2)

def test_no_start_date_never_scans_history(tmp_path):
    m=load(ROOT/'skills/sync-feishu-recordings/scripts/discover_feishu_records.py','no_start_sync')
    m.AGENT_ROOT=tmp_path;m.DEFAULT_SYNC_LEDGER=tmp_path/'missing.json'
    with pytest.raises(m.SyncError,match='首次同步'):
        m.boundaries_from_local('mock',tmp_path,{'complete':[]})

def test_default_image_mode_never_calls_curl(project,tmp_path):
    vault=tmp_path/'vault';vault.mkdir();image=tmp_path/'image.png';image.write_bytes(b'example-bytes')
    binpath=tmp_path/'bin';binpath.mkdir();marker=tmp_path/'called'
    curl=binpath/'curl';curl.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 99\n');curl.chmod(0o755)
    env={**os.environ,'PATH':str(binpath)+os.pathsep+os.environ['PATH']}
    result=subprocess.run(['bash',str(project/'skills/_shared/scripts/upload-images.sh'),'--vault-root',str(vault),str(image)],text=True,capture_output=True,env=env,timeout=10)
    assert result.returncode==0, result.stderr
    assert not marker.exists()
    copies=list((vault/'90-多媒体资源/图片/原始资料').iterdir());assert len(copies)==1
    assert copies[0].read_bytes()==image.read_bytes()

def test_teaching_validator_has_no_manufactured_decisions(tmp_path):
    m=load(ROOT/'skills/meeting-ingestion/scripts/validate_propagation.py','teaching_validator')
    vault=tmp_path.resolve();original=vault/'source.md';original.write_text('---\ntype: 逐字稿\nprotected: true\n---\n演示授课全文\n')
    event=vault/'teaching.md';event.write_text('---\ntype: 授课\nderived_from: ["[[source]]"]\n---\n'+''.join('## '+s+'\n演示\n' for s in m.TEACHING_REQUIRED_SECTIONS))
    receipt={'meeting_page':'teaching.md','page_kind':'teaching','protected_sources':[{'path':'source.md','sha256':hashlib.sha256(original.read_bytes()).hexdigest()}],'entities':[],'decisions':[],'action_items':[]}
    (vault/'receipt.json').write_text(json.dumps(receipt))
    result=m.validate(argparse.Namespace(vault_root=str(vault),receipt='receipt.json'))
    assert result['status']=='completed',result
    assert 'Key Decisions' not in event.read_text()

def test_no_global_install_and_package_references(project):
    result=run(project,'scripts/check_project.py')
    assert result.returncode==0,result.stdout

def test_relocated_dialogue_save_preserves_text_and_does_not_overwrite(project,tmp_path):
    vault=tmp_path/'vault'
    assert run(project,'scripts/setup.py','--vault-root',vault,'--mode','create','--timezone','UTC').returncode==0
    source=tmp_path/'dialogue.json'
    data={'thread':{'id':'example-thread','title':'虚构讨论','createdAt':1767225600},'page':{'order':'oldest_first','hasMore':False,'nextCursor':None},'turns':[{'id':'turn-example','status':'completed','error':None,'startedAt':1767225600,'items':[{'type':'userMessage','content':[{'type':'text','text':'请保留原话。  \n以及缩进\n  示例'}]},{'type':'agentMessage','text':'这是虚构回答。'}]}]}
    source.write_text(json.dumps(data,ensure_ascii=False))
    script='skills/ai-dialogue-ingest/scripts/ingest_dialogue.py'
    result=run(project,script,'--source-json',source)
    assert result.returncode==0,result.stdout+result.stderr
    original=Path(json.loads(result.stdout)['outputs']['path'])
    saved=original.read_bytes();assert '请保留原话。  \n以及缩进\n  示例' in original.read_text()
    assert run(project,script,'--source-json',source).returncode != 0
    assert original.read_bytes()==saved
    body=tmp_path/'note.txt';body.write_text('这是示例分析，仍需核实。\n')
    result=run(project,script,'--dialogue-file',original,'--note-body-file',body)
    assert result.returncode==0,result.stdout+result.stderr
    note=Path(json.loads(result.stdout)['outputs']['path']);assert note.is_relative_to(vault)
    assert 'derived_from:' in note.read_text()
    assert original.read_bytes()==saved

def test_invalid_metadata_blocks_write_and_never_changes_page(project,tmp_path):
    vault=tmp_path/'vault';vault.mkdir();note=vault/'note.md'
    for header in ['title: 只有标题','type: 知识\ncreated: 2026-99-01','type: 知识\ncreated: 2026-01-01\ntags: scalar']:
        note.write_text('---\n'+header+'\n---\n原文\n');before=note.read_bytes()
        check=run(project,'scripts/validate_frontmatter.py','--vault-root',vault,'--check-write','note.md')
        assert check.returncode != 0
        assert note.read_bytes()==before
