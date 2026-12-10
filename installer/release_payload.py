"""Offline release construction. No global installs, link farms, ambient resolution or mutable current symlink."""
import hashlib
import email.parser
import tempfile
import zipfile
import json
import os
import platform
import re
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRODUCT = 'classic'
BASE = Path('/opt') / ('kam-'+PRODUCT+'-private')
LOCKS = ROOT/'installer/release-lock'
ENV = {'PATH':'/usr/bin:/bin','HOME':'/nonexistent','LC_ALL':'C','PIP_CONFIG_FILE':'/dev/null','GIT_CONFIG_NOSYSTEM':'1','GIT_OPTIONAL_LOCKS':'0','GIT_CONFIG_GLOBAL':'/dev/null','GIT_ALLOW_PROTOCOL':'file','PYTHONDONTWRITEBYTECODE':'1'}


def need(ok, msg):
    if not ok: raise ValueError(msg)


def trusted(p):
    p=Path(p)
    need(p.is_absolute() and p==p.resolve(strict=True),'unsafe path')
    for a in [p,*p.parents]:
        st=a.lstat()
        need(st.st_uid==0 and not st.st_mode & 0o022,'non-admin-controlled path')
    return p


def hashfile(p):
    with p.open('rb') as f: return hashlib.file_digest(f,'sha256').hexdigest()


def run(*args, env=None):
    return subprocess.run(args,check=True,env=ENV | (env or {}),cwd='/',stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,text=True).stdout.strip()


def syncdir(p):
    fd=os.open(p,os.O_DIRECTORY); os.fsync(fd); os.close(fd)


def write(p, value):
    import tempfile
    with tempfile.NamedTemporaryFile('w',dir=p.parent,delete=False) as f:
        json.dump(value,f,sort_keys=True); f.flush(); os.fsync(f.fileno())
    os.replace(f.name,p); syncdir(p.parent)


def pins(p):
    rows={}
    for line in p.read_text().splitlines():
        if not line or line.startswith('#'): continue
        m=re.fullmatch(r'([A-Za-z0-9_.-]+)==([A-Za-z0-9.+!-]+) --hash=sha256:([0-9a-f]{64})',line)
        need(m,'lock is not a single-target exact hash lock')
        if m is None:raise ValueError('invalid lock')
        n,v,h=m.groups(); n=re.sub('[-_.]+','-',n.lower()); need(n not in rows,'duplicate distribution'); rows[n]=(v,h)
    need(rows,'empty lock'); return rows


def revision(rev):
    need(isinstance(rev,str) and re.fullmatch('[0-9a-f]{40}',rev),'full lowercase commit required'); return rev


def bound(path,rev):
    trusted(path)
    need(run('/usr/bin/git','-C',path,'rev-parse','HEAD')==revision(rev),'wrong product revision')
    need(not run('/usr/bin/git','-C',path,'status','--porcelain','--untracked-files=all','--ignored'),'checkout drift')


def wheels(directory, rows):
    trusted(directory); observed={}
    for f in directory.iterdir():
        trusted(f); need(f.is_file() and re.fullmatch(r'[\w.+-]+\.whl',f.name),'foreign wheelhouse entry')
        parts=f.name[:-4].split('-');need(len(parts) in (5,6),'wheel filename invalid');n=re.sub('[-_.]+','-',parts[0].lower());need(n not in observed,'duplicate wheel');observed[n]=(parts[1],hashfile(f))
    need(rows==observed,'wheelhouse membership/version/hash mismatch')
    for f in directory.iterdir():
        with zipfile.ZipFile(f) as z:
            ns=z.namelist();need(len(ns)==len(set(ns)) and all(not Path(n).is_absolute() and '..' not in Path(n).parts for n in ns),'unsafe wheel namespace');meta,=[n for n in ns if n.count('/')==1 and n.endswith('.dist-info/METADATA')];m=email.parser.BytesParser().parsebytes(z.read(meta));need(not any('@' in r or '://' in r for r in m.get_all('Requires-Dist',[])),'direct dependency URL forbidden')


