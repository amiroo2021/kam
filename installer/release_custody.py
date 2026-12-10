"""Sealed offline snapshot; recovery authenticates and extracts only to a new evidence directory. Never restores live state."""
import base64
import hashlib
import json
import os
from pathlib import Path
import stat
from release_payload import BASE,PRODUCT,need,trusted,syncdir

STATE=Path('/var/lib/kam-trade-backend')
CFG=Path('/etc/kam-trade-backend') if PRODUCT=='unitrade' else BASE/'config'
DATA=Path('/var/lib')/('kam-'+PRODUCT+'-profiles')
MAGIC=('private-custody-v1:'+PRODUCT+'\n').encode()
LIMIT=256<<20


def collect(paths):
    records={};total=0
    for label,root in paths.items():
        if not os.path.lexists(root):records[label]=None;continue
        trusted(root); need(root.is_dir(),'unsafe custody root')
        for p in [root,*sorted(root.rglob('*'))]:
            s=p.lstat();need(s.st_uid==0 and p.resolve()==p and not s.st_mode&0o022,'untrusted custody path')
            key='/'.join((label,*p.relative_to(root).parts))
            if p.is_dir(): records[key]={'mode':stat.S_IMODE(s.st_mode),'dir':True};continue
            need(stat.S_ISREG(s.st_mode) and s.st_nlink==1,'special or linked custody file');total+=s.st_size;need(total<=LIMIT,'custody snapshot exceeds supported size')
            data=p.read_bytes();need(len(data)==s.st_size and p.stat().st_mtime_ns==s.st_mtime_ns,'custody changed during read');records[key]={'mode':stat.S_IMODE(s.st_mode),'bytes':base64.b64encode(data).decode()}
    return records


def fingerprint(records):return hashlib.sha256(json.dumps(records,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def keyfile(key):
    trusted(key);s=key.stat();need(stat.S_ISREG(s.st_mode) and s.st_mode&0o777==0o600 and s.st_nlink==1 and s.st_size==32,'require separate private raw 32-byte key');return key.read_bytes()


def snapshot(key,path,bind):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    trusted(path.parent);need(not any(key.is_relative_to(p) or path.is_relative_to(p) for p in (STATE,DATA,CFG)) and key.parent!=path.parent,'separate key/backup/custody roots required')
    records=collect({'owner':STATE,'profiles':DATA,'config':CFG});payload={'binding':bind,'files':records};nonce=os.urandom(12);blob=MAGIC+nonce+AESGCM(keyfile(key)).encrypt(nonce,json.dumps(payload,sort_keys=True).encode(),MAGIC)
    with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),'wb') as f:f.write(blob);f.flush();os.fsync(f.fileno())
    syncdir(path.parent);need(decode(key,path)==payload,'backup authentication readback failed');return fingerprint(records)


def decode(key,path):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    trusted(path);need(path.stat().st_mode&0o077==0 and path.stat().st_size<2*LIMIT,'unsafe or oversized archive');blob=path.read_bytes();n=len(MAGIC);need(blob.startswith(MAGIC),'wrong archive product/format');return json.loads(AESGCM(keyfile(key)).decrypt(blob[n:n+12],blob[n+12:],MAGIC))


def recover(key,archive,out):
    data=decode(key,archive);need(out.parent==archive.parent and not any(out.is_relative_to(p) for p in (STATE,DATA,CFG,BASE)),'recovery only into fresh offline evidence beside archive');out.mkdir(mode=0o700)
    for name,value in sorted(data['files'].items()):
        parts=Path(name).parts;need(parts and parts[0] in ('owner','profiles','config') and '..' not in parts and str(Path(*parts))==name,'invalid archive path');p=out/name
        if value is None:continue
        if value.get('dir'):p.mkdir(mode=0o700)
        else:
            with os.fdopen(os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),'wb') as f:f.write(base64.b64decode(value['bytes'],validate=True));f.flush();os.fsync(f.fileno())
    return {'evidence_only':True,'binding':data['binding'],'custody_digest':fingerprint(data['files'])}
