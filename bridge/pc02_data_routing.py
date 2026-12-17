#!/usr/bin/python3
"""Scoped data routing for existing PC-02 job engine; no control-plane changes."""
import os, json, time, tempfile, hashlib, shutil, plistlib, uuid
from pathlib import Path
from contextlib import contextmanager
ROOT=Path.home()/'Library/Application Support/Independent Agent Data'
CATEGORIES=('temp','test-screenshots','renders','installers','logs','protected','reports')
def category(name):
    if name not in CATEGORIES: raise ValueError('unknown data category')
    ROOT.mkdir(parents=True,exist_ok=True,mode=0o700)
    d=ROOT/name; d.mkdir(exist_ok=True,mode=0o700)
    if ROOT.resolve()!=ROOT or d.resolve()!=d: raise ValueError('unsafe data directory')
    return d
def sha(p):
    h=hashlib.sha256()
    with p.open('rb') as s:
        for b in iter(lambda:s.read(1048576),b''): h.update(b)
    return h.hexdigest()
def atomic_json(p,data):
    with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=p.parent,delete=False) as f:
        json.dump(data,f,ensure_ascii=False,indent=2); q=Path(f.name)
    os.replace(q,p)
def temp_root():
    return category('temp')
def install_stage_root():
    return category('installers')
def record_install(plan, staging, result, checksum):
    """Staged archives are retained until independent launch acceptance.
    User inbox originals remain at their original path."""
    try:
        if not isinstance(result,dict): return
        p=Path(staging)/plan['filename']
        if p.is_symlink() or not p.is_file() or p.suffix.lower() not in ('.zip','.dmg','.pkg'): return
        d=category('installers')/('pending-'+uuid.uuid4().hex)
        d.mkdir(mode=0o700)
        marker=d/'.active'; marker.touch()
        try:
            info={'status':'pending-launch-acceptance','archive':p.name,'sha256':checksum,'created':time.time(),'method':result.get('method'),'installed_path':result.get('path')}
            dest=d/p.name
            os.replace(p,dest)
            atomic_json(d/'pending.json',info)
            result['data_install_record']=str(d/'pending.json')
        finally: marker.unlink(missing_ok=True)
    except (OSError,ValueError,KeyError) as e:
        result['data_routing_warning']=str(e)
def record_job(job_id,request,receipt):
    """Minimal metadata only, never payloads, prompts or secrets."""
    try:
        if not job_id or any(c not in '0123456789abcdef-' for c in job_id): return
        p=category('logs')/(job_id+'.log')
        atomic_json(p,{'id':job_id,'operation':request.get('operation'),'kind':(request.get('plan') or {}).get('kind') if isinstance(request.get('plan'),dict) else None,'status':receipt.get('status'),'finished_at':receipt.get('finished_at')})
    except (OSError,ValueError,TypeError): pass
def test_screenshot_path(filename):
    p=Path(filename)
    if p.name!=filename or p.suffix.lower() not in ('.png','.jpg','.jpeg','.webp'): raise ValueError('invalid screenshot filename')
    return category('test-screenshots')/filename
def accept_install(record,observed_pid):
    """Verify a running installed app executable against the pending record.
    Do not launch apps or grant permissions."""
    import subprocess
    d=Path(record).parent
    if d.parent!=category('installers') or d.resolve()!=d or (d/'.active').exists(): raise ValueError('unsafe or active record')
    p=d/'pending.json'
    if p.is_symlink(): raise ValueError('unsafe pending record')
    r=json.loads(p.read_text())
    if r.get('status')!='pending-launch-acceptance' or not r.get('installed_path'): raise ValueError('no app acceptance target')
    app=Path(r['installed_path'])
    if app.suffix!='.app' or app.parent not in (Path('/Applications'),Path.home()/'Applications') or app.resolve()!=app: raise ValueError('invalid installed app')
    with (app/'Contents/Info.plist').open('rb') as f: name=plistlib.load(f)['CFBundleExecutable']
    if Path(name).name!=name: raise ValueError('invalid executable')
    binary=app/'Contents/MacOS'/name
    actual=subprocess.check_output(['/bin/ps','-p',str(int(observed_pid)),'-o','comm='],text=True).strip()
    if actual!=str(binary) or not os.access(binary,os.X_OK): raise ValueError('installed app not observed running')
    archive=d/r['archive']
    if archive.parent!=d or archive.is_symlink() or sha(archive)!=r['sha256']: raise ValueError('archive hash mismatch')
    atomic_json(d/'verified.json',{'status':'verified','archive':archive.name,'sha256':r['sha256'],'installed_executable':str(binary),'installed_sha256':sha(binary)})
    return str(d/'verified.json')

def capture_app_screenshot(filename,bundle_id):
    import re,subprocess
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*',bundle_id):
        raise ValueError('use exact bundle ID')
    dest=test_screenshot_path(filename)
    if dest.suffix.lower()!='.png' or dest.exists() or dest.is_symlink():
        raise ValueError('requires new PNG path')
    exe=Path.home()/'Library/Application Support/Independent Agent V1/workspace/visual-tools-1215/peek-staging/peekaboo-macos-arm64/peekaboo'
    listing=json.loads(subprocess.check_output([str(exe),'app','list','--json'],text=True,timeout=15))
    if listing.get('success') is not True: raise RuntimeError('app discovery failed')
    matches=[a for a in listing['data']['apps'] if a.get('bundle_id')==bundle_id]
    if len(matches)!=1: raise RuntimeError('app not uniquely identified')
    a=matches[0]; expected_pid=str(a['pid']); expected_start=str(a['process_start_identity_decimal'])
    with tempfile.TemporaryDirectory(dir=dest.parent,prefix='capture-') as tmp:
        out=Path(tmp)/'capture.png'
        r=subprocess.run([str(exe),'see','--no-elements','--app',bundle_id,'--mode','window','--format','png','--path',str(out),'--timeout','10s'],capture_output=True,text=True,timeout=20,check=True)
        m=re.search(r'Target receipt: pid=(\d+) process_start_identity=(\d+) window_id=(\d+)',r.stdout)
        if not m or m.group(1)!=expected_pid or m.group(2)!=expected_start or int(m.group(3))<=0:
            raise RuntimeError('target receipt mismatch')
        if out.is_symlink() or not out.is_file(): raise RuntimeError('missing screenshot')
        with out.open('rb') as f:
            if f.read(8)!=b'\x89PNG\r\n\x1a\n': raise RuntimeError('invalid PNG')
        os.link(out,dest)
        return {'file':str(dest),'bundle_id':bundle_id,'pid':int(expected_pid),'window_id':int(m.group(3)),'sha256':sha(dest)}

if __name__=='__main__':
    import argparse,subprocess
    parser=argparse.ArgumentParser()
    sp=parser.add_subparsers(dest='action',required=True)
    sc=sp.add_parser('screenshot'); sc.add_argument('filename'); sc.add_argument('--bundle-id',required=True)
    ac=sp.add_parser('accept-install'); ac.add_argument('record'); ac.add_argument('pid',type=int)
    args=parser.parse_args()
    if args.action=='screenshot':
        print(json.dumps(capture_app_screenshot(args.filename,args.bundle_id),ensure_ascii=False))
    else: print(accept_install(args.record,args.pid))
