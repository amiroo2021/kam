"""Intake separately pinned clean gateway source; no online bootstrap, fake distribution identity, or ambient import."""
from pathlib import Path
import hashlib,json,tarfile

def verify_archive(house,lock):
    spec=json.loads(lock.read_bytes());archive=house/'gateway'/spec['file'];assert spec['file']=='gateway.tar.gz'
    from release_payload import trusted,need,hashfile
    trusted(archive);need({p.name for p in archive.parent.iterdir()}=={archive.name} and hashfile(archive)==spec['sha256'],'gateway source artifact differs');return archive,spec

def stage_gateway(house,dest,lock):
    from release_payload import need
    archive,spec=verify_archive(house,lock);out=dest/'gateway';out.mkdir();seen=set()
    with tarfile.open(archive,'r:gz') as t:
        for m in t:
            n=m.name;p=Path(n);need(n==p.as_posix() and not p.is_absolute() and '..' not in p.parts and m.isfile() and n not in seen and n in spec['members'],'unsafe or foreign gateway member');seen.add(n);f=out/p;f.parent.mkdir(parents=True,exist_ok=True);b=t.extractfile(m).read();need(hashlib.sha256(b).hexdigest()==spec['members'][n],'gateway member hash differs');f.write_bytes(b);f.chmod(0o600)
    need(seen==set(spec['members']),'incomplete gateway tree');return out
