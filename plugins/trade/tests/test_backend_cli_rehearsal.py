"""Exercise operator commands in a disposable mount namespace (never the host).

Run via the isolated runner described in UNIFIED_BACKEND.md. This file has no
standalone main and intentionally refuses a non-tmpfs runtime/state/config.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest


def test_process_cli_readonly_origins_transfer_rehearsal(tmp_path):
    # This test starts a real subprocess with the production path layout. Don't
    # infer isolation from environment variables alone. Require the runner's
    # canary mount + isolated filesystem sources, and a new empty net namespace.
    mounts=Path('/proc/self/mountinfo').read_text().splitlines()
    if not (Path('/unified-rehearsal-fixture').is_file() and all(
        any(row.split()[4]==d and ' - tmpfs ' in row for row in mounts) for d in ('/etc','/run','/var'))):
        pytest.skip('disposable rehearsal mount namespace required')
    assert Path('/proc/net/dev').read_text().splitlines()[-1].split(':')[0].strip()=='lo'
    from plugins.trade import trade_runtime_identity as identity
    assert not any(p.exists() for p in (identity.MANIFEST.parent, identity.RUNTIME, identity.STATE))
    assert Path('/usr/bin/systemctl').read_text().startswith('#!/bin/sh\n# isolated unit fixture')
    cli=[sys.executable,'-m','plugins.trade.backend_admin']
    def call(*args,success=True,program=None):
        run=subprocess.run((program or cli)+list(args), text=True,capture_output=True,timeout=10)
        assert (run.returncode==0)==success, (args,run.stderr)
        return json.loads(run.stdout) if success and run.stdout.strip() else run.stderr
    # Make an actual local commit from the code mounted by the isolation harness.
    repo=tmp_path/'release-index'; repo.mkdir(); dst=repo/'plugins/trade'; dst.mkdir(parents=True)
    import shutil
    trade=Path(identity.__file__).resolve().parent
    for p in trade.rglob('*.py'):
        rel=p.relative_to(trade)
        if 'tests' in rel.parts: continue
        target=dst/rel; target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(p,target)
    def git(*args):
        return subprocess.check_output(['git','-C',str(repo),'-c','user.name=fixture','-c','user.email=nobody@invalid',*args],text=True).strip()
    git('init','-q');git('add','plugins');git('commit','-qm','rehearsal release')
    identity.MANIFEST.parent.mkdir(mode=0o700);call('manifest','--repo',str(repo),'--revision',git('rev-parse','HEAD'),'--release-root',str(trade.parents[1]),'--out',str(identity.MANIFEST))
    env=dict(os.environ,TRADE_BACKEND_SOCKET=str(identity.RUNTIME/'trade.sock'),TRADE_BACKEND_TOKEN=str(identity.RUNTIME/'token'),WEB_PASSWORD='fixture-only',WEB_SESSION_SECRET='inert-local-fixture')
    # A fixture manager reads only these synthetic PIDs. No system bus is available.
    processes=[]
    def launch(args, **kw):
        child=subprocess.Popen(args,stderr=subprocess.PIPE,stdout=subprocess.DEVNULL,text=True,**kw); processes.append(child);return child
    def ready(path, child):
        end=time.monotonic()+10
        while time.monotonic()<end:
            if child.poll() is not None: pytest.fail(child.stderr.read())
            if path.exists(): return
            time.sleep(.02)
        pytest.fail('timeout waiting for '+str(path))
    try:
        call('init-legacy',success=False)  # no observable cgroup hierarchy
        assert not identity.STATE.exists()
        # Supply only synthetic kernel observation and manager output. No host /sys or bus.
        cg=tmp_path/'cg'; cg.mkdir(); (cg/'cgroup.controllers').touch(); (cg/'cgroup.procs').touch()
        mounts=tmp_path/'mountinfo'; mounts.write_text(f'9 1 0:2 / {cg} ro - cgroup2 cgroup rw\n')
        stage=[sys.executable,'-c', 'from pathlib import Path; from plugins.trade import backend_admin as a; '
               'check=a.verify_stopped; a.verify_stopped=lambda *x, **kw:check(*x,**kw,cgroups=Path('+repr(str(cg))+'),mountinfo=Path('+repr(str(mounts))+')); raise SystemExit(a.main())']
        call('init-legacy',program=stage,success=False)  # observable but units not masked
        Path('/run/fixture-masked').touch()
        call('init-legacy',program=stage);call('init-legacy',program=stage,success=False)
        backend=launch(cli+['serve']);ready(identity.RUNTIME/'admin.sock',backend)
        assert call('status')['live_writes'] is False
        assert 'cgroup' in call('acquire',success=False)
        backend.terminate();assert backend.wait(timeout=8)==0
        backend=launch(stage+['serve']);ready(identity.RUNTIME/'admin.sock',backend)
        call('acquire');call('enable-live',success=False)
        for name,setup,surface in (
                ('telegram','from plugins.trade.wizard import TradeWizard; from plugins.trade.tradespot_wizard import TradeSpotWizard; TradeWizard(); TradeSpotWizard()', 'telegram-spot'),
                ('webtrade','from plugins.trade.webtrade.app import create_app; app=create_app()', 'webtrade'),
                ('webtrade2','from plugins.trade.webtrade2.app import create_app; app=create_app(); assert app.state.phase2.desk is app.state.service.desk', 'webtrade2')):
            if name=='webtrade2':
                # Import one real frontend from a different release in its own process;
                # its constructor, not an operator comparing PYTHONPATH, must refuse.
                old=tmp_path/'previous-release'/'service.py';old.parent.mkdir()
                old.write_bytes((trade/'webtrade2/service.py').read_bytes()+b'\n# alternate build\n')
                boot=('import importlib.util,sys; import plugins.trade.webtrade2.phase2; '
                      'name="plugins.trade.webtrade2.service"; s=importlib.util.spec_from_file_location(name,'+repr(str(old))+'); '
                      'm=importlib.util.module_from_spec(s);sys.modules[name]=m;s.loader.exec_module(m);m.WebTrade2Service(session_secret="fixture")')
                mixed=launch([sys.executable,'-c',boot],env=env)
                assert mixed.wait(timeout=8)!=0 and 'unexpected import origin' in mixed.stderr.read()
                Path('/run/fixture-'+name).write_text(str(mixed.pid));call('enable-live',success=False)
                assert call('status')['live_writes'] is False
            bound=tmp_path/(name+'.ready')
            child=launch([sys.executable,'-c',setup+'; from pathlib import Path; Path('+repr(str(bound))+').touch(); import signal;signal.pause()'],env=env)
            Path('/run/fixture-'+name).write_text(str(child.pid));ready(bound,child);ready(identity.RUNTIME/f'{surface}.{child.pid}.origins.json',child)
        reports=call('origins');assert set(reports)==set(identity.SURFACES)
        assert call('enable-live')['mode']=='live'
        # Loss of this generation never grants authority to its replacement.
        backend.terminate(); assert backend.wait(timeout=8)==0
        successor=launch(stage+['serve']);ready(identity.RUNTIME/'admin.sock',successor)
        assert call('status')['mode']=='read-only'
        call('acquire',success=False); assert call('reclaim')['mode']=='acquired'
        call('enable-live',success=False)  # previous frontend attestations belong to the old epoch
        assert call('drain')['mode']=='draining'
        receipt=call('transfer'); assert receipt['mode']=='transferred'
        generation=receipt['legacy_generation']
        assert call('status')['live_writes'] is False
        assert json.loads((identity.STATE/'owner.json').read_text())['owner']=='legacy'
        assert (identity.STATE/'operations.jsonl').read_bytes()==b''
        call('restore-legacy',generation,program=stage,success=False)  # backend still holds process lease
        successor.terminate();assert successor.wait(timeout=8)==0
        call('restore-legacy',generation,program=stage,success=False)  # migrated frontends still alive
        for child in processes:
            if child.poll() is None: child.terminate();child.wait(timeout=8)
        call('restore-legacy','0'*32,program=stage,success=False)
        assert not Path('/run/fixture-mutations').exists()
        assert call('verify-legacy',generation,program=stage)['restored'] is False
        assert call('restore-legacy',generation,program=stage)['restored'] is True
        assert len(Path('/run/fixture-mutations').read_text().splitlines())==6
    finally:
        for child in reversed(processes):
            child.terminate()
            try: child.wait(timeout=8)
            except subprocess.TimeoutExpired: child.kill();child.wait()
        # These exact directories were absent at entry and are on private tmpfs.
        # Restore absence for other tests; keep the rehearsal evidence until namespace exit.
        for path in (identity.MANIFEST.parent, identity.RUNTIME, identity.STATE):
            if path.exists(): path.rename(path.with_name(path.name+'.rehearsal-'+tmp_path.name))
        for role in ('masked','telegram','webtrade','webtrade2','mutations'):
            Path('/run/fixture-'+role).unlink(missing_ok=True)
