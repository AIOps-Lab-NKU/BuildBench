"""Explicit controlled-model Agent executor for the formal Case runner.

This is a host-side adapter, not permission to bypass approved isolation preflight.
The existing formal Worker remains disabled unless its organizer supplies this
executor explicitly. Supplier credentials never enter the Agent container.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

from backend.evaluation_runner import AgentExecution, DockerAgentConfig
from backend.formal_dependency_view import dependency_source, mountpoint, verified_view


class FormalModelError(ValueError):
    pass


class FormalModelInfrastructureError(RuntimeError):
    """Missing host proof/uncertain provider usage is not a repair-score rule."""


@dataclass(frozen=True)
class FormalModelSettings:
    runtime_root: Path
    key_file: Path
    request_timeout_seconds: int = 600
    max_output_tokens: int = 32768
    upstream_model: str = 'gpt-5.6-sol'

    def validate(self):
        if (type(self.request_timeout_seconds) is not int or not 0 < self.request_timeout_seconds <= 600
                or type(self.max_output_tokens) is not int or not 0 < self.max_output_tokens <= 32768):
            raise FormalModelError('Invalid explicit formal model policy')
        if self.upstream_model not in ('gpt-5.6-sol', 'gpt-6.1-sol'):
            raise FormalModelError('Unsupported formal upstream model')
        for path in (self.runtime_root, self.key_file):
            if not path.is_absolute() or path.is_symlink() or any(p.is_symlink() for p in path.parents):
                raise FormalModelError('Organizer-owned physical model paths required')
        for name in ('bb_gateway/core.py', 'bb_gateway/bridge.py', 'bb_gateway/participant.py',
                     'bb_gateway/server.py', 'hosted_smoke_mvp/startup.py', 'hosted_smoke_mvp/executor.py'):
            path = self.runtime_root/name
            if not path.is_file() or path.is_symlink():
                raise FormalModelError('Controlled model runtime is incomplete')
        info = self.key_file.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= 4096:
            raise FormalModelError('Invalid host-only upstream credential file')
        if os.name != 'nt' and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise FormalModelError('Host-only credential must be owner-readable only')


def verified_model_call(audit, *, team_id, run_id, case_id):
    """Use host ledger evidence, never an Agent's claimed planner/result."""
    if (not isinstance(audit, dict) or audit.get('status') != 'succeeded'
            or audit.get('mode') != 'live' or type(audit.get('actual_provider_request_count')) is not int
            or audit['actual_provider_request_count'] < 1
            or any(audit.get(key) is not True for key in (
                'task_credential_revoked', 'disposable_container_removed', 'model_runtime_removed'))):
        return False
    rows = audit.get('ledger')
    if not isinstance(rows, list):return False
    return any(isinstance(row, dict)
        and row.get('team_id') == team_id and row.get('run_id') == run_id and row.get('case_id') == case_id
        and row.get('route') == '/v1/chat/completions' and row.get('outcome') == 'completed'
        and row.get('upstream_http_status') == 200 and row.get('usage_complete') is True
        and row.get('frozen') is False and isinstance(row.get('usage'), dict)
        and all(type(row['usage'].get(key)) is int and row['usage'][key] >= 0 for key in ('input_tokens','output_tokens'))
        for row in rows)


def completed_model_session(audit, *, team_id, run_id, case_id):
    """Formal observe-only proposal: zero calls is not a repair score penalty.

    Host startup, identity, accounting and cleanup remain mandatory. If calls
    were made, ALL of them must have complete successful host-ledger evidence.
    Agent-reported usage/repair_status is never used as an alternative proof.
    """
    labels = {'team_id':team_id,'run_id':run_id,'case_id':case_id}
    if (not isinstance(audit,dict) or audit.get('status') != 'succeeded' or audit.get('mode') != 'live'
            or any(audit.get(key) != value for key,value in labels.items())
            or audit.get('ready_before_agent_entrypoint') is not True
            or any(audit.get(key) is not True for key in (
                'task_credential_revoked','disposable_container_removed','model_runtime_removed'))):
        return False
    count,rows = audit.get('actual_provider_request_count'),audit.get('ledger')
    if type(count) is not int or count < 0 or not isinstance(rows,list) or len(rows) != count:
        return False
    return all(isinstance(row,dict)
        and all(row.get(key) == value for key,value in labels.items())
        and row.get('route') == '/v1/chat/completions' and row.get('outcome') == 'completed'
        and row.get('upstream_http_status') == 200 and row.get('usage_complete') is True
        and row.get('frozen') is False and isinstance(row.get('usage'),dict)
        and all(type(row['usage'].get(key)) is int and row['usage'][key] >= 0
                for key in ('input_tokens','output_tokens')) for row in rows)


