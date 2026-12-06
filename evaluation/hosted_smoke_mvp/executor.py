"""Isolated replacement for the copied Starter Kit Agent-launch segment only."""
import argparse
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import secrets
import stat
import re
import subprocess
import tempfile
import threading
import time
import sys
from bb_gateway.core import Gateway, NativeTransport, Policy, Session
from bb_gateway.credentials import load_key
from bb_gateway.mock_hello import HelloMockTransport
from bb_gateway.server import UnixGateway
IMAGE_ID = 'sha256:8fb099199b9f2d70342674bd9dbccd3ed03a258f26bbd1d556822c6dfc60c317'
from hosted_smoke_mvp.timeouts import (MODEL_SECONDS, BRIDGE_SECONDS, AGENT_SECONDS,
    TOKEN_TTL_SECONDS, CHANNEL_SETUP_SECONDS, SmokeTimeout, entry_deadline)


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.replace(path)


def docker(args, timeout=30):
    result = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('Isolated Docker command failed')
    return result.stdout


def drain_agent_log(pipe, token, maximum=8*1024*1024):
    """Bound host log storage and mask the per-task credential across chunks."""
    secret = token.encode()
    pending, written, truncated = b'', 0, False
    def emit(raw):
        nonlocal written, truncated
        safe = raw.replace(secret, b'<task-credential>')
        room = max(0, maximum-written)
        if room:
            sys.stdout.write(safe[:room].decode('utf-8', errors='replace'))
            sys.stdout.flush()
            written += min(room, len(safe))
        if len(safe)>room and not truncated:
            print('\n[Agent log truncated at the storage safety limit.]', flush=True)
            truncated = True
    try:
        while True:
            chunk = pipe.read(4096)
            if not chunk:break
            pending += chunk
            # Replace before splitting so a credential cannot straddle emissions.
            pending = pending.replace(secret, b'<task-credential>')
            keep = len(secret)-1
            if len(pending)>keep:
                emit(pending[:-keep]);pending=pending[-keep:]
        emit(pending)
    finally:
        pipe.close()


def retain_sdk_trace(workspace, audit):
    path = workspace / 'output/sdk-local-diagnostic.json'
    if path.is_symlink():
        raise ValueError('Diagnostic symlink rejected')
    if not path.exists():
        return None
    entry = path.stat()
    if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or entry.st_size > 8192:
        raise ValueError('Invalid diagnostic file')
    value = json.loads(path.read_text())
    from sdk_smoke_mvp.trace_entrypoint import SAFE_REASONS
    if (set(value) != {'schema_version', 'local_validation_errors', 'raw_error_or_model_text_logged'}
            or value['schema_version'] != '0.1' or value['raw_error_or_model_text_logged'] is not False
            or not isinstance(value['local_validation_errors'], list) or len(value['local_validation_errors']) > 8):
        raise ValueError('Invalid diagnostic schema')
    for row in value['local_validation_errors']:
        if (not isinstance(row, dict) or set(row) != {'module', 'line', 'reason_code'}
                or row['module'] not in ('main.py', 'adapter.py', 'edit.py')
                or type(row['line']) is not int or not 0 < row['line'] <= 10000
                or row['reason_code'] not in set(SAFE_REASONS.values()) | {'unclassified_local_error'}):
            raise ValueError('Diagnostic values outside safe allowlist')
    write_json(audit.parent / 'sdk-local-diagnostic.json', value)
    return value


def launch_args(root, runtime, agent, workspace, entrypoint):
    return ['--pull', 'never', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges', '--cpus', '1', '--memory', '1g', '--pids-limit', '128',
            '--user', f'{os.getuid()}:{os.getgid()}', '-e', 'HOME=/tmp', '-e', 'PYTHONDONTWRITEBYTECODE=1',
            '-e', 'PYTHONPATH=/agent', '-e', 'BB_WORKSPACE=/workspace',
            '--tmpfs', '/tmp:rw,nosuid,nodev,size=64m',
            '-v', f'{agent}:/agent:ro', '-v', f'{workspace / "input"}:/workspace/input:ro',
            '-v', f'{workspace / "work"}:/workspace/work', '-v', f'{workspace / "output"}:/workspace/output',
            '-v', f'{runtime}:/run/bb-model:ro', '-v', f'{root / "bb_gateway/bridge.py"}:/opt/bb/model_bridge.py:ro',
            '-v', f'{root / "hosted_smoke_mvp/startup.py"}:/opt/bb/startup.py:ro',
            '-w', '/agent', IMAGE_ID, 'python', '/opt/bb/startup.py', *entrypoint]


