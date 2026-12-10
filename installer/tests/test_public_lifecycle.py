"""Synthetic lifecycle only: fresh private paths, fake systemd/PIDs; no external calls."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT/'installer'),str(ROOT)]
import public_lifecycle as pub
import release_custody as custody
import release_manage as m


@pytest.fixture
def host(tmp_path,monkeypatch):
    # Use a private temp root, not an operator home or systemd path. Never inspect host units.
    tmp_path.chmod(0o700)
    for module,names in [(m,('BASE','DATA','CFG','STATE')),(custody,('BASE','DATA','CFG','STATE'))]:
        for n in names:monkeypatch.setattr(module,n,tmp_path/n.lower())
    for name,file in [('ACTIVE','active.json'),('PENDING','pending.json'),('EPOCH','epoch.json'),('HISTORY','previous.json')]:monkeypatch.setattr(m,name,m.BASE/file)
    monkeypatch.setattr(pub,'KEY',tmp_path/'keys/custody.key');monkeypatch.setattr(pub,'ARCHIVES',tmp_path/'archives')
    # tmp_path can be below /tmp on ordinary developer machines. Relax only parent ownership above the sandbox.
    def trust(path):
        assert path.is_relative_to(tmp_path); assert path.resolve(strict=True)==path
        for p in (path,*path.parents):
            if p==tmp_path:break
            assert not p.stat().st_mode&0o022
        return path
    for module in (pub,m,custody):monkeypatch.setattr(module,'trusted',trust)
    monkeypatch.setattr(m,'probe',lambda unit: {'LoadState':'not-found','ActiveState':'inactive','FragmentPath':'','DropInPaths':''})
    monkeypatch.setattr(m,'unitpath',lambda unit: tmp_path/'units'/unit[1]);monkeypatch.setattr(pub,'reject_observer',lambda:None)
    return tmp_path


@pytest.mark.parametrize('name',('install','update'))
def test_shell_help(name):
    script=ROOT/(name+'.sh'); assert os.access(script,os.X_OK)
    result=subprocess.run([script,'--help'],text=True,capture_output=True,check=True)
    assert '--frontends' in result.stdout and '--wheelhouse' not in result.stdout


def test_setup_all_preserves_secrets(host,monkeypatch,capsys):
    monkeypatch.setattr('builtins.input',lambda _: '')
    monkeypatch.setattr(pub.getpass,'getpass',lambda prompt: '123' if 'numeric' in prompt else 'fixture-not-a-credential')
    pub.setup(pub.role_list('all'),create=True)
    files={p:p.read_bytes() for p in m.DATA.rglob('.env')}; assert files
    assert all(p.stat().st_mode&0o777==0o600 for p in files)
    pub.setup(list(m.ROLES),create=False);assert files=={p:p.read_bytes() for p in files}
    assert 'fixture-not-a-credential' not in ''.join(capsys.readouterr())
    if pub.PRODUCT=='unitrade': assert len(files)==4 and 'TELEGRAM_' not in (m.profile('backend')/'.env').read_text()
    else: assert len(files)==1
    env=m.profile('webtrade')/'.env';env.write_text('WEB_PASSWORD=foo\nWEB_PASSWORD=bar\n');original=env.read_bytes()
    with pytest.raises(ValueError,match='ambiguous'):pub.setup(['webtrade'],create=False)
    assert env.read_bytes()==original


def test_key_and_env_fail_closed(host,monkeypatch):
    pub.ensure_key(True); data=pub.KEY.read_bytes();pub.ensure_key(True); assert len(data)==32 and data==pub.KEY.read_bytes()
    pub.KEY.write_bytes(b'bad');
    with pytest.raises(ValueError):pub.ensure_key(True)
    assert pub.KEY.read_bytes()==b'bad'
    with pytest.raises(ValueError):pub.literal('one\nWEB_PASSWORD=two')
    with pytest.raises(ValueError):pub.literal('$(false)')
    monkeypatch.setattr(pub.sys.stdin,'isatty',lambda: False)
    with pytest.raises(ValueError,match='interactive'):pub.confirm()


def test_private_receipts_never_replayed(host):
    folder=m.profile('backend')/'cache/tradespot/fixture';folder.mkdir(parents=True,mode=0o700)
    claim=folder/'receipt.json';claim.write_text('{"status":"UNKNOWN"}')
    with pytest.raises(ValueError,match='reconciliation'):pub.receipts()
    assert claim.read_text()=='{"status":"UNKNOWN"}'


def test_observer_blocks_before_any_mutation(tmp_path,monkeypatch):
    if pub.PRODUCT!='unitrade': pytest.skip('historical observer specific to UniTrade')
    monkeypatch.setattr(m,'load',lambda p:{'before':{'observer':{}}} if p==m.PENDING else None)
    monkeypatch.setattr(m,'probe',lambda *args: pytest.fail('receipt should refuse before host probe'))
    with pytest.raises(ValueError,match='observer deployment'): pub.reject_observer()


@pytest.mark.parametrize('valid',[True,False])
def test_install_dispatch_exact_inputs(host,monkeypatch,valid):
    import hashlib, public_inputs, release_provision
    calls=[]; rev='a'*40; checkout=host/'checkout';checkout.mkdir()
    monkeypatch.setattr(m,'ROOT',checkout)
    original=Path.read_text
    monkeypatch.setattr(Path,'read_text',lambda x,*a,**kw:'systemd' if str(x)=='/proc/1/comm' else original(x,*a,**kw))
    monkeypatch.setattr(pub,'trusted',lambda p: host if p==Path('/opt') else p)
    monkeypatch.setattr(release_provision,'trusted',lambda p:p)
    monkeypatch.setitem(sys.modules,'release_variant',NS(inspect_fresh=lambda *_:calls.append('inspect')))
    monkeypatch.setattr(m,'check',lambda *a:None)
    monkeypatch.setattr(m,'run',lambda *a:rev if 'rev-parse' in a else '')
    monkeypatch.setattr(m,'bound',lambda root,r:calls.append(('bound',r)))
    monkeypatch.setattr(pub,'confirm',lambda:calls.append('external confirmation'))
    monkeypatch.setattr(public_inputs,'select_revision',lambda product,path:rev)
    def acquire(product,path,cache):
        calls.append('acquire'); (cache/'product').mkdir(parents=True);(cache/'product/fixture.whl').write_bytes(b'valid' if valid else b'corrupt')
    monkeypatch.setattr(public_inputs,'acquire',acquire)
    monkeypatch.setattr(release_provision,'manifest',lambda:{'product':{'fixture.whl':hashlib.sha256(b'valid').hexdigest()}})
    def stage(r,house):
        assert r==rev and (house/'product/fixture.whl').read_bytes()==b'valid';calls.append('stage');return m.BASE/'releases'/rev
    monkeypatch.setattr(m,'stage',stage);monkeypatch.setattr(pub,'run_child',lambda d,action,*args:calls.append(('child',action,args)))
    args=NS(action='install',rollback=False,apply=False,check=False,external_fence=False,frontends='all')
    if valid:
        pub.dispatch(args); assert calls[:5]==['inspect',('bound',rev),'external confirmation','acquire','stage'];assert calls[-1]==('child','install',('--apply','--external-fence','--from-deployment','pristine','--frontends','telegram,webtrade,webtrade2'))
    else:
        with pytest.raises(ValueError,match='digest/type'):pub.dispatch(args)
        assert calls==['inspect',('bound',rev),'external confirmation','acquire'] and not m.BASE.exists()


def test_pre_stop_refuses_actual_product_authority(host,monkeypatch):
    import release_variant as v
    if pub.PRODUCT=='kam':
        from plugins.trade import classic_policy
        monkeypatch.setattr(classic_policy,'STATE',m.STATE);monkeypatch.setattr(v,'STATE',m.STATE)
        monkeypatch.setattr(v,'local_inventory',lambda *a:None);m.STATE.mkdir(mode=0o700)
        (m.STATE/'owner.lock').touch(mode=0o600);g=m.STATE/classic_policy.GRANT;g.touch(mode=0o600);g.write_text('active')
        with pytest.raises(ValueError,match='writes must be disabled'):v.pre_stop({},None)
        assert g.read_text()=='active';g.write_text('');v.pre_stop({},None)
    else:
        monkeypatch.setitem(sys.modules,'plugins.trade.trade_backend',NS(release_ownership=lambda *_:None))
        monkeypatch.setattr(v.auth,'load_owner',lambda *_:{'owner':'legacy'})
        status=dict(mode='read-only',live_writes=False,active=[],unresolved=[],journal_fault=False)
        monkeypatch.setattr(v,'Host',lambda:NS(admin=lambda _:status));probe=lambda _:{'ActiveState':'active'}
        for key,bad in [('unresolved',['unknown']),('active',['ladder']),('mode','live'),('journal_fault',True)]:
            old=status[key];status[key]=bad
            with pytest.raises(ValueError,match='ambiguous'):v.pre_stop({},probe)
            status[key]=old
        v.pre_stop({},probe)


def test_update_then_bound_rollback(host,monkeypatch):
    # Exercise the real manager transaction, custody collection, AES-GCM seal and publication.
    # Unit starts/stops, release attestation, generation observations and build rendering are fakes.
    rev1='a'*40;rev2='b'*40;events=[]
    def record(rev):return dict(schema=1,rev=rev,roles=['webtrade'],units={},config={'frontends.json':rev},custody_abi='same',channel='public')
    r1,r2=record(rev1),record(rev2)
    for p in (m.BASE,m.DATA,m.CFG,m.STATE,m.profile('backend'),m.profile('webtrade')): p.mkdir(mode=0o700,parents=True,exist_ok=True)
    for p in {m.profile('webtrade')/'.env',m.profile('backend')/'.env'}:p.write_text('WEB_PASSWORD=private-fixture\nWEB_SESSION_SECRET=stable-fixture\n');p.chmod(0o600)
    (m.CFG/'frontends.json').write_text(rev1);m.write(m.ACTIVE,r1);m.write(m.EPOCH,'e'*32);pub.ensure_key(True)
    owner=m.STATE/'owner.json';m.write(owner,{'owner':'legacy','generation':'c'*32});owner_before=owner.read_bytes()
    journal=m.STATE/'operations.jsonl';journal.touch(mode=0o600)
    # No host runtime_epoch existence or machine/boot observations in this test.
    orig_read=Path.read_text; orig_exists=Path.exists
    monkeypatch.setattr(Path,'read_text',lambda path,*a,**kw: 'systemd' if str(path)=='/proc/1/comm' else 'fixture-boot' if str(path)=='/proc/sys/kernel/random/boot_id' else orig_read(path,*a,**kw))
    monkeypatch.setattr(Path,'exists',lambda path: False if str(path)=='/run/kam-trade-backend/epoch' else orig_exists(path))
    from contextlib import contextmanager
    @contextmanager
    def maintenance(*_):events.append('lock');yield;events.append('unlock')
    blocked=[False]
    def gate(*args):
        events.append('observed-quiescence')
        if blocked[0]:raise ValueError('unfinished operation')
    variant=NS(UNITS={},fence=lambda *args:None,pre_stop=gate,maintenance=maintenance,authority=nullcontext,validate=lambda *a:None)
    monkeypatch.setitem(sys.modules,'release_variant',variant)
    monkeypatch.setattr(m,'custody_abi_source',lambda p:'same');monkeypatch.setattr(m,'empty_groups',lambda *args:None);monkeypatch.setattr(m,'check',lambda *a,**kw:None);monkeypatch.setattr(m,'attest',lambda d:None)
    monkeypatch.setattr(m,'start',lambda *_:events.append('started'));monkeypatch.setattr(m,'stop',lambda *_:events.append('stop'))
    monkeypatch.setattr(m,'render',lambda dest,roles,v,public=False:record(dest.name)); monkeypatch.setattr(m.fcntl,'flock',lambda *a:None)
    def run(action,rev):
        dest=m.BASE/'releases'/rev;monkeypatch.setattr(m,'ROOT',dest/'source');monkeypatch.setattr(m.sys,'prefix',str(dest/'product'))
        a=NS(from_deployment=m.load(m.EPOCH),action=action,revision=rev,wheelhouse=dest,cache=None,confirm_writers_fenced=True,frontends=None,initialize_pristine=False,key_file=pub.KEY,archive=pub.ARCHIVES/('1' *32+'.aesgcm' if action=='update' else '2'*32+'.aesgcm'),expected_generation=None,expected_deployment=None)
        return m.main(a,public=True)
    blocked[0]=True
    with pytest.raises(ValueError,match='unfinished'):run('update',rev2)
    assert 'stop' not in events and m.load(m.ACTIVE)==r1 and not pub.ARCHIVES.exists()
    blocked[0]=False; run('update',rev2); assert m.load(m.ACTIVE)==r2 and m.load(m.HISTORY)==r1 and events[-4:]==['lock','stop','unlock','started']
    archive,=pub.ARCHIVES.iterdir();payload=m.decode(pub.KEY,archive);assert b'private-fixture' not in archive.read_bytes() and payload['binding']['rev']==rev1
    assert 'config/frontends.json' in payload['files'] and any(k.endswith('/.env') for k in payload['files'])
    saved=m.load(m.EPOCH);m.write(m.EPOCH,'d'*32);events.clear()
    with pytest.raises(ValueError,match='rollback ownership'):run('rollback',rev1)
    assert 'stop' not in events and m.load(m.ACTIVE)==r2
    m.write(m.EPOCH,saved);run('rollback',rev1);assert m.load(m.ACTIVE)==r1 and owner.read_bytes()==owner_before and journal.read_bytes()==b''
