"""Parent-only actual formal Executor/shim control: zero generation, no builds.

Run as -m backend.formal_dependency_control from the reviewed integration root.
This uses a separate copied sample, never participant code or a live Case mount.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import time

from backend.formal_dependency_view import dependency_source, verified_view
from backend.formal_model import FormalModelAgentExecutor, FormalModelSettings, completed_model_session
from backend.formal_source import DVSourceAdapter
from backend.evaluation_runner import DockerAgentConfig
from backend.runtime_baseline import FrozenBaselines, _scan, physical_path, sha256_file

SCOPE='organizer-zero-call-dependency-control'
SNAPSHOT='a953d46c92bdbd65d04183bfc12cee4b8a042ca1ff59688d06aa0faa597ffa7f'


def save(path,value):
    with path.open('x',encoding='utf-8') as stream:
        json.dump(value,stream,indent=2,sort_keys=True)
    path.chmod(0o600)


def fingerprint(path):
    info=path.stat()
    return (info.st_dev,info.st_ino,info.st_uid,info.st_gid,info.st_mode,info.st_size,
            info.st_nlink,info.st_mtime_ns,info.st_ctime_ns)


def check_audit(audit,labels,dependencies):
    if (not completed_model_session(audit,**labels) or audit.get('actual_provider_request_count')!=0
            or audit.get('ledger')!=[] or 'max_requests' not in audit or audit['max_requests'] is not None
            or audit.get('max_output_tokens')!=32768 or audit.get('automatic_retries')!=0
            or audit.get('model_request_timeout_seconds')!=600
            or audit.get('build_feedback_enabled') is not False or audit.get('container_labels_verified') is not True
            or not verified_view(audit,dependencies)
            or not re.fullmatch(r'bb-formal-model-[a-f0-9]{24}',audit.get('container_name',''))
            or not re.fullmatch(r'[a-f0-9]{64}',audit.get('container_id',''))):
        raise ValueError('Actual formal host startup/zero-call/identity/readonly/cleanup proof missing')


def runtime_pin(root,manifest_path,manifest_sha256):
    manifest_path=physical_path(manifest_path,directory=False)
    if sha256_file(manifest_path)!=manifest_sha256:
        raise ValueError('Reviewed model runtime inventory hash mismatch')
    inventory=json.loads(manifest_path.read_text(encoding='utf-8'))
    files=inventory.get('runtime_files')
    if inventory.get('model_runtime_snapshot_sha256')!=SNAPSHOT or not isinstance(files,dict) or len(files)!=19:
        raise ValueError('Current reviewed 19-module Hosted snapshot required')
    for path in root.rglob('*'):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError('Source-only physical model runtime required')
        if path.is_file() and path.relative_to(root).as_posix() not in set(files)|{'snapshot.zip'}:
            raise ValueError('Unexpected runtime file/bytecode; stage a reviewed clean source copy')
    for name,expected in files.items():
        if (not isinstance(name,str) or Path(name).is_absolute() or '..' in Path(name).parts or '\\' in name
                or not name.endswith('.py') or sha256_file(physical_path(root/name,directory=False))!=expected):
            raise ValueError('Current Hosted source pin mismatch')
    if (root/'snapshot.zip').exists() and sha256_file(root/'snapshot.zip')!=SNAPSHOT:
        raise ValueError('Snapshot ZIP drift')
    return {name:sha256_file(root/name) for name in files}


def verify_own_container_absent(audit,image):
    name=audit['container_name']
    if not re.fullmatch(r'bb-formal-model-[a-f0-9]{24}',name):raise ValueError('Unsafe control container name')
    result=subprocess.run(['docker','ps','-aq','--filter','name=^/'+name+'$'],
        capture_output=True,text=True,timeout=10,check=True,shell=False)
    if result.stdout.strip():
        raise RuntimeError('Control container still exists; no broad cleanup or retry permitted')


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('runtime-root','key-file','runtime-manifest','dependency-file','out'):
        parser.add_argument('--'+name,type=Path,required=True)
    for name in ('image','runtime-manifest-sha256','dependency-sha256'):
        parser.add_argument('--'+name,required=True)
    parser.add_argument('--execute-zero-call-control',action='store_true')
    args=parser.parse_args(argv)
    if not args.execute_zero_call_control:
        parser.error('No Docker without explicit --execute-zero-call-control; no model generation is authorized')
    if (os.name!='posix' or os.getuid()==0 or os.geteuid()==0
            or not re.fullmatch(r'sha256:[a-f0-9]{64}',args.image)
            or any(not re.fullmatch(r'[a-f0-9]{64}',v) for v in (args.runtime_manifest_sha256,args.dependency_sha256))):
        parser.error('Non-root Linux organizer and exact reviewed image/file pins required')
    started=time.monotonic();out=None
    summary={'scope':SCOPE,'status':'failed','participant_scope':False,'accepted_for_scoring':False,
        'acceptance_generated':False,'participant_qualification':False,'bill_participant':False,
        'automatic_retries':0,'builds':0,'model_calls':None,'wall_budget_seconds':240}
    try:
        root=physical_path(args.runtime_root);sample=physical_path(args.dependency_file,directory=False)
        key=physical_path(args.key_file,directory=False)
        settings=FormalModelSettings(root,key);settings.validate()
        runtime_files=runtime_pin(root,args.runtime_manifest,args.runtime_manifest_sha256)
        original_identity=fingerprint(sample);key_identity=fingerprint(key)
        if sample.suffix!='.deb' or not 0<sample.stat().st_size<=64*1024**2 or sha256_file(sample)!=args.dependency_sha256:
            raise ValueError('One small exact frozen DEB sample is required')
        candidate=Path(os.path.abspath(args.out));physical_path(candidate.parent)
        protected=(root,sample,key,Path(__file__).resolve().parent,physical_path(args.runtime_manifest,directory=False))
        if candidate.exists() or candidate.is_symlink() or any(candidate.is_relative_to(p) or p.is_relative_to(candidate) for p in protected):
            raise ValueError('Fresh independent private control output required')
        candidate.mkdir(mode=0o700);out=candidate
        labels={'team_id':'organizer-dependency-control','run_id':'RO-'+secrets.token_hex(12),
                'case_id':'organizer-readonly-dependencies'}
        case=out/'baseline';case.mkdir(mode=0o700)
        for name in ('input','dependencies','config'):(case/name).mkdir(mode=0o700)
        (case/'input/control.txt').write_text('organizer diagnostic only; not a repair or build\n')
        save(case/'manifest.json',{'case_id':labels['case_id'],'build':{'recipe':'input/control.txt'}})
        shutil.copyfile(sample,case/'dependencies/sample.deb')
        # Owner DAC deliberately permits writes: only the actual readonly bind
        # may produce the required EROFS. These are independent private bytes.
        (case/'dependencies/sample.deb').chmod(0o600)
        if fingerprint(sample)!=original_identity or sha256_file(case/'dependencies/sample.deb')!=args.dependency_sha256:
            raise ValueError('Independent sample copy/source identity mismatch')
        before=_scan(case,hash_files=True)[1]
        digest=hashlib.sha256(json.dumps(before,sort_keys=True).encode()).hexdigest()
        guard=FrozenBaselines();guard.verify(case,digest)
        workspace=out/'workspace'
        for name in ('input','work','output'):(workspace/name).mkdir(mode=0o700,parents=True,exist_ok=True)
        adapter=DVSourceAdapter(None,agent_view_mode='source-and-metadata-v1',readonly_dependencies=True)
        prepared=adapter.prepare(case,out/'source-view')
        adapter.copy_agent_case(prepared,workspace/'work/repo')
        save(workspace/'input/task.json',{'scope':SCOPE,'case_id':labels['case_id'],
            'dependency_sha256':args.dependency_sha256,'probe_tag':secrets.token_hex(12),**prepared.task_metadata})
        agent=out/'agent';agent.mkdir(mode=0o700)
        agent_source=Path(__file__).with_name('formal_dependency_agent.py')
        agent_sha=sha256_file(agent_source)
        shutil.copyfile(agent_source,agent/'main.py');(agent/'main.py').chmod(0o400)
        if time.monotonic()-started>40:raise TimeoutError('Preflight exceeded zero-call control budget')
        executor=FormalModelAgentExecutor(DockerAgentConfig(args.image,('python3','/agent/main.py'),60,
            memory='1g',cpus='1',pids_limit=128,workspace_bytes=128*1024**2),settings,
            **labels,model_call_policy='formal-observe-only-v1',frozen_dependencies=case/'dependencies')
        component_files={name:sha256_file(Path(__file__).with_name(name)) for name in (
            'formal_dependency_view.py','formal_dependency_control.py','formal_dependency_agent.py',
            'formal_model.py','formal_model_process.py','formal_source.py')}
        summary.update(labels=labels,dependency_sha256=args.dependency_sha256,agent_sha256=agent_sha,
            runtime_files=runtime_files,full_frozen_case_sha256=digest,
            control_implementation_files=component_files,
            control_implementation_sha256=hashlib.sha256(json.dumps(component_files,sort_keys=True).encode()).hexdigest(),
            formal_executor_implementation_sha256=sha256_file(Path(__file__).with_name('formal_model.py')),
            formal_process_implementation_sha256=sha256_file(Path(__file__).with_name('formal_model_process.py')))
        result=executor.run(agent_dir=agent,workspace=workspace,log_path=out/'agent.log',
                            gateway_socket=out/'never-mounted-build.sock',gateway_token='')
        audit=json.loads((out/'model-access.json').read_text());check_audit(audit,labels,case/'dependencies')
        facts=json.loads((workspace/'output/agent-result.json').read_text())
        if (result.status!='completed' or facts.get('scope')!=SCOPE or facts.get('model_requests_attempted')!=0
                or facts.get('readonly_errno')!=[errno.EROFS,errno.EROFS] or facts.get('model_ready') is not True
                or facts.get('source_modified') is not False or facts.get('dependency_sha256')!=args.dependency_sha256
                or any((workspace/'work/repo/dependencies').iterdir())
                or any((prepared.root/'dependencies').iterdir())):
            raise ValueError('Actual class/readonly/empty-host-view diagnostic failed')
        verify_own_container_absent(audit,args.image)
        guard.verify(case,digest)
        if (fingerprint(sample)!=original_identity or sha256_file(sample)!=args.dependency_sha256
                or fingerprint(key)!=key_identity or sha256_file(agent_source)!=agent_sha
                or sha256_file(agent/'main.py')!=agent_sha
                or any(sha256_file(Path(__file__).with_name(name))!=value for name,value in component_files.items())
                or runtime_pin(root,args.runtime_manifest,args.runtime_manifest_sha256)!=runtime_files):
            raise ValueError('Original sample/runtime/key identity or diagnostic Agent changed')
        if time.monotonic()-started>240:raise TimeoutError('Zero-call control wall budget exceeded')
        summary.update(status='controls_passed',model_calls=0,cleanup_confirmed=True,
                       original_inputs_unchanged=True,agent_facts=facts,host_audit=audit)
    except Exception as error:
        summary.update(status='failed',error_type=type(error).__name__,error=str(error)[:500])
    finally:
        if out is not None and out.exists():
            audit_path=out/'model-access.json'
            if audit_path.is_file() and not audit_path.is_symlink():
                try:
                    audit=json.loads(audit_path.read_text());summary['host_audit']=audit
                    summary['model_calls']=audit.get('actual_provider_request_count')
                except (OSError,ValueError):summary['audit_unreadable']=True
            summary['elapsed_seconds']=round(time.monotonic()-started,3)
            save(out/'summary.json',summary)
    print(json.dumps({key:summary.get(key) for key in ('status','model_calls','cleanup_confirmed','error')}))
    return 0 if summary['status']=='controls_passed' else 2


if __name__=='__main__':raise SystemExit(main())
