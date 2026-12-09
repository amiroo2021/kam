"""Offline cutover tooling: these tests must never query the host service manager."""
import os
from pathlib import Path
import subprocess
import sys


def test_backend_entrypoint_and_unit_really_exist():
    repo = Path(__file__).resolve().parents[3]
    run = subprocess.run([sys.executable, '-m', 'plugins.trade.backend_admin', '--help'], cwd=repo, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    for name in ('serve', 'manifest', 'acquire', 'enable-live', 'drain', 'status', 'reconcile', 'transfer', 'origins'):
        assert name in run.stdout
    text = (repo / 'installer/systemd/kam-trade-backend.service').read_text()
    for part in ('-m plugins.trade.backend_admin serve', 'UMask=0077', 'RuntimeDirectory=kam-trade-backend', 'StateDirectory=kam-trade-backend'):
        assert part in text


def test_fence_requires_mask_and_empty_cgroup_for_every_legacy_unit(tmp_path):
    from plugins.trade.backend_admin import UNITS, verify_stopped
    mountinfo=tmp_path/'mountinfo';mountinfo.write_text(f'9 1 0:2 / {tmp_path} ro - cgroup2 cgroup rw\n')
    for prop in ('cgroup.controllers','cgroup.procs'): (tmp_path/prop).touch()
    state = {role:dict(LoadState='masked', ActiveState='inactive', SubState='dead', MainPID='0', ControlGroup='') for role in UNITS}
    for role in state:
        d = tmp_path / 'fixture' / UNITS[role][1]; d.mkdir(parents=True); (d/'cgroup.events').write_text('populated 0\n')
    assert verify_stopped(state.__getitem__, tmp_path, mountinfo) is True
    state['telegram']['LoadState']='loaded'
    import pytest
    with pytest.raises(RuntimeError): verify_stopped(state.__getitem__, tmp_path, mountinfo)
    state['telegram']['LoadState']='masked'; (tmp_path/'fixture/webtrade.service/cgroup.events').write_text('populated 1\n')
    with pytest.raises(RuntimeError): verify_stopped(state.__getitem__, tmp_path, mountinfo)


def test_masked_units_require_observable_cgroup_v2_even_if_manager_returns_empty(tmp_path):
    from plugins.trade.backend_admin import verify_stopped
    import pytest
    def stopped(_):
        return dict(LoadState='masked', ActiveState='inactive', SubState='dead', MainPID='0', ControlGroup='')
    # /sys is not mounted in the isolated test runner; tmp_path is not cgroup2.
    with pytest.raises(RuntimeError,match='cgroup'):
        verify_stopped(stopped, tmp_path)


def test_loaded_code_not_just_file_and_config(tmp_path, monkeypatch):
    from plugins.trade import trade_client
    from plugins.trade import trade_runtime_identity as identity
    import pytest
    tree=Path(trade_client.__file__).resolve().parents[2]
    modules={'plugins.trade.trade_client':identity.blob_id(Path(trade_client.__file__).read_bytes())}
    manifest={'revision':'a'*40,'root':str(tree),'modules':modules}
    assert identity.measure(manifest, {'plugins.trade.trade_client':'SocketTradeClient.execute'})['revision']=='a'*40
    monkeypatch.setattr(trade_client.SocketTradeClient, 'execute', lambda *args: None)
    with pytest.raises(RuntimeError): identity.measure(manifest, {'plugins.trade.trade_client':'SocketTradeClient.execute'})


def test_absent_identity_report_never_counts_as_migrated(tmp_path):
    from plugins.trade.backend_admin import verify_migrated
    import pytest
    with pytest.raises(RuntimeError):
        verify_migrated({}, tmp_path, lambda _: {'LoadState':'loaded','ActiveState':'active','MainPID':str(os.getpid())})


def test_manifest_is_from_exact_git_commit_not_working_copy(tmp_path):
    import json
    from plugins.trade.trade_runtime_identity import blob_id
    repo=tmp_path/'source'; src=repo/'plugins/trade/probe.py'; src.parent.mkdir(parents=True); src.write_bytes(b'x=1\n')
    def git(*args):
        return subprocess.check_output(['git','-C',str(repo),'-c','user.name=test','-c','user.email=none@invalid',*args], text=True).strip()
    git('init','-q');git('add','plugins/trade/probe.py');git('commit','-qm','fixture');rev=git('rev-parse','HEAD');src.write_bytes(b'x=2\n')
    out=tmp_path/'build.json'
    subprocess.run([sys.executable,'-m','plugins.trade.backend_admin','manifest','--repo',str(repo),'--revision',rev,'--release-root',str(repo),'--out',str(out)],check=True)
    obj=json.loads(out.read_text()); assert obj['modules']['plugins.trade.probe']==blob_id(b'x=1\n');assert obj['revision']==rev
    assert (out.stat().st_mode & 0o777)==0o600
