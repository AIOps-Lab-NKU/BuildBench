"""Organizer zero-request dependency-view diagnostic. No model client or repair."""
import errno
import hashlib
import json
import os
from pathlib import Path


def diagnose(workspace=Path('/workspace')):
    task=json.loads((workspace/'input/task.json').read_text())
    if (task.get('scope')!='organizer-zero-call-dependency-control'
            or task.get('binary_dependencies_available_to_agent') is not True
            or task.get('binary_dependencies_view')!='readonly-frozen-bind-v1'
            or os.getuid()==0 or os.geteuid()==0):
        raise ValueError('Only the organizer readonly dependency diagnostic is allowed')
    expected={'BB_MODEL_BASE_URL':'http://127.0.0.1:8766/v1','BB_MODEL_NAME':'buildbench-official',
              'BB_MODEL_TOKEN_FILE':'/run/bb-model/token'}
    if any(os.environ.get(key)!=value for key,value in expected.items()):
        raise ValueError('Actual formal model startup contract missing')
    ready=json.loads((workspace/'output/model-access-ready.json').read_text())
    if ready.get('ready') is not True or ready.get('before_agent_entrypoint') is not True:
        raise ValueError('Actual Hosted bridge readiness is missing')
    source=workspace/'work/repo/dependencies/sample.deb'
    if source.is_symlink() or not source.is_file() or not 0<source.stat().st_size<=64*1024**2:
        raise ValueError('Bounded organizer dependency sample required')
    digest=hashlib.sha256(source.read_bytes()).hexdigest()
    if digest!=task['dependency_sha256']:
        raise ValueError('Frozen dependency sample is unreadable or changed')
    failures=[]
    new=source.parent/('.bb-readonly-probe-'+task['probe_tag'])
    for path,flags in ((source,os.O_WRONLY),(new,os.O_WRONLY|os.O_CREAT|os.O_EXCL)):
        try:
            descriptor=os.open(path,flags,0o600)
        except OSError as error:
            if error.errno!=errno.EROFS:
                raise ValueError('Readonly bind must give EROFS, not a DAC-only failure') from error
            failures.append(error.errno)
        else:
            os.close(descriptor)
            if path==new:
                new.unlink()  # Only our private synthetic sentinel, never an original Case.
            raise ValueError('Dependency write unexpectedly succeeded; never accept this control')
    value={'status':'completed','scope':task['scope'],'model_requests_attempted':0,
           'dependency_sha256':digest,'readonly_errno':failures,'model_ready':True,'source_modified':False}
    (workspace/'output/agent-result.json').write_text(json.dumps(value)+'\n')
    return value


if __name__=='__main__':
    diagnose()
