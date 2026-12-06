"""Trusted in-container loopback bridge startup; contains no supplier configuration."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request


def model_environment():
    return {'BB_MODEL_BASE_URL': 'http://127.0.0.1:8766/v1',
            'BB_MODEL_NAME': 'buildbench-official', 'BB_MODEL_TOKEN_FILE': '/run/bb-model/token'}


def acknowledge_start(opener, base_url, token):
    request = urllib.request.Request(base_url + '/agent-start',
        headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
        data=b'{}', method='POST')
    with opener.open(request, timeout=3) as response:
        if response.status != 200:
            raise ValueError('Agent start acknowledgement failed')


def main():
    entrypoint = sys.argv[1:]
    ready_file = Path('/workspace/output/model-access-ready.json')
    failure_file = Path('/workspace/output/model-access-failure.json')
    bridge = None
    try:
        if not entrypoint:
            raise ValueError('Missing original Agent entrypoint')
        config = model_environment()
        token = Path(config['BB_MODEL_TOKEN_FILE']).read_text().strip()
        startup_policy = json.loads(Path('/run/bb-model/startup-policy.json').read_text())
        bridge_timeout = startup_policy['bridge_timeout_seconds']
        if bridge_timeout not in (95, 610):
            raise ValueError('Invalid trusted bridge timeout')
        bridge = subprocess.Popen([sys.executable, '/opt/bb/model_bridge.py', '--socket', '/run/bb-model/model.sock',
                                   '--port', '8766', '--timeout', str(bridge_timeout), '--body-limit', '16777216'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for attempt in range(30):
            if bridge.poll() is not None:
                raise RuntimeError('Bridge exited before ready')
            try:
                request = urllib.request.Request(config['BB_MODEL_BASE_URL'] + '/models',
                          headers={'Authorization': 'Bearer ' + token})
                with opener.open(request, timeout=1) as response:
                    listing = json.load(response)
                if listing['data'][0]['id'] != config['BB_MODEL_NAME']:
                    raise ValueError('Wrong model alias')
                break
            except urllib.error.URLError:
                time.sleep(.1)  # Local readiness only; no generation or provider retries.
        else:
            raise RuntimeError('Model bridge readiness failed')
        ready_file.write_text(json.dumps({'ready': True, 'before_agent_entrypoint': True,
                                         'configuration_names': sorted(config)}) + '\n')
        environment = os.environ.copy()
        environment.update(config)
        command = ([sys.executable, '/opt/bb/sdk_trace.py', *entrypoint]
                   if environment.get('BB_ISOLATED_SDK_DIAGNOSTICS') == '1' else entrypoint)
        if startup_policy['record_agent_start']:
            # One authenticated acknowledgement starts a host-owned immutable clock.
            # A repeated acknowledgement cannot extend the deadline.
            acknowledge_start(opener, config['BB_MODEL_BASE_URL'], token)
        return subprocess.call(command, env=environment, shell=False)
    except Exception as exc:
        failure_file.write_text(json.dumps({'stage': 'model_access_setup', 'error_type': type(exc).__name__}) + '\n')
        print('Controlled model channel startup failed.', file=sys.stderr)
        return 1
    finally:
        if bridge:
            bridge.terminate()
            try:
                bridge.wait(timeout=3)
            except subprocess.TimeoutExpired:
                bridge.kill()
                bridge.wait(timeout=3)


if __name__ == '__main__':
    raise SystemExit(main())