def inspect_configuration(metadata, root, runtime, agent, workspace, expected_image=IMAGE_ID):
    host, config = metadata['HostConfig'], metadata['Config']
    expected = {'/agent': (str(agent), False), '/workspace/input': (str(workspace / 'input'), False),
                '/workspace/work': (str(workspace / 'work'), True), '/workspace/output': (str(workspace / 'output'), True),
                '/run/bb-model': (str(runtime), False),
                '/opt/bb/model_bridge.py': (str(root / 'bb_gateway/bridge.py'), False),
                '/opt/bb/startup.py': (str(root / 'hosted_smoke_mvp/startup.py'), False)}
    actual = {item['Destination']: (item['Source'], item['RW']) for item in metadata['Mounts'] if item['Type'] == 'bind'}
    if actual != expected or any(item['Type'] not in ('bind', 'tmpfs') for item in metadata['Mounts']):
        raise ValueError('Agent mount allowlist mismatch')
    if (host['NetworkMode'] != 'none' or not host['ReadonlyRootfs'] or host['Privileged'] or host.get('CapAdd')
            or 'ALL' not in host['CapDrop'] or not any(value.startswith('no-new-privileges') for value in host['SecurityOpt'])
            or host['NanoCpus'] != 1000000000 or host['Memory'] != 1073741824 or host['PidsLimit'] != 128
            or host.get('Devices') or host.get('PortBindings') or host.get('PidMode', '')
            or config['User'] != f'{os.getuid()}:{os.getgid()}' or metadata['Image'] != expected_image):
        raise ValueError('Unsafe Agent container settings')
    if any(value.startswith(('OPENAI_API_KEY=', 'BB_UPSTREAM_API_KEY=', 'TOKROUTER_API_KEY=', 'BB_ISOLATED_MODEL_CONFIG='))
           for value in config['Env']):
        raise ValueError('Trusted host configuration leaked to Agent')
    return {'network_mode': 'none', 'readonly_rootfs': True, 'exact_mount_allowlist_verified': True,
            'supplier_key_not_mounted': True, 'docker_socket_not_mounted': True,
            'cpu_limit': 1, 'memory_mb': 1024, 'pids_limit': 128, 'image_id': expected_image}


def model_policy(model_requests, joint, input_reservation=None):
    # Retain the old host-only argument for callers, but it is not an input cap.
    if input_reservation is not None and (type(input_reservation) is not int or input_reservation <= 0):
        raise ValueError('Legacy input reservation must be a positive integer')
    return Policy(max_requests=model_requests, max_output_tokens=32768, token_budget=None,
                  input_reservation=0, max_body_bytes=16 * 1024 * 1024,
                  timeout_seconds=90 if joint else MODEL_SECONDS,
                  ttl_seconds=1800 if joint else TOKEN_TTL_SECONDS)


