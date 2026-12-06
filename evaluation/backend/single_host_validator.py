"""Explicit single-host constrained-container Validator; never a VM claim.

No Docker socket, no privileged mode, no network or arbitrary host mounts.
SYS_ADMIN is limited by the named AppArmor mount policy. This still shares
the kernel with the server; code acceptance is not a universal safety proof.
"""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import threading
import time

PROFILE='buildbench-build-20261020-v2'
CAPS=('CHOWN','DAC_OVERRIDE','FOWNER','FSETID','KILL','SETGID','SETUID','SETPCAP','SETFCAP','SYS_CHROOT','SYS_ADMIN','MKNOD')

# Runs after the trusted Validator CLI. Walk by directory descriptors, never
# following Case-created links, to return only bounded ordinary result files
# to the host's task owner. No recursive host-side sudo/chown is required.
EXPORT_SCRIPT=r'''
import json,os,stat,subprocess,sys
uid,gid,limit=int(sys.argv[1]),int(sys.argv[2]),int(sys.argv[3])
result=subprocess.run(['/opt/docker-validator/bin/build-case',*sys.argv[4:]],check=False)
total=0
count=0
def export(fd,depth=0):
 global total,count
 if depth>40:raise ValueError('Result depth limit')
 for name in os.listdir(fd):
  count+=1
  if count>100000:raise ValueError('Result entry limit')
  info=os.stat(name,dir_fd=fd,follow_symlinks=False)
  directory=stat.S_ISDIR(info.st_mode)
  if not directory and not stat.S_ISREG(info.st_mode):raise ValueError('Unsafe result entry')
  flags=os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK
  if directory:flags|=os.O_DIRECTORY
  child=os.open(name,flags,dir_fd=fd)
  try:
   actual=os.fstat(child)
   if (actual.st_dev,actual.st_ino)!=(info.st_dev,info.st_ino):raise ValueError('Result changed')
   if directory:export(child,depth+1)
   else:
    if actual.st_nlink!=1:raise ValueError('Linked result file')
    total+=actual.st_size
    if total>limit:raise ValueError('Result size limit')
   os.fchown(child,uid,gid)
   os.fchmod(child,0o700 if directory else 0o600)
  finally:os.close(child)
parent=os.open('/result',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
try:
 try:root=os.open('output',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=parent)
 except FileNotFoundError:root=None
 if root is not None:
  try:export(root);os.fchown(root,uid,gid);os.fchmod(root,0o700)
  finally:os.close(root)
finally:os.close(parent)
raise SystemExit(result.returncode)
'''


def write_json(path,value):
    temporary=path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(value,indent=2)+'\n',encoding='utf-8');temporary.chmod(0o600);temporary.replace(path)


def physical(path,directory=True):
    path=Path(path)
    if (not path.is_absolute() or path.is_symlink() or any(p.is_symlink() for p in path.parents)
            or (not path.is_dir() if directory else not path.is_file())):
        raise ValueError('Physical absolute task path required')
    if any(c in str(path) for c in (':',',','\n','\r')):raise ValueError('Unsafe bind-mount path')
    return path.resolve()


@dataclass(frozen=True)
class SandboxConfig:
    image:str
    timeout_seconds:int=3900
    memory_bytes:int=12*1024**3
    scratch_bytes:int=8*1024**3
    cpus:int=2
    pids:int=512
    output_bytes:int=1024**3

    def validate(self):
        if not re.fullmatch(r'sha256:[a-f0-9]{64}',self.image):raise ValueError('Pinned local Validator image required')
        for key in ('timeout_seconds','memory_bytes','scratch_bytes','cpus','pids','output_bytes'):
            if type(getattr(self,key)) is not int or getattr(self,key)<=0:raise ValueError('Explicit positive resource limits required')
        if self.memory_bytes>32*1024**3 or self.scratch_bytes>self.memory_bytes or self.cpus>8 or self.pids>2048:
            raise ValueError('Single-host prototype resource bounds exceeded')


