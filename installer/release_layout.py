"""Measure actual wheel ownership. Three pinned upstream wheels ship overlapping Sphinx projects. Preserve each complete docs tree inside its own dist-info; do not choose a last-writer winner. Unknown overlaps refuse."""
from pathlib import Path
import zipfile,hashlib,csv,collections,json,base64,re
from release_payload import need,hashfile
H=lambda b:hashlib.sha256(b).hexdigest()
OWNERS={'eth_abi-6.0.0-py3-none-any.whl','eth_rlp-3.0.0-py3-none-any.whl','hexbytes-2.0.0-py3-none-any.whl'}
def validate_and_preserve(venv,house,policy,scope):
    site=venv/'lib/python3.11/site-packages';owners=collections.defaultdict(list);moves={};rows={};manifests={};allowed=json.loads(policy.read_bytes())[scope]
    for f in sorted(house.iterdir()):
        with zipfile.ZipFile(f) as z:
            rd,=[p for p in z.namelist() if p.count('/')==1 and p.endswith('.dist-info/RECORD')];manifest=site/rd;manifests[f.name]=manifest
            with manifest.open(newline='') as stream:rows[f.name]=list(csv.reader(stream));records={r[0]:r for r in rows[f.name]};need(len(records)==len(rows[f.name]),'duplicate installed RECORD row')
            for name in z.namelist():
                if name==rd or name.endswith('/'):continue
                rel=name;root=site
                if name.split('/')[0].endswith('.data'):
                    _,schema,rel=name.split('/',2);need(schema in ('purelib','platlib','data'),'unsupported wheel data category');root=venv if schema=='data' else site
                file=root/rel;need(file.resolve(strict=True)==file and file.is_file(),'unmeasurable installed wheel member');data=z.read(name);digest=H(data);key=file.relative_to(venv).as_posix();owners[key].append((f.name,digest));
                if scope=='product' and f.name in OWNERS and rel.startswith('docs/') and root==site:
                    need(name==rel and rel in records,'invalid Sphinx RECORD path');new=manifest.parent/'upstream-docs'/rel;need(not new.exists(),'unexpected prior relocated document');new.parent.mkdir(parents=True,exist_ok=True);new.write_bytes(data);need(hashfile(new)==digest,'relocated document hash mismatch');row=records[rel];need(row[1]=='sha256='+base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('=') and row[2]==str(len(data)),'upstream document RECORD drift');row[0]=new.relative_to(site).as_posix();moves[file]=key
                else:need(hashfile(file)==digest,'installed wheel payload differs: '+name)
    observed={Path(n).relative_to(site.relative_to(venv)).as_posix():sorted([list(v) for v in vs]) for n,vs in owners.items() if len(vs)>1};need(observed==allowed,'unreviewed installed path overlap');
    for file,key in moves.items():
        need(hashfile(file) in {d for _,d in owners[key]},'unknown document collision content');file.unlink()
    for fn in OWNERS.intersection(manifests):
        with manifests[fn].open('w',newline='') as stream:csv.writer(stream,lineterminator='\n').writerows(rows[fn])
    print('artifact measurement:',scope,'projected paths',len(owners),'relocated paths',len(moves),flush=True)
