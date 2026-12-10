"""Private, offline-only product lifecycle. Guest root only. No package index/venue credentials accepted."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'installer'))
from release_payload import BASE,PRODUCT,ENV,attest,bound,hashfile,need,revision,run,stage,syncdir,trusted,write
from release_custody import CFG,DATA,STATE,collect,decode,fingerprint,recover,snapshot

ACTIVE=BASE/'active.json'; PENDING=BASE/'pending.json';HISTORY=BASE/'previous.json'; EPOCH=BASE/'epoch.json'
ROLES=('telegram','webtrade','webtrade2')


def selected(value):
    roles=[] if value=='none' else value.split(',');need(len(set(roles))==len(roles) and not set(roles)-set(ROLES),'unknown/duplicate frontend');return [r for r in ROLES if r in roles]


def unitpath(unit):
    scope,name=unit;return Path('/etc/systemd/system' if scope=='system' else '/root/.config/systemd/user')/name


def ctl(unit,*words):
    scope,name=unit;command=['/usr/bin/systemctl',*(['--user'] if scope=='user' else []),*words,name]
    return subprocess.run(command,env=ENV|{'XDG_RUNTIME_DIR':'/run/user/0'},cwd='/',stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,text=True,timeout=180,check=True).stdout.strip()


def probe(unit):
    keys='LoadState ActiveState SubState UnitFileState MainPID DropInPaths FragmentPath NeedDaemonReload ControlGroup Result InvocationID'.split();scope,name=unit
    p=subprocess.run(['/usr/bin/systemctl',*(['--user'] if scope=='user' else []),'show','--all',*['--property='+k for k in keys],name],env=ENV|{'XDG_RUNTIME_DIR':'/run/user/0'},capture_output=True,text=True,timeout=10);need(p.returncode in (0,4),'cannot inspect service manager');d=dict(x.split('=',1) for x in p.stdout.splitlines() if '=' in x);need(set(keys)<=set(d),'incomplete unit observation');return d


def load(path):
    if not os.path.lexists(path):return None
    trusted(path);need(path.is_file() and path.stat().st_nlink==1,'unsafe deployment record');return json.loads(path.read_text())

def source(rec):return BASE/'releases'/revision(rec['rev'])

def private_dir(path):
    path.mkdir(mode=0o700,parents=True,exist_ok=True);trusted(path);need(path.stat().st_mode&0o777==0o700,'expected private directory')


def profile(role):return DATA/('execution' if PRODUCT=='classic' or role=='backend' else role)


def preflight_profile(role):
    p=profile(role);private_dir(p);env=p/'.env'
    if env.exists():trusted(env);need(env.stat().st_mode&0o777==0o600 and env.stat().st_nlink==1,'unsafe profile environment')
    if role=='telegram' and PRODUCT=='unitrade' and env.exists():
        keys=[l.partition('=')[0].strip() for l in env.read_text().splitlines() if '=' in l and not l.lstrip().startswith('#')];need(all(k.startswith('TELEGRAM_') for k in keys),'unexpected backend settings in Telegram profile')
    if role.startswith('webtrade'):
        # The actual product parser must observe an explicit password AND a stable session secret.
        prefix=('WEB_',) if role=='webtrade' else ('WEBTRADE2_','TRADE_WEB_','WEB_');keys={}
        for l in env.read_text().splitlines():
            k,s,v=l.partition('=');
            if s:keys[k.strip()]=v.strip().strip('\"').strip("'")
        need(all(any(keys.get(pre+t) for pre in prefix) for t in ('PASSWORD','SESSION_SECRET')),'web credentials must be provisioned privately')
        if PRODUCT=='unitrade':need(all(k.startswith(('WEB_','WEBTRADE_','WEBTRADE2_','TRADE_WEB_')) for k in keys),'unexpected backend settings in web frontend profile')


def custody_abi(dest):
    # Conservative, non-negotiable policy: without a separately reviewed migration,
    # only revisions interpreting custody identically may share existing money state.
    return custody_abi_source(dest/'source')


def custody_abi_source(src):
    h=hashlib.sha256()
    inputs=[src/'installer/tradecore-origin.json',*(src/'installer/release-lock'/n for n in ('product.lock','worker.lock','gateway.json','installation-collisions.json'))]
    inputs += [p for p in (src/'plugins/trade').rglob('*') if p.is_file() and 'tests' not in p.parts and '__pycache__' not in p.parts]
    for p in sorted(inputs):h.update(p.relative_to(src).as_posix().encode()+b'\0'+bytes.fromhex(hashfile(p)))
    return h.hexdigest()


def render(dest,roles,variant,public=False):
    chosen=['backend',*roles] if PRODUCT=='unitrade' else roles
    bodies={};cfg=variant.configuration(dest,roles);src=dest/'source';exe=dest/'product/bin/python';site=dest/'gateway';telegram_target=site/'plugins/platforms/telegram/adapter.py'
    if 'telegram' in roles:
        if PRODUCT=='unitrade':
            from installer.ut_system import Host
            Host().linger()
        from release_telegram import initial_config
        from adapter_wiring import apply_adapter_wiring,verify_adapter_wiring
        preflight_profile('telegram');trusted(telegram_target);need((site/'hermes_cli/main.py').is_file(),'missing locked Hermes gateway')
        with tempfile.TemporaryDirectory() as tmp:
            import shutil
            root=Path(tmp)/'gateway';target=root/telegram_target.relative_to(site);target.parent.mkdir(parents=True);shutil.copyfile(telegram_target,target);stub=Path(tmp)/'profile';stub.mkdir();(stub/'config.yaml').write_text(initial_config(profile('telegram')));result=apply_adapter_wiring(hermes_root=root,hermes_home=stub,capabilities=['trade']);need(result['ok'] and verify_adapter_wiring(hermes_root=root,capabilities=['trade'])[0],'unsupported Telegram adapter');cfg['telegram_adapter.py']=target.read_text();cfg['telegram-profile.yaml']=(stub/'config.yaml').read_text();cfg['telegram-manifest.json']=json.dumps({'capabilities':{'trade':True}})+'\n'
    if 'telegram' in roles:need((dest/'gateway-serving/plugins/platforms/telegram/adapter.py').read_text()==cfg['telegram_adapter.py'],'gateway serving layout/configuration mismatch')
    for role in chosen:preflight_profile(role)
    bodies=unit_bodies(dest,chosen,variant.UNITS,public=public)
    return dict(schema=1,rev=dest.name,roles=roles,units=bodies,config=cfg,custody_abi=custody_abi(dest),**({'channel':'public'} if public else {}))


def unit_bodies(dest,chosen,units,public=None):
    # Native process-origin verification regenerates the effective unit bodies.
    if public is None:
        installed=load(ACTIVE) or {}; public=installed.get('rev')==dest.name and installed.get('channel')=='public'
    src=dest/'source';exe=dest/'product/bin/python';bodies={}
    for role in chosen:
        scope,name=units[role];home=profile(role);extra=[];order='After=local-fs.target';worker=dest/'worker/bin/python'
        if PRODUCT=='unitrade' and role!='backend':
            extra+=['Environment=TRADE_BACKEND_SOCKET=/run/kam-trade-backend/trade.sock TRADE_BACKEND_TOKEN=/run/kam-trade-backend/token',f'InaccessiblePaths=-{DATA}/execution -/root/.hermes',f'NoExecPaths={dest}/worker',"ExecStartPre=/usr/bin/timeout 60 /bin/sh -c 'until test -S /run/kam-trade-backend/admin.sock; do sleep 1; done'"]
            if scope=='system':order='Requires=kam-trade-backend.service\nAfter=kam-trade-backend.service'
        else:extra.append(f'Environment=TRADECORE_APEX_SDK_PYTHON={worker} AFTERMATH_WRITE_LOG_PATH={home}/cache/aftermath/diagnostics.jsonl AFTERMATH_SIGNED_TX_DIR={home}/cache/aftermath/signed-tx')
        if role=='backend':extra+=['RuntimeDirectory=kam-trade-backend','StateDirectory=kam-trade-backend','RuntimeDirectoryMode=0700','StateDirectoryMode=0700','TimeoutStopSec=infinity','KillMode=mixed']
        if PRODUCT=='classic':extra+=['RuntimeDirectory=kam-classic-private','RuntimeDirectoryMode=0700','RuntimeDirectoryPreserve=yes']
        if role=='telegram':extra.extend([f'ReadOnlyPaths={CFG}/telegram_adapter.py','KillSignal=SIGINT'])
        # This private preparation has no external service connectivity by design.
        if not public: extra+=['IPAddressDeny=any','IPAddressAllow=localhost']
        extra+=['Environment=HERMES_DISABLE_LAZY_INSTALLS=1 UV_OFFLINE=1 PIP_NO_INDEX=1','Environment=WEBTRADE2_WRITE_ENABLED=0 WEBTRADE2_DRY_RUN=1 WEBTRADE2_LADDER_ENABLED=0']
        bodies[role]='\n'.join(['[Unit]',f'Description=Private {PRODUCT} {role}',order,'[Service]','Type=simple','UMask=0077','NoNewPrivileges=yes','PrivateTmp=yes','PrivateDevices=yes','CapabilityBoundingSet=','RestrictNamespaces=yes','ProtectKernelTunables=yes','ProtectKernelModules=yes','ProtectSystem=strict',f'ReadWritePaths={home}',*( ['ReadWritePaths=/run/kam-trade-backend'] if PRODUCT=='unitrade' and role!='backend' else []),f'ReadOnlyPaths={BASE}/releases',f'WorkingDirectory={src}',f'Environment=HOME={home} HERMES_HOME={home}',*extra,f'ExecStart={exe} -IB {src}/installer/release_boot.py {role}','Restart=no','[Install]','WantedBy='+('default.target' if scope=='user' else 'multi-user.target'),''])
    return bodies


def files(rec,variant):
    if not rec:return {}
    need(set(rec['units'])<=variant.UNITS.keys() and set(rec['config'])<={'build.json','frontends.json','telegram_adapter.py','telegram-profile.yaml','telegram-manifest.json'},'invalid managed inventory')
    return {**{unitpath(variant.UNITS[r]):s for r,s in rec['units'].items()},**{({'telegram-profile.yaml':profile('telegram')/'config.yaml','telegram-manifest.json':profile('telegram')/'kam/install_state.json'}.get(n,CFG/n)):s for n,s in rec['config'].items()}}


def current(p):
    if not os.path.lexists(p):return None
    trusted(p);need(p.is_file() and p.stat().st_nlink==1,'unmanaged hardlink or special file');return p.read_text()


def check(rec,variant,*,live=False):
    if rec:
        attest(source(rec));need(rec.get('schema')==1 and rec.get('custody_abi')==custody_abi(source(rec)),'release/custody ABI mismatch')
    for p,body in files(rec,variant).items():need(current(p)==body,'unit/configuration drift')
    for role,u in variant.UNITS.items():
        d=probe(u)
        if rec and role in rec['units']:
            need(d['LoadState']=='loaded' and d['FragmentPath']==str(unitpath(u)) and not d['DropInPaths'] and d['NeedDaemonReload']=='no','foreign effective unit');
            if live:need(d['ActiveState']=='active' and int(d['MainPID'])>0 and d['UnitFileState']=='enabled','selected service not enabled/running')
        else:need(d['LoadState']=='not-found' and d['ActiveState']=='inactive' and d['MainPID']=='0' and not d['DropInPaths'] and not os.path.lexists(unitpath(u)),'unowned selected-product unit')


from release_lifecycle import LifecycleRefusal, empty_groups, guarded_start, reason, strict_stop


def stop(rec,v):
    strict_stop(rec,v,ctl,probe,unitpath,current)


def wait_classic_role(rec,v,role):
    unit=v.UNITS[role];deadline=time.monotonic()+240
    def generation():
        d=probe(unit);pid=d['MainPID'];inv=d['InvocationID']
        need(d['ActiveState']=='active' and d['UnitFileState']=='enabled' and pid.isdigit() and int(pid)>0 and re.fullmatch(r'[0-9a-f]{32}',inv),'Classic service not running: '+role)
        return pid,inv
    first=generation()
    while True:
        need(generation()==first,'Classic process generation changed: '+role)
        try:v.validate_role(rec,probe,role)
        except (FileNotFoundError, ValueError) as exc:
            if isinstance(exc,ValueError) and str(exc)!='stale Classic registration':raise
            if time.monotonic()>=deadline:raise LifecycleRefusal('Classic registration deadline: '+role+' '+reason(exc)) from exc
            time.sleep(1);continue
        need(generation()==first,'Classic process generation changed: '+role);return


def start(rec,v):
    need(rec,'not installed');check(rec,v)
    for r in (['backend'] if PRODUCT=='unitrade' else [])+rec['roles']:
        ctl(v.UNITS[r],'enable','--now');
        if PRODUCT=='classic':
            # One cold registration per measured generation; no restart/retry of the SDK.
            wait_classic_role(rec,v,r)
        if r=='backend':
            from installer.ut_system import Host
            # Start() also runs full immutable-tree and worker readiness inside the backend process.
            # Wait only for this observed process generation, never infer ready from a socket or extend a verifier exception.
            service=probe(v.UNITS[r]);pid=service['MainPID'];need(pid.isdigit() and int(pid)>0,'missing backend process');ticks=Path('/proc/'+pid+'/stat').read_text().rsplit(')',1)[1].split()[19];deadline=time.monotonic()+240
            while True:
                row=probe(v.UNITS[r]);need(row['ActiveState']=='active' and row['MainPID']==pid and Path('/proc/'+pid+'/stat').read_text().rsplit(')',1)[1].split()[19]==ticks,'backend exited or changed generation during readiness')
                try: reply=Host().admin('status')
                except (ConnectionRefusedError,FileNotFoundError):
                    need(time.monotonic()<deadline,'measured backend not ready before deadline');time.sleep(.4);continue
                need(reply.get('mode')=='read-only' and not reply.get('active') and not reply.get('journal_fault'),'backend did not start safely read-only');break
    deadline=time.monotonic()+240;first=None
    while True:
        for role in rec['units']:
            d=probe(v.UNITS[role]);need(d['ActiveState'] not in ('failed','inactive','deactivating'),'selected service exited during readiness: '+role)
        try:v.validate(rec,probe)
        except (RuntimeError,ValueError,FileNotFoundError,ConnectionError) as exc:
            if first is None:
                first=reason(exc);print('first validation refusal: '+first,file=sys.stderr,flush=True)
            if time.monotonic()>=deadline:raise LifecycleRefusal('validation deadline: first='+first+'; last='+reason(exc)) from exc
            time.sleep(1);continue
        check(rec,v,live=True);v.validate(rec,probe);return


def state_digest():
    rows=collect({'owner':STATE,'profiles':DATA})
    # Only these two generated routing files are transaction outputs, not economic custody.
    prefix='profiles/'+profile('telegram').name+'/'
    for n in ('kam','config.yaml','kam/install_state.json'):rows.pop(prefix+n,None)
    return fingerprint(rows)


def publish(tx,v):
    before,after=tx['before'],tx['after'];old,new=files(before,v),files(after,v)
    with v.authority():
        need(load(EPOCH) in (tx['prior_deployment'],tx['deployment']),'deployment changed before publication');need(tx['state']==state_digest(),'custody/generation changed; never replay or restore old state');
        for p in old.keys()|new.keys():need(current(p) in (old.get(p),new.get(p)),'refusing foreign file during publication')
        names=set();groups=set()
        for r in set((before or {}).get('units',{}))|set((after or {}).get('units',{})):
            u=v.UNITS[r];d=probe(u);names.add(u[1]);groups.add(d['ControlGroup'])
            need(d['ActiveState']=='inactive' and d['SubState']=='dead' and d['MainPID']=='0' and not d['DropInPaths'],'writer not verifiably stopped during publication')
            absent=d['LoadState']=='not-found' and not d['FragmentPath'] and not d['UnitFileState']
            disabled=d['LoadState']=='loaded' and d['FragmentPath']==str(unitpath(u)) and d['UnitFileState']=='disabled'
            need(absent or disabled,'writer not verifiably disabled during publication')
        empty_groups(names,groups)
        for p in sorted(old.keys()|new.keys()):
            if current(p)==new.get(p):continue
            if p not in new:p.unlink();syncdir(p.parent);continue
            p.parent.mkdir(parents=True,exist_ok=True);trusted(p.parent)
            with tempfile.NamedTemporaryFile('w',dir=p.parent,delete=False) as f:f.write(new[p]);f.flush();os.fsync(f.fileno())
            os.replace(f.name,p);syncdir(p.parent)
        scopes={v.UNITS[r][0] for r in set((before or {}).get('units',{}))|set((after or {}).get('units',{}))}
        for scope in scopes:run('/usr/bin/systemctl',*(['--user'] if scope=='user' else []),'daemon-reload',env={'XDG_RUNTIME_DIR':'/run/user/0'})
        check(after,v)
        if 'rollback' in tx:write(BASE/'rollback.json',tx['rollback'])
        write(HISTORY,before);write(ACTIVE,after);write(EPOCH,tx['deployment']);PENDING.unlink();syncdir(BASE)


def args():
    p=argparse.ArgumentParser(allow_abbrev=False);p.add_argument('action',choices='stage install update rollback verify status start stop backup restore-check recover uninstall resume acquire enable-live enable-writes disable-writes'.split());p.add_argument('--revision',type=revision);p.add_argument('--wheelhouse',type=Path);p.add_argument('--cache',type=Path,help='assemble a new --wheelhouse from the four approved offline caches');p.add_argument('--frontends');p.add_argument('--key-file',type=Path);p.add_argument('--archive',type=Path);p.add_argument('--output',type=Path);p.add_argument('--confirm-writers-fenced',action='store_true');p.add_argument('--initialize-pristine',action='store_true');p.add_argument('--expected-generation');p.add_argument('--expected-deployment');return p.parse_args()


def main(a=None, *, public=False):
    a=a or args();os.umask(0o077);need(os.geteuid()==0 and Path('/proc/1/comm').read_text().strip()=='systemd','systemd host and root required')
    if public:
        from public_lifecycle import reject_observer
        reject_observer()
    elif (load(ACTIVE) or {}).get('channel')=='public':
        need(a.action not in ('install','update','stage','rollback'), 'use install.sh or update.sh for public releases')
        from public_lifecycle import reject_observer
        reject_observer()
    else:
        need(run('/usr/bin/systemd-detect-virt','--vm') not in ('','none'),'private offline rehearsal requires a VM');marker=trusted(Path('/etc/kam-private-disposable'));need(marker.is_file() and marker.read_text().strip()=='private-release-prep:'+Path('/etc/machine-id').read_text().strip(),'missing guest-bound disposable rehearsal marker')
    private_dir(BASE);fd=os.open(BASE,os.O_RDONLY|os.O_DIRECTORY);fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);rec=load(ACTIVE);pending=load(PENDING);cmd=a.action
    need(not a.cache or cmd in ('install','update'),'--cache is for install/update only')
    if cmd=='status':return {'revision':(rec or {}).get('rev'),'roles':(rec or {}).get('roles'),'pending':bool(pending),'deployment':load(EPOCH),'authority':'not probed'}
    need(not pending or cmd=='resume','unfinished transaction: resume only');dest=None
    if cmd in ('stage','install','update'):
        need(a.revision and a.wheelhouse,'revision and wheelhouse required')
        # A bound re-exec need not provision its own immutable target again. Still attest the exact target below.
        dest=BASE/'releases'/a.revision
        if cmd=='stage' or ROOT!=dest/'source' or Path(sys.prefix)!=dest/'product':
            if a.cache:
                need(a.confirm_writers_fenced,'external writer inventory/fence required')
                need(cmd!='update' or (a.key_file and a.archive and not a.initialize_pristine),'update requires backup, not initialization')
                bound(ROOT,a.revision)
                from release_provision import manifest,prepare
                spec=manifest();prepare(spec,{role:a.cache/role for role in spec},a.wheelhouse)
            dest=stage(a.revision,a.wheelhouse)
        if cmd=='stage':return {'sealed':dest.name}
    if not dest:
        if cmd=='rollback':need(rec and load(HISTORY),'no prior installed release');dest=source(load(HISTORY))
        elif cmd=='resume':need(pending,'no pending transaction');dest=source(pending['after'] or pending['before'])
        elif cmd in ('recover','restore-check') and not rec:dest=BASE/'releases'/revision(a.revision)
        else:need(rec,'not installed');dest=source(rec)
    attest(dest)
    # Repeat under the immutable application interpreter; the lock is released on exec.
    if Path(sys.prefix)!=dest/'product' or ROOT!=dest/'source':
        # Do not run stage again in the product interpreter. The sealed target alone is sufficient on re-entry.
        os.execve(dest/'product/bin/python',[str(dest/'product/bin/python'),'-IB',str(dest/'source/installer/release_manage.py'),*sys.argv[1:]],ENV)
    sys.path.insert(0,str(ROOT));v=importlib.import_module('release_variant')
    if public:
        need(a.from_deployment==(load(EPOCH) if rec else 'pristine'),'deployment changed after operator confirmation')
        from public_lifecycle import apply_setup
        apply_setup(a,rec,v)
    if cmd in ('recover','restore-check'):
        return recover(a.key_file,a.archive,a.output) if cmd=='recover' else {'binding':decode(a.key_file,a.archive)['binding'],'restored':False}
    if cmd=='resume':
        need(a.confirm_writers_fenced,'external fence required');v.fence(False,probe);publish(pending,v);return {'resumed':True,'started':False}
    if cmd!='disable-writes':check(rec,v)
    if cmd=='verify':check(rec,v,live=True);v.validate(rec,probe);return {'verified':rec['rev'],'roles':rec['roles']}
    if cmd in ('enable-writes','acquire','enable-live','disable-writes'):
        need(a.confirm_writers_fenced and sys.stdin.isatty(),'independent fenced operator terminal required');
        if cmd=='enable-writes':v.fence(False,probe)
        if cmd!='disable-writes':check(rec,v,live=True);v.validate(rec,probe)
        need(input('Type '+cmd+' '+dest.name+': ')==cmd+' '+dest.name,'authority confirmation mismatch');v.operator(cmd,dest);return {'authority':cmd}
    need(a.confirm_writers_fenced,'external writer inventory/fence required')
    if cmd=='install' and rec:
        v.fence(False,probe)
        need(rec['rev']==dest.name and (a.frontends is None or selected(a.frontends)==rec['roles']),'use update to change selection/release')
        guarded_start(rec,v,start,stop)
        return {'unchanged':True}
    if cmd=='start':
        v.fence(False,probe)
        guarded_start(rec,v,start,stop)
        return {'started':rec['rev']}
    if cmd=='stop':v.fence(False,probe);stop(rec,v);return {'stopped':rec['rev']}
    fresh=not rec;need(not fresh or cmd=='install' and a.initialize_pristine and not HISTORY.exists(),'pristine install requires explicit initialization; do not initialize for recovery')
    if fresh and public:v.inspect_fresh(probe)
    else:v.fence(fresh,probe)
    after=None
    if cmd not in ('backup','uninstall'):
        roles=selected(a.frontends) if a.frontends is not None else (rec or {}).get('roles',[])
        if cmd=='rollback':roles=load(HISTORY)['roles']
        after=render(dest,roles,v,public=public)
        if rec:need(after['custody_abi']==rec['custody_abi'],'incompatible custody code/dependencies: reviewed migration required')
        if cmd=='rollback':need(after==load(HISTORY),'previous release/unit selection no longer reproducible')
    runtime_epoch=Path('/run/kam-trade-backend/epoch');observed_epoch=json.loads(runtime_epoch.read_text()) if PRODUCT=='unitrade' and not fresh and runtime_epoch.exists() else None
    if fresh:
        for p in files(after,v):need(current(p) is None,'pre-existing unmanaged config/unit')
        if public:v.fence(True,probe)
        private_dir(CFG);v.initialize()
    else:
        need(a.key_file and a.archive,'separate backup key and new backup filename required')
        if cmd in ('update','rollback'):
            from public_lifecycle import quiescent
            g=quiescent(rec,v)
            if cmd=='rollback':need(a.expected_generation==g and a.expected_deployment==load(EPOCH),'rollback binding changed; services not stopped')
            from public_lifecycle import receipts, generation as live_generation
            if public:
                private_dir(a.archive.parent);need(not os.path.lexists(a.archive),'backup destination exists')
            with v.maintenance(rec,probe):
                receipts();need(live_generation()==g,'owner generation changed before stop');stop(rec,v)
        else:stop(rec,v)
    with (v.backup_authority() if cmd=='backup' else v.authority()):
        generation=json.loads((STATE/'owner.json').read_text())['generation'] if PRODUCT=='unitrade' else fingerprint(collect({'owner':STATE}));
        if cmd=='rollback':need(a.expected_generation==generation and a.expected_deployment==load(EPOCH),'independent current ownership generation and deployment required')
        next_deployment=os.urandom(16).hex()
        if not fresh:snapshot(a.key_file,a.archive,{'rev':rec['rev'],'generation':generation,'deployment':load(EPOCH),'boot':Path('/proc/sys/kernel/random/boot_id').read_text().strip(),'service_epoch':observed_epoch,'roles':rec['roles'],'next_deployment':next_deployment,'next_revision':(after or {}).get('rev'),'custody_state':state_digest() if public and PRODUCT=='classic' else None})
        if cmd=='backup':return {'encrypted':True,'generation':generation,'services':'stopped'}
        tx={'before':rec,'after':after,'state':state_digest(),'prior_deployment':load(EPOCH),'deployment':next_deployment}
        if public and not fresh:tx['rollback']={'archive':a.archive.name}
        write(PENDING,tx)
    publish(tx,v)
    if after:
        guarded_start(after,v,start,stop)
    return {'revision':(after or {}).get('rev'),'preserved_custody':True}

if __name__=='__main__':
    try:print(json.dumps(main(),sort_keys=True))
    except Exception as e:sys.exit('refused: '+(str(e) if isinstance(e,ValueError) else type(e).__name__))
