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
    state = {role:dict(LoadState='masked', ActiveState='inactive', SubState='dead', MainPID='0', ControlGroup='/fixture/'+role) for role in UNITS}
    for role in state:
        d = tmp_path / 'fixture' / role; d.mkdir(parents=True); (d/'cgroup.events').write_text('populated 0\n')
    assert verify_stopped(state.__getitem__, tmp_path) is True
    state['telegram']['LoadState']='loaded'
    import pytest
    with pytest.raises(RuntimeError): verify_stopped(state.__getitem__, tmp_path)
    state['telegram']['LoadState']='masked'; (tmp_path/'fixture/webtrade/cgroup.events').write_text('populated 1\n')
    with pytest.raises(RuntimeError): verify_stopped(state.__getitem__, tmp_path)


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
    with pytest.raises(RuntimeError): verify_migrated({}, tmp_path, lambda _: {'LoadState':'loaded','ActiveState':'active','MainPID':str(os.getpid())})