class FormalModelAgentExecutor:
    """AgentExecutor adapter; does not enable queue dispatch or build feedback."""
    def __init__(self, config: DockerAgentConfig, settings: FormalModelSettings, *, team_id, run_id, case_id,
                 model_call_policy='qualification-required-v1', frozen_dependencies: Path | None = None):
        if model_call_policy not in ('qualification-required-v1','formal-observe-only-v1'):
            raise FormalModelError('Explicit reviewed model-call policy required')
        self.model_call_policy = model_call_policy
        if not re.fullmatch(r'(?:sha256:[a-f0-9]{64}|[^\s]+@sha256:[a-f0-9]{64})', config.image):
            raise FormalModelError('Pinned Agent image required')
        if (not config.entrypoint or config.entrypoint[0] not in ('python','python3')
                or type(config.timeout_seconds) is not int or config.timeout_seconds <= 0
                or config.workspace_bytes <= 0):
            raise FormalModelError('Invalid formal Agent runtime configuration')
        if config.cpus != '1' or config.memory != '1g' or config.pids_limit != 128:
            raise FormalModelError('Controlled model adapter requires explicit verified 1CPU/1GiB/128PID profile')
        for value in (team_id,run_id,case_id):
            if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,199}',value):
                raise FormalModelError('Explicit team/run/Case identity required')
        self.config,self.settings = config,settings
        self.labels = {'team_id':team_id,'run_id':run_id,'case_id':case_id}
        self.frozen_dependencies = (dependency_source(frozen_dependencies, case_id)
                                    if frozen_dependencies is not None else None)

    def run(self, *, agent_dir, workspace, log_path, gateway_socket, gateway_token):
        # Deliberately do not pass the build socket/capability to a model-only Agent.
        del gateway_socket,gateway_token
        self.settings.validate()
        if os.name == 'posix' and (os.getuid() == 0 or os.geteuid() == 0):
            raise FormalModelError('The controlled model Agent must use a non-root host identity')
        for path in (agent_dir,workspace,log_path.parent):
            if path.is_symlink() or not path.is_dir() or any(parent.is_symlink() for parent in path.parents):
                raise FormalModelError('Physical formal attempt paths required')
        if self.frozen_dependencies is not None:
            dependency_source(self.frozen_dependencies, self.labels['case_id'])
            mountpoint(workspace, self.frozen_dependencies)
        audit_path = log_path.parent/'model-access.json'
        if audit_path.exists() or audit_path.is_symlink() or log_path.exists() or log_path.is_symlink():
            raise FormalModelError('Formal attempt output must not be reused')
        payload = {**self.labels,'runtime_root':str(self.settings.runtime_root),'key_file':str(self.settings.key_file),
            'image':self.config.image,'entrypoint':list(self.config.entrypoint),
            'timeout_seconds':self.config.timeout_seconds,'workspace_bytes':self.config.workspace_bytes,
            'request_timeout_seconds':self.settings.request_timeout_seconds,'max_output_tokens':self.settings.max_output_tokens,
            'upstream_model':self.settings.upstream_model,
            'agent_dir':str(agent_dir.resolve()),'workspace':str(workspace.resolve()),'audit_path':str(audit_path.resolve()),
            'frozen_dependencies':str(self.frozen_dependencies) if self.frozen_dependencies is not None else None}
        started=time.monotonic()
        with tempfile.TemporaryDirectory(prefix='bb-formal-config-') as directory:
            config_path=Path(directory)/'config.json'
            config_path.write_text(json.dumps(payload)+'\n',encoding='utf-8');config_path.chmod(0o600)
            environment={key:os.environ[key] for key in ('PATH','LANG','LC_ALL','SYSTEMROOT') if key in os.environ}
            environment.update(PYTHONPATH=os.pathsep.join((str(Path(__file__).resolve().parents[1]),str(self.settings.runtime_root))),
                               PYTHONDONTWRITEBYTECODE='1')
            command=[sys.executable,'-B','-m','backend.formal_model_process','--config',str(config_path)]
            process=None
            with log_path.open('xb') as log:
                try:
                    process=subprocess.Popen(command,stdout=log,stderr=subprocess.STDOUT,env=environment,shell=False,
                                             cwd=Path(__file__).resolve().parents[1])
                    code=process.wait(timeout=self.config.timeout_seconds+100)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:process.wait(timeout=20)
                    except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)
                    return AgentExecution('timeout',124,int(time.monotonic()-started),True,'Controlled model Agent timed out.')
        if audit_path.is_symlink() or not audit_path.is_file() or audit_path.stat().st_size>2*1024*1024:
            if self.model_call_policy == 'formal-observe-only-v1':
                raise FormalModelInfrastructureError('Formal model host audit is unavailable; operator review required.')
            return AgentExecution('agent_error',code or 1,int(time.monotonic()-started),message='Controlled model audit is unavailable.')
        try:audit=json.loads(audit_path.read_text())
        except (OSError,ValueError):
            if self.model_call_policy == 'formal-observe-only-v1':
                raise FormalModelInfrastructureError('Formal model host audit is invalid; operator review required.')
            audit={}
        if not isinstance(audit,dict) and self.model_call_policy == 'formal-observe-only-v1':
            raise FormalModelInfrastructureError('Formal model host audit must be an object; operator review required.')
        if self.frozen_dependencies is not None and (not isinstance(audit,dict) or not verified_view(audit,self.frozen_dependencies)):
            raise FormalModelInfrastructureError('Readonly frozen dependency view was not verified by the host inspector.')
        policy_check = (completed_model_session if self.model_call_policy == 'formal-observe-only-v1'
                        else verified_model_call)
        if code == 0 and policy_check(audit,**self.labels):
            return AgentExecution('completed',0,int(time.monotonic()-started))
        if self.model_call_policy == 'formal-observe-only-v1' and (
                code == 0 or audit.get('status') == 'model_usage_uncertain'
                or (audit.get('status') == 'failed' and audit.get('ready_before_agent_entrypoint') is not True)):
            raise FormalModelInfrastructureError('Formal host model accounting cannot be verified; no automatic paid retry.')
        timed_out=audit.get('timeout_phase') == 'agent_execution'
        return AgentExecution('timeout' if timed_out else 'agent_error',code or 1,int(time.monotonic()-started),timed_out,
            'Controlled model access timed out.' if timed_out else
            ('Official model session audit is incomplete; inspect model-access.json and Agent result.'
             if self.model_call_policy == 'formal-observe-only-v1' else
             'No verified successful official model call; inspect model-access.json and Agent result.'))
