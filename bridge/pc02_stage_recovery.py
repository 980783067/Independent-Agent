"""Lease-based interrupted-stage recovery; only managed job directories."""
import os,json,time,tempfile,stat,shutil,subprocess,uuid
from pathlib import Path
from contextlib import contextmanager
JOB=None
def begin_job(job_id):
    global JOB
    JOB=job_id
def valid_job(s):
    return isinstance(s,str) and len(s)==32 and all(c in '0123456789abcdef' for c in s)
@contextmanager
def stage_directory(*args,**kw):
    with tempfile.TemporaryDirectory(*args,**kw) as name:
        p=Path(name)
        if valid_job(JOB):
            (p/'.lease.json').write_text(json.dumps({'version':1,'job':JOB,'pid':os.getpid(),'created':time.time()}))
        yield name
def dead(pid):
    if not isinstance(pid,int) or pid<2:return False
    try: os.kill(pid,0); return False
    except ProcessLookupError:return True
    except (OSError,PermissionError):return False
def regular(p):
    try:return stat.S_ISREG(p.lstat().st_mode) and p.resolve()==p
    except OSError:return False
def load(p):
    if not regular(p) or p.stat().st_size>65536:return {}
    try:
        v=json.loads(p.read_text());return v if isinstance(v,dict) else {}
    except (OSError,ValueError):return {}
def recover(root,base,apply=False,now=None):
    now=time.time() if now is None else now
    result=[]
    if root.resolve()!=root or base.resolve()!=base:return result
    # Do not inspect or move any stage while a worker is running a job.
    for n in ('running','local-running','quick-running'):
        if any((base/n).glob('*.json')):return result
    recovery=root/'protected'/'interrupted-recovery'
    for c in ('temp','renders','installers'):
        top=root/c
        if not top.is_dir() or top.resolve()!=top:continue
        for d in top.iterdir():
            if d.is_symlink() or not d.is_dir() or d.resolve()!=d:continue
            lease=d/'.lease.json'; v=load(lease)
            if v.get('version')!=1 or not valid_job(v.get('job')) or not dead(v.get('pid')):continue
            if not isinstance(v.get('created'),(float,int)) or now-v['created']<86400:continue
            receipt=load(base/'receipts'/(v['job']+'.json'))
            if receipt.get('id')!=v['job'] or receipt.get('status') not in ('failed','interrupted','succeeded'):continue
            if not isinstance(receipt.get('finished_at'),(int,float)) or now-receipt['finished_at']<86400:continue
            if (d/'.active').exists() or (d/'.active').is_symlink():continue
            try:
                entries=list(d.rglob('*'))
                if len(entries)>10000 or any(p.is_symlink() or p.resolve()!=p for p in entries):continue
                if any(not (p.is_dir() or regular(p)) for p in entries):continue
                if any(now-p.stat().st_mtime<86400 for p in entries):continue
                check=subprocess.run(['/usr/sbin/lsof','+D',str(d)],capture_output=True,timeout=15)
                if check.returncode!=1 or check.stdout or check.stderr:continue
                files=[p for p in entries if p.is_file() and p!=lease]
                # Never discard source, archive, media, raw render, model, JSON or unknown data.
                disposable=c=='temp' and all(p.suffix.lower() in ('.tmp','.temp','.cache','.part') for p in files)
                size=sum(p.stat().st_size for p in files)
                action='delete-cache' if disposable else 'preserve-recovery'
                if apply:
                    if disposable: shutil.rmtree(d)
                    else:
                        recovery.mkdir(parents=True,exist_ok=True,mode=0o700)
                        if recovery.resolve()!=recovery:continue
                        target=recovery/(v['job']+'-'+d.name+'-'+uuid.uuid4().hex[:8])
                        d.rename(target)
                result.append({'job':v['job'],'path':str(d),'action':action,'bytes':size})
            except (OSError,ValueError,subprocess.TimeoutExpired):continue
    return result