class SandboxValidator:
    def __init__(self,config:SandboxConfig):config.validate();self.config=config
    def docker(self,args,timeout=30):
        result=subprocess.run(['docker',*args],capture_output=True,text=True,timeout=timeout,check=False,shell=False)
        if result.returncode:raise RuntimeError('Scoped Docker operation failed: '+str(args[0]))
        return result.stdout
    def command(self,name,case_root,task_root,patch):
        c=self.config
        command=['create','--name',name,'--log-driver','none','--pull','never','--network','none','--read-only',
            '--cap-drop','ALL','--security-opt','no-new-privileges','--security-opt','apparmor='+PROFILE,
            '--cpus',str(c.cpus),'--memory',str(c.memory_bytes),'--memory-swap',str(c.memory_bytes),
            '--pids-limit',str(c.pids),'--ulimit','nofile=2048:2048','--user','0:0',
            '--tmpfs',f'/tmp:rw,exec,dev,nosuid,size={c.scratch_bytes}',
            '-e','HOME=/tmp','-e','TMPDIR=/tmp','-e','PYTHONDONTWRITEBYTECODE=1',
            '-e','BUILD_CASE_ISOLATED_WORKER=1','-e','BUILD_CASE_VM_TYPE=chroot',
            '--mount',f'type=bind,source={case_root},target=/case,readonly',
            '--mount',f'type=bind,source={task_root},target=/result']
        for capability in CAPS:command+=['--cap-add',capability]
        if patch:command+=['--mount',f'type=bind,source={patch},target=/repair.diff,readonly']
        command+=['--entrypoint','python3',c.image,'-c',EXPORT_SCRIPT,str(os.getuid()),str(os.getgid()),
                  str(c.output_bytes),'--input','/case','--output','/result/output']
        if patch:command+=['--patch','/repair.diff']
        return command
    def inspect(self,metadata,case_root,task_root,patch):
        host,config=metadata['HostConfig'],metadata['Config'];c=self.config
        expected={'/case':(str(case_root),False),'/result':(str(task_root),True)}
        if patch:expected['/repair.diff']=(str(patch),False)
        actual={m['Destination']:(m['Source'],m['RW']) for m in metadata['Mounts'] if m['Type']=='bind'}
        capset={cap.removeprefix('CAP_') for cap in host.get('CapAdd',[])}
        if (actual!=expected or any(m['Type'] not in ('bind','tmpfs') for m in metadata['Mounts'])
                or host['NetworkMode']!='none' or host['Privileged'] or not host['ReadonlyRootfs']
                or capset!=set(CAPS) or 'ALL' not in host['CapDrop']
                or not any(s.startswith('no-new-privileges') for s in host['SecurityOpt'])
                or metadata.get('AppArmorProfile')!=PROFILE or metadata['Image']!=c.image
                or config['User']!='0:0' or host.get('Devices') or host.get('DeviceCgroupRules')
                or host.get('PortBindings') or host.get('PidMode') or host.get('IpcMode')=='host'
                or set(host.get('Tmpfs',{}))!={'/tmp'}
                or host['Tmpfs']['/tmp']!=f'rw,exec,dev,nosuid,size={c.scratch_bytes}'
                or host['MemorySwap']!=c.memory_bytes or host['Memory']!=c.memory_bytes or host['PidsLimit']!=c.pids
                or host['NanoCpus']!=c.cpus*1000000000):
            raise ValueError('Constrained Validator container policy mismatch')
        return {'isolation':'limited-capability-docker-shared-kernel','network':'none','privileged':False,
            'docker_socket_mounted':False,'exact_mounts_verified':True,'apparmor':PROFILE,
            'capabilities':list(CAPS),'memory_bytes':c.memory_bytes,'scratch_bytes':c.scratch_bytes,
            'cpus':c.cpus,'pids':c.pids,'image':c.image}
    def validate(self,case_dir,patch_path,output_dir):
        c=self.config;started=time.monotonic();case=physical(case_dir)
        patch=physical(patch_path,False) if patch_path else None
        parent=physical(output_dir.parent)
        if output_dir.exists():raise ValueError('Validator output must be fresh')
        # Only a fresh task-specific directory, never its siblings, is writable.
        task=parent/(output_dir.name+'-sandbox')
        task.mkdir(mode=0o755);task=physical(task)
        name='bb-single-build-'+secrets.token_hex(12)
        audit={'name':name,'status':'starting','container_removed':False,'automatic_retries':0}
        boundary=parent/(output_dir.name+'.boundary.json');console=parent/(output_dir.name+'.console.log')
        process=None;thread=None;code=None;reason=None;truncated=threading.Event()
        def drain(pipe,log):
            total=0
            try:
                while True:
                    chunk=pipe.read(65536)
                    if not chunk:break
                    room=max(0,32*1024**2-total)
                    if room:log.write(chunk[:room]);log.flush();total+=min(room,len(chunk))
                    if len(chunk)>room:truncated.set()
            finally:pipe.close()
        try:
            self.docker(self.command(name,case,task,patch))
            audit.update(self.inspect(json.loads(self.docker(['inspect',name]))[0],case,task,patch))
            audit['status']='running';write_json(boundary,audit)
            with console.open('xb') as log:
                process=subprocess.Popen(['docker','start','-a',name],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,shell=False)
                thread=threading.Thread(target=drain,args=(process.stdout,log),daemon=True);thread.start()
                while process.poll() is None:
                    if time.monotonic()-started>c.timeout_seconds:reason='validator_timeout';break
                    if truncated.is_set():reason='validator_log_limit';break
                    total=0
                    for index,p in enumerate(task.rglob('*')):
                        if index>=100000:reason='validator_output_entry_limit';break
                        try:
                            info = p.lstat()
                        except FileNotFoundError:
                            # The running build can atomically replace a temporary output.
                            continue
                        if stat.S_ISREG(info.st_mode):
                            total += info.st_size
                    if reason:break
                    if total>c.output_bytes:reason='validator_output_limit';break
                    time.sleep(.5)
                if reason:self.docker(['rm','-f',name],timeout=20)
                process.wait(timeout=20);thread.join(timeout=10)
                if thread.is_alive():raise RuntimeError('Validator log stream did not stop')
            if not reason:
                state=json.loads(self.docker(['inspect','--format','{{json .State}}',name]))
                if state.get('Running') is not False:raise RuntimeError('Validator still running')
                code=state['ExitCode'];audit['exit_code']=code
                if state.get('OOMKilled'):reason='validator_memory_limit'
            output=task/'output'
            if output.is_symlink() or (output.exists() and not output.is_dir()):
                raise ValueError('Unsafe Validator output root')
            result=output/'build-result.json'
            if reason:
                payload={'status':'timeout' if reason=='validator_timeout' else 'infrastructure_error','message':reason,
                    'timed_out':reason=='validator_timeout','duration_seconds':int(time.monotonic()-started)}
            elif result.is_symlink() or not result.is_file() or result.stat().st_size>1024**2:
                payload={'status':'infrastructure_error','message':'Constrained Validator did not produce a bounded build-result.json',
                    'duration_seconds':int(time.monotonic()-started)}
            else:payload=json.loads(result.read_text())
            # Reject untrusted filesystem entries before exposing results to the runner.
            if output.exists():
                for entry in output.rglob('*'):
                    mode=entry.lstat().st_mode
                    if stat.S_ISLNK(mode) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                        raise ValueError('Unsafe Validator output entry')
                output.rename(output_dir)
            else:output_dir.mkdir(mode=0o755)
            audit['status']=str(payload['status'])
            return payload
        except Exception as exc:
            audit.update(status='infrastructure_error',error_type=type(exc).__name__)
            return {'status':'infrastructure_error','message':'Constrained Validator failed: '+type(exc).__name__,
                'duration_seconds':int(time.monotonic()-started)}
        finally:
            try:
                if process and process.poll() is None:self.docker(['rm','-f',name],timeout=20);process.wait(timeout=10)
                listed=self.docker(['ps','-aq','--filter','name=^/'+name+'$']).strip()
                if listed:self.docker(['rm','-f',name],timeout=20)
                audit['container_removed']=True
            except Exception:audit['container_removed']=False
            if thread:thread.join(timeout=2)
            audit['elapsed_seconds']=round(time.monotonic()-started,2);write_json(boundary,audit)
            if not audit['container_removed']:raise RuntimeError('Validator cleanup could not be confirmed')
