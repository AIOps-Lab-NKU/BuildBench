"""Private formal model host process. Never execute participant Python on host."""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
import tempfile
import threading
import time


def observed_formal_session(policy, team_id, run_id, case_id):
    """Account known usage against the formal ceiling without changing requests."""
    from bb_gateway.core import Session
    if policy.token_budget is not None or policy.max_requests is not None or policy.input_reservation != 0:
        raise ValueError('Observed accounting requires the uncapped formal policy')
    class ObservedSession(Session):
        def reserve(self, output):
            with self.lock:
                reserved = super().reserve(self.policy.max_output_tokens)
                self.requested_output = output
                return reserved

        def finish(self, reserve, usage, outcome, path, elapsed):
            with self.lock:
                record = super().finish(reserve, usage, outcome, path, elapsed)
                record['requested_max_output_tokens'] = self.requested_output
                record['provider_output_limit_overrun'] = bool(
                    record['usage_complete'] and usage['output_tokens'] > self.requested_output)
                return record
    return ObservedSession(policy, team_id, run_id, case_id)


def run(payload):
    from bb_gateway.core import Gateway,NativeTransport,Policy,Session
    from bb_gateway.credentials import load_key
    from bb_gateway.participant import ChatTransport
    from bb_gateway.server import UnixGateway
    from hosted_smoke_mvp.executor import docker as control_docker,launch_args,inspect_configuration,drain_agent_log,write_json
    def docker(args, timeout=30):
        return control_docker(args, timeout=max(timeout, 300 if args[0] == 'create' else 120))
    from backend.formal_model import FormalModelSettings
    from backend.formal_dependency_view import bind_args, inspect_model
    required={'team_id','run_id','case_id','runtime_root','key_file','image','entrypoint','timeout_seconds',
        'workspace_bytes','request_timeout_seconds','max_output_tokens','agent_dir','workspace','audit_path'}
    if not required <= set(payload) or set(payload)-required-{'frozen_dependencies', 'upstream_model'}:
        raise ValueError('Invalid formal model invocation')
    if os.getuid()==0 or os.geteuid()==0:
        raise ValueError('Formal model host and Agent must be non-root')
    root=Path(payload['runtime_root']);agent=Path(payload['agent_dir']);workspace=Path(payload['workspace']);audit=Path(payload['audit_path'])
    frozen=payload.get('frozen_dependencies')
    if frozen is not None and (not isinstance(frozen,str) or not frozen):
        raise ValueError('Optional frozen_dependencies must be a physical directory string or null')
    dependency_bind=bind_args(frozen,workspace,payload['case_id'])
    settings=FormalModelSettings(root,Path(payload['key_file']),payload['request_timeout_seconds'],
        payload['max_output_tokens'], payload.get('upstream_model', FormalModelSettings.upstream_model))
    settings.validate()
    timeout=payload['timeout_seconds']
    if type(timeout) is not int or timeout<=0:raise ValueError('Explicit positive Agent timeout required')
    policy=Policy(max_requests=None,max_output_tokens=settings.max_output_tokens,input_reservation=0,token_budget=None,
        max_body_bytes=16*1024*1024,timeout_seconds=settings.request_timeout_seconds,ttl_seconds=timeout+120,
        chat_only=True,strict_final_schema=False,upstream_model=settings.upstream_model)
    session=observed_formal_session(policy,payload['team_id'],payload['run_id'],payload['case_id'])
    report={'schema_version':'0.1','mode':'live','status':'starting','scope':'formal-case','ledger':[],
        **session.labels,'actual_provider_request_count':0,'automatic_retries':0,'max_requests':None,
        'max_output_tokens':policy.max_output_tokens,'token_budget':None,'agent_runtime_limit_seconds':timeout,
        'upstream_model':policy.upstream_model,
        'model_request_timeout_seconds':policy.timeout_seconds,'build_feedback_enabled':False,
        'ready_before_agent_entrypoint':False}
    lock=threading.RLock();start=[None];created=False;runtime=None;code=1;process=None
    name='bb-formal-model-'+secrets.token_hex(12)
    labels={'buildbench.formal.'+key:str(payload[key]) for key in ('team_id','run_id','case_id')}
    report['container_name']=name
    image_id=None
    def save():
        with lock:
            report['ledger']=session.records;report['actual_provider_request_count']=session.requests
            write_json(audit,report)
    def begin():
        with lock:
            if start[0] is not None or session.requests:raise ValueError('Agent runtime clock cannot be reset')
            start[0]=time.monotonic()
            report['ready_before_agent_entrypoint']=True
            save()
    def deadline():
        if start[0] is None:raise ValueError('Agent has not started')
        return start[0]+timeout
    def inspect_owned(metadata):
        if (metadata.get('Image')!=image_id or not re.fullmatch(r'[a-f0-9]{64}',metadata.get('Id',''))
                or metadata.get('Name')!='/'+name
                or any(metadata.get('Config',{}).get('Labels',{}).get(k)!=v for k,v in labels.items())):
            raise ValueError('Formal model container ownership/image mismatch')
        return metadata['Id']
    def remove():
        query=['ps','-aq','--filter','name=^/'+name+'$']
        if docker(query,timeout=10).strip():
            metadata=json.loads(docker(['inspect',name],timeout=10))[0]
            container_id=inspect_owned(metadata)
            previous_id=report.get('container_id')
            if previous_id is not None and previous_id!=container_id:
                raise ValueError('Formal container name was replaced; do not remove it')
            docker(['rm','-f',container_id],timeout=15)
        if docker(query,timeout=10).strip():raise RuntimeError('Formal container cleanup is uncertain')
    session.begin_agent=begin;session.agent_deadline_provider=deadline
    previous=signal.signal(signal.SIGTERM,lambda *args:(_ for _ in ()).throw(InterruptedError()))
    try:
        image_id=docker(['image','inspect',payload['image'],'--format','{{.Id}}']).strip()
        if not re.fullmatch(r'sha256:[a-f0-9]{64}',image_id):raise ValueError('Runtime digest missing')
        transport=ChatTransport(NativeTransport('https://vip.tokrouter.ai/api/v1',load_key(settings.key_file)))
        with tempfile.TemporaryDirectory(prefix='bb-formal-model-') as directory:
            runtime=Path(directory);runtime.chmod(0o700)
            (runtime/'token').write_text(session.token);(runtime/'token').chmod(0o400)
            (runtime/'startup-policy.json').write_text(json.dumps({'bridge_timeout_seconds':610,'record_agent_start':True}))
            with UnixGateway(Gateway(session,transport,audit=lambda row:save()),runtime/'model.sock'):
                launch=launch_args(root,runtime,agent,workspace,payload['entrypoint'])
                launch[launch.index('sha256:8fb099199b9f2d70342674bd9dbccd3ed03a258f26bbd1d556822c6dfc60c317')]=image_id
                label_args=[value for key,item in labels.items() for value in ('--label',key+'='+item)]
                docker(['create','--name',name,'--log-driver','none',*label_args,*dependency_bind,*launch],timeout=120);created=True
                metadata=json.loads(docker(['inspect',name]))[0]
                report['container_id']=inspect_owned(metadata)
                report['docker_config']=inspect_model(metadata,root,runtime,agent,workspace,image_id,
                    frozen_dependencies=frozen,case_id=payload['case_id'],hosted_inspect=inspect_configuration)
                report['container_labels_verified']=True
                report['status']='agent_running';save()
                process=subprocess.Popen(['docker','start','-a',name],stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
                log_thread=threading.Thread(target=drain_agent_log,args=(process.stdout,session.token),daemon=True);log_thread.start()
                launched=time.monotonic()
                try:
                    while process.poll() is None:
                        if start[0] is None and time.monotonic()-launched>60:
                            report['timeout_phase']='model_access_setup';raise TimeoutError()
                        if start[0] is not None and time.monotonic()>=deadline():
                            report['timeout_phase']='agent_execution';raise TimeoutError()
                        total=sum(p.stat().st_size for base in ('work','output') for p in (workspace/base).rglob('*') if p.is_file() and not p.is_symlink())
                        if total>payload['workspace_bytes']:raise ValueError('Workspace quota exceeded')
                        time.sleep(.25)
                    code=int(docker(['inspect','--format','{{.State.ExitCode}}',name]).strip())
                    report['ready_before_agent_entrypoint']=start[0] is not None
                    report['status']='succeeded' if code==0 and start[0] is not None else 'failed'
                    if any(not r.get('usage_complete') or r.get('frozen') or r.get('outcome')!='completed' for r in session.records):
                        report['status']='model_usage_uncertain';code=1
                finally:
                    if process.poll() is None:
                        remove();created=False;report['disposable_container_removed']=True
                        process.wait(timeout=10)
                    log_thread.join(timeout=10)
    except Exception as exc:
        report.update(status='failed',error_type=type(exc).__name__);code=1
        print('Controlled formal model execution failed; inspect the host audit.',flush=True)
    finally:
        session.revoke();report['task_credential_revoked']=session.revoked
        if created or image_id is not None:
            try:remove();report['disposable_container_removed']=True
            except Exception:report['disposable_container_removed']=False;code=1
        report['model_runtime_removed']=runtime is not None and not runtime.exists()
        save();signal.signal(signal.SIGTERM,previous)
    return code


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--config',type=Path,required=True);args=parser.parse_args()
    info=args.config.lstat()
    if args.config.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_mode&0o077 or info.st_uid!=os.getuid() or info.st_size>16384:
        raise ValueError('Private organizer invocation required')
    return run(json.loads(args.config.read_text()))

if __name__=='__main__':raise SystemExit(main())