def inventory(root):
    rows={}
    for p in sorted(root.rglob('*')):
        rel=p.relative_to(root).as_posix()
        if rel.startswith('source/.git/') or rel in ('source/.git','seal.json'): continue
        s=p.lstat(); mode=stat.S_IMODE(s.st_mode);need(s.st_uid==0 and not mode & 0o022 or stat.S_ISLNK(s.st_mode),'release ownership/mode drift')
        if stat.S_ISLNK(s.st_mode):
            need(p.resolve(strict=True).is_relative_to(root),'external release link');v='link:'+os.readlink(p)
        elif stat.S_ISDIR(s.st_mode): v='dir'
        elif stat.S_ISREG(s.st_mode): v=hashfile(p)
        else: raise ValueError('special release object')
        rows[rel]=[mode,v]
    return rows


def attest(dest):
    trusted(dest); trusted(dest/'seal.json'); bound(dest/'source',dest.name)
    need(inventory(dest)==json.loads((dest/'seal.json').read_text()),'release content/permissions drift')


def stage(rev,house):
    revision(rev); bound(ROOT,rev); trusted(house)
    need(sys.version_info[:2]==(3,11) and platform.machine()=='x86_64' and sys.platform=='linux','unsupported runtime')
    prod=pins(LOCKS/'product.lock'); worker=pins(LOCKS/'worker.lock'); origin=json.loads((ROOT/'installer/tradecore-origin.json').read_text()); core=pins(ROOT/'installer/tradecore-pilot.lock')
    need(core=={'tradecore':('0.1.0a5',origin['wheel_sha256'])} and prod.get('tradecore')==core['tradecore'],'missing A pin')
    for n,v in {'pynacl':'1.6.2','pysui-fastcrypto':'0.7.7','lighter-sdk':'1.1.9','urllib3':'2.7.0','web3':'7.16.0','hyperliquid-python-sdk':'0.24.0'}.items():need(prod.get(n,('',))[0]==v,'protected product pin mismatch: '+n)
    need('apexomni' not in prod and worker.get('web3',('',))[0]=='6.0.0' and len(worker)==74,'worker isolation/closure mismatch')
    from release_provision import inspect_house
    bootstrap=inspect_house(house)
    for n,r in [('product',prod),('worker',worker)]:wheels(house/n,r)
    parent=BASE/'releases'; parent.mkdir(mode=0o700,exist_ok=True); trusted(parent); dest=parent/rev
    if dest.exists():
        from release_gateway import verify_archive
        verify_archive(house,LOCKS/'gateway.json');attest(dest);return dest
    dest.mkdir(mode=0o700);syncdir(parent)  # prefix is permanent (venv scripts bind it); no units can select an unsealed tree
    from release_gateway import stage_gateway
    stage_gateway(house,dest,LOCKS/'gateway.json')
    src=dest/'source';run('/usr/bin/git','clone','--quiet','--no-local','--no-checkout','--',ROOT,src);run('/usr/bin/git','-C',src,'checkout','--quiet','--detach',rev);run('/usr/bin/git','-C',src,'remote','remove','origin');bound(src,rev)
    need(hashfile(bootstrap)=='ba0d021a166865d2265246961bec0152ff124de910c5cc39f1156ce3fa7c69dc','bootstrap pip hash mismatch')
    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        with zipfile.ZipFile(bootstrap) as z:z.extractall(tmp)  # exact reviewed wheel, not user-selected archive
        for n in ('product','worker'):
            target=dest/n;run(sys.executable,'-IB','-m','venv','--copies','--without-pip',target)
            pip=['/usr/bin/unshare','--net','--',target/'bin/python','-IB','-c',"import sys,runpy;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('pip',run_name='__main__')",tmp,'--isolated','--disable-pip-version-check']
            run(*pip,'install','--no-index','--no-cache-dir','--no-compile','--only-binary=:all:','--find-links',house/n,'--require-hashes','-r',LOCKS/(n+'.lock'));run(*pip,'check')
            from release_layout import validate_and_preserve
            validate_and_preserve(target,house/n,LOCKS/'installation-collisions.json',n)
    run('/usr/bin/unshare','--net','--',dest/'product/bin/python','-IB',src/'installer/release_ready.py')
    run('/usr/bin/unshare','--net','--',dest/'product/bin/python','-IB',src/'installer/release_telegram_stage.py')
    for p in sorted(dest.rglob('*'),key=lambda x:-len(x.parts)):
        if not p.is_symlink(): p.chmod(p.stat().st_mode & ~0o222)
    write(dest/'seal.json',inventory(dest));(dest/'seal.json').chmod(0o400);dest.chmod(0o500);syncdir(parent);attest(dest);return dest