def run_agent(*, root, agent, workspace, image, config, audit, entrypoint, build_integration=None,
              trusted_runtime_image=IMAGE_ID, request_limit=None, mock_transport=None, team_id=None,
              input_reservation=None, policy_override=None, production_model_only=False):
    joint = build_integration is not None
    model_requests = None if production_model_only else request_limit if request_limit is not None else (3 if joint else 2)
    if production_model_only and (joint or request_limit is not None):
        raise ValueError('Production model-only access cannot enable build feedback or a hidden request cap')
    if not production_model_only and model_requests not in (1, 2, 3):
        raise ValueError('Unsupported isolated request limit')
    policy = policy_override or model_policy(model_requests, joint, input_reservation)
    if production_model_only:
        policy = replace(policy, chat_only=True, strict_final_schema=False)
    if not isinstance(policy, Policy) or (not production_model_only and policy.max_requests != model_requests):
        raise ValueError('Trusted policy must match the authorized request limit')
    if production_model_only and policy_override is not None and (
            policy.max_requests not in (1, 2, 3) or policy.max_output_tokens > 1024):
        raise ValueError('Paid acceptance must have a separate small bounded policy')
    report = {'schema_version': '0.1', 'mode': config.get('mode'), 'status': 'starting',
              'max_requests': policy.max_requests, 'max_output_tokens': policy.max_output_tokens, 'automatic_retries': 0,
              'ledger': [], 'actual_provider_request_count': 0}
    lock = threading.RLock()
    session, runtime, name = None, None, 'bb-hosted-model-' + secrets.token_hex(6)
    smoke_tag = os.environ.get('BB_SMOKE_RUN_TAG')
    if smoke_tag is not None:
        if not re.fullmatch(r'[a-f0-9]{24}', smoke_tag):
            raise ValueError('Invalid private Smoke task identity')
        name = 'bb-hosted-model-' + smoke_tag
    created = False
    exit_code = 1
    stage = 'model_access_setup'
    started = time.monotonic()
    modern_timeouts = not joint and (policy_override is None or production_model_only)
    report['model_request_timeout_seconds'] = policy.timeout_seconds
    report['agent_runtime_limit_seconds'] = AGENT_SECONDS if modern_timeouts else (1500 if joint else 240)
    report['agent_clock_starts_at_entrypoint'] = modern_timeouts
    def agent_deadline():
        expires = entry_deadline(runtime / 'agent-started.json')
        if expires is None:
            raise ValueError('Agent entrypoint has not started')
        return min(expires, float(os.environ.get('BB_SMOKE_DEADLINE', expires)))
    def save():
        with lock:
            if session:
                report['ledger'] = session.records
                report['actual_provider_request_count'] = session.requests if config['mode'] == 'live' else 0
            write_json(audit, report)
    try:
        if set(config) - {'mode', 'key_file'} or config.get('mode') not in ('mock', 'live'):
            raise ValueError('Unknown model integration configuration')
        if (config['mode'] == 'live') != bool(config.get('key_file')):
            raise ValueError('Live requires explicit key file; mock cannot load secrets')
        if config['mode'] == 'live' and mock_transport is not None:
            raise ValueError('Mock transport cannot replace live access')
        if image != trusted_runtime_image or not entrypoint or entrypoint[0] not in ('python', 'python3'):
            raise ValueError('This self-Agent pilot requires the pinned existing Python runtime')
        if docker(['image', 'inspect', image, '--format', '{{.Id}}']).strip() != trusted_runtime_image:
            raise ValueError('Runtime pin mismatch')
        task = json.loads((workspace / 'input/task.json').read_text())
        session = Session(policy,
                          team_id or ('organizer-joint-smoke-pilot' if joint else 'organizer-hosted-smoke-pilot'),
                          audit.parent.parent.parent.name, str(task['case_id']))
        transport = (NativeTransport('https://vip.tokrouter.ai/api/v1', load_key(config['key_file'])) if config['mode'] == 'live'
                     else mock_transport if mock_transport is not None else build_integration.mock_transport() if joint else HelloMockTransport())
        if production_model_only:
            from bb_gateway.participant import ChatTransport
            transport = ChatTransport(transport)
        report['token_budget'] = session.policy.token_budget
        report['input_reservation'] = session.policy.input_reservation
        report['max_body_bytes'] = session.policy.max_body_bytes
        save()
        with tempfile.TemporaryDirectory(prefix='bb-hosted-model-') as directory:
            runtime = Path(directory)
            runtime.chmod(0o700)
            (runtime / 'token').write_text(session.token)
            (runtime / 'token').chmod(0o400)
            if modern_timeouts:
                session.agent_deadline_provider = agent_deadline
                def begin_agent():
                    with lock:
                        if session.requests:
                            raise ValueError('Agent start cannot reset an existing model session')
                        with (runtime / 'agent-started.json').open('x') as handle:
                            json.dump({'agent_started_monotonic': time.monotonic()}, handle)
                session.begin_agent = begin_agent
            (runtime / 'startup-policy.json').write_text(json.dumps({
                'bridge_timeout_seconds': BRIDGE_SECONDS if modern_timeouts else 95,
                'record_agent_start': modern_timeouts}) + '\n')
            with ExitStack() as stack:
                stack.enter_context(UnixGateway(Gateway(session, transport, audit=lambda row: save()), runtime / 'model.sock'))
                if joint:
                    stack.enter_context(build_integration)
                    build_integration.configure_model_token(session.token)
                launch = launch_args(root, runtime, agent, workspace, entrypoint)
                if production_model_only:
                    launch = ['--log-driver', 'none', *launch]
                if trusted_runtime_image != IMAGE_ID:
                    launch[launch.index(IMAGE_ID)] = trusted_runtime_image
                if joint:
                    launch = build_integration.decorate_launch(launch, trusted_runtime_image)
                docker(['create', '--name', name, *launch])
                created = True
                metadata = json.loads(docker(['inspect', name]))[0]
                checker = lambda value: inspect_configuration(value, root, runtime, agent, workspace, trusted_runtime_image)
                report['docker_config'] = build_integration.inspect(metadata, checker) if joint else checker(metadata)
                report['status'] = 'agent_running'
                save()
                stage = 'agent_execution'
                # stdout/stderr go to the official run's agent.log; no arbitrary command shell.
                process = subprocess.Popen(['docker', 'start', '-a', name],
                    stdout=subprocess.PIPE if production_model_only else None,
                    stderr=subprocess.STDOUT if production_model_only else None)
                log_thread = None
                if production_model_only:
                    log_thread = threading.Thread(target=drain_agent_log,args=(process.stdout,session.token),daemon=True)
                    log_thread.start()
                container_started = time.monotonic()
                try:
                    while process.poll() is None:
                        if modern_timeouts:
                            expires = entry_deadline(runtime / 'agent-started.json')
                            if expires is None:
                                if time.monotonic() - container_started > CHANNEL_SETUP_SECONDS:
                                    raise SmokeTimeout('model_access_setup', CHANNEL_SETUP_SECONDS)
                            elif time.monotonic() >= agent_deadline():
                                raise SmokeTimeout('agent_execution', AGENT_SECONDS)
                        elif time.monotonic() - started > (1500 if joint else 240):
                            raise TimeoutError('Bounded legacy Agent wall time exceeded')
                        total = sum(path.stat().st_size for base in ('work', 'output') for path in (workspace / base).rglob('*')
                                    if path.is_file() and not path.is_symlink())
                        if total > 512 * 1024 * 1024:
                            raise ValueError('Agent workspace quota exceeded')
                        time.sleep(.25)
                    process.wait(timeout=5)
                    exit_code = int(docker(['inspect', '--format', '{{.State.ExitCode}}', name]).strip())
                finally:
                    if process.poll() is None:
                        docker(['rm', '-f', name], timeout=15)
                        created = False
                        report['disposable_container_removed'] = True
                        process.wait(timeout=10)
                    if log_thread:
                        log_thread.join(timeout=10)
                ready = workspace / 'output/model-access-ready.json'
                # Readiness is anchored in the immutable host-side acknowledgement,
                # not an Agent-writable output claim.
                report['ready_before_agent_entrypoint'] = (
                    entry_deadline(runtime / 'agent-started.json') is not None if modern_timeouts
                    else ready.is_file() and json.loads(ready.read_text()).get('before_agent_entrypoint') is True)
                failure = workspace / 'output/model-access-failure.json'
                if failure.is_symlink():
                    raise ValueError('Agent output symlink rejected')
                if failure.is_file():
                    report['channel_diagnostic'] = json.loads(failure.read_text())
                agent_result = workspace / 'output/agent-result.json'
                if agent_result.is_symlink() or (agent_result.exists() and (
                        not agent_result.is_file() or agent_result.stat().st_nlink != 1 or agent_result.stat().st_size > 2*1024*1024)):
                    raise ValueError('Unsafe Agent result artifact')
                if agent_result.is_file():
                    result = json.loads(agent_result.read_text())
                    report['agent_diagnostic'] = {key: result[key] for key in ('status', 'failure_stage', 'error_type', 'model_initialized_before_repair') if key in result}
                trace = retain_sdk_trace(workspace, audit)
                if trace is not None:
                    report['sdk_local_diagnostic'] = trace
                report['status'] = 'succeeded' if exit_code == 0 and report['ready_before_agent_entrypoint'] else 'failed'
                if any(not row['usage_complete'] or row['frozen'] or row['outcome'] != 'completed' for row in session.records):
                    report['status'] = 'model_usage_uncertain'
                    exit_code = 1
    except Exception as exc:
        report.update(status='failed', failure_stage=stage, error_type=type(exc).__name__)
        if isinstance(exc, SmokeTimeout):
            report.update(timeout_phase=exc.phase, timeout_seconds=exc.seconds,
                ready_before_agent_entrypoint=exc.phase == 'agent_execution')
            print('[Smoke timeout] ' + exc.phase + ' exceeded its time limit.', flush=True)
        else:
            print('Isolated model-enabled Agent execution failed.', flush=True)
        exit_code = 1
    finally:
        if joint:
            try:
                build_integration.close()
                report['build_access'] = build_integration.report()
            except Exception as exc:
                report['build_cleanup_error_type'] = type(exc).__name__
                exit_code = 1
        if session:
            session.revoke()
            report['task_credential_revoked'] = session.revoked
        if created:
            try:
                docker(['rm', '-f', name], timeout=15)
                report['disposable_container_removed'] = True
            except Exception:
                report['disposable_container_removed'] = False
                exit_code = 1
        report['model_runtime_removed'] = runtime is not None and not runtime.exists()
        report['elapsed_seconds'] = round(time.monotonic() - started, 3)
        save()
    return exit_code


def main():
    parser = argparse.ArgumentParser()
    for name in ('agent', 'workspace', 'config', 'audit'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--image', required=True)
    parser.add_argument('entrypoint', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    entrypoint = args.entrypoint[1:] if args.entrypoint[:1] == ['--'] else args.entrypoint
    # Do not allow this prototype to write audits or use configurations in production.
    for path in (args.agent, args.workspace, args.config, args.audit.parent):
        if not path.resolve().is_relative_to(root / 'hosted-smoke-runs'):
            raise SystemExit('Isolated Hosted Smoke paths required')
    config = json.loads(args.config.read_text())
    return run_agent(root=root, agent=args.agent.resolve(), workspace=args.workspace.resolve(), image=args.image,
                     config=config, audit=args.audit, entrypoint=entrypoint)


if __name__ == '__main__':
    raise SystemExit(main())
