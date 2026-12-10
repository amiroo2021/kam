"""Offline installer controls; synthetic artifacts and dependency failures, no native calls or manager."""
from hashlib import sha256
from pathlib import Path
import sys
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import release_provision as p
import release_signer as signer


@pytest.fixture
def cache(tmp_path, monkeypatch):
    roots, spec = {}, {}
    for role, name in [('product', 'example-1-py3-none-any.whl'), ('worker', 'worker-1-py3-none-any.whl'),
                       ('gateway', 'gateway.tar.gz'), ('bootstrap', p.PIP)]:
        roots[role] = tmp_path / role; roots[role].mkdir()
        sample = ('inert:' + role).encode()
        (roots[role] / name).write_bytes(sample); spec[role] = {name: sha256(sample).hexdigest()}
    # Isolate manifest content; filesystem ownership and digest checks remain real.
    monkeypatch.setattr(p, 'manifest', lambda: {r: dict(v) for r,v in spec.items()})
    return roots, spec, tmp_path / 'house'


def test_copy_readback_no_links_or_overwrite(cache):
    roots, spec, out = cache
    assert p.prepare(spec, roots) == dict.fromkeys(roots, 1) and not out.exists()
    p.prepare(spec, roots, out)
    assert p.inspect_house(out) == out / 'bootstrap' / p.PIP
    for role, names in spec.items():
        name, = names
        assert (out / role / name).stat().st_ino != (roots[role] / name).stat().st_ino
    with pytest.raises(FileExistsError): p.prepare(spec, roots, out)


@pytest.mark.parametrize('role', ['product', 'worker', 'gateway', 'bootstrap'])
def test_modified_artifact_refuses_before_copy(cache, role):
    roots, spec, out = cache
    name, = spec[role]; (roots[role] / name).write_bytes(b'incorrect')
    with pytest.raises(ValueError, match='digest/type'): p.prepare(spec, roots, out)
    assert not out.exists()


def test_missing_worker(cache):
    roots, spec, out = cache
    (roots['worker'] / next(iter(spec['worker']))).unlink()
    with pytest.raises(FileNotFoundError): p.prepare(spec, roots, out)
    assert not out.exists()


def test_extra_or_symlink_refused(cache):
    roots, spec, out = cache; p.prepare(spec, roots, out)
    extra = out / 'worker/other.whl'; extra.touch()
    with pytest.raises(ValueError, match='membership'): p.inspect_house(out)
    extra.unlink(); f = out / 'bootstrap' / p.PIP; f.unlink(); f.symlink_to(roots['bootstrap'] / p.PIP)
    with pytest.raises(ValueError, match='unsafe path'): p.inspect_house(out)


def test_signer_missing_or_corrupt_before_load(tmp_path):
    with pytest.raises(FileNotFoundError): signer.verify_signer(tmp_path)
    binary = tmp_path / signer.LIGHTER; binary.parent.mkdir(parents=True); binary.write_bytes(b'inert fixture')
    with pytest.raises(ValueError, match='binary differs'): signer.verify_signer(tmp_path)


@pytest.mark.parametrize('cmd', ['install', 'update'])
@pytest.mark.parametrize('valid', [True, False])
@pytest.mark.parametrize('assemble', [True, False])
def test_install_update_dispatch_requires_verified_stage(cache, monkeypatch, cmd, valid, assemble):
    import release_manage as manage
    from types import SimpleNamespace
    from contextlib import ExitStack
    roots, spec, house = cache
    if not assemble: p.prepare(spec, roots, house)
    if not valid: ((roots['worker'] if assemble else house/'worker') / next(iter(spec['worker']))).write_bytes(b'changed')
    base = house.parent / 'state'; base.mkdir(); marker = base / 'marker'; marker.write_text('private-release-prep:guest-id')
    revision = '1' * 40; dest = base / 'releases' / revision; calls = []
    read = Path.read_text
    def synthetic_read(self, *args, **kwargs):
        if str(self) == '/proc/1/comm': return 'systemd'
        if str(self) == '/etc/machine-id': return 'guest-id'
        return read(self, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', synthetic_read)
    monkeypatch.setattr(manage, 'args', lambda: SimpleNamespace(action=cmd, revision=revision, wheelhouse=house, cache=house.parent if assemble else None, confirm_writers_fenced=True,key_file=base/'key',archive=base/'backup',initialize_pristine=False))
    monkeypatch.setattr(manage, 'BASE', base); monkeypatch.setattr(manage, 'load', lambda f: None)
    monkeypatch.setattr(manage, 'private_dir', lambda path: None); monkeypatch.setattr(manage, 'run', lambda *args: 'kvm')
    monkeypatch.setattr(manage, 'trusted', lambda path: marker); monkeypatch.setattr(manage.os, 'geteuid', lambda: 0)
    def bound(path, rev):
        assert path == manage.ROOT and rev == revision; calls.append('bound')
    monkeypatch.setattr(manage,'bound',bound)
    def stage(rev, path):
        calls.append('stage'); assert rev == revision; p.inspect_house(path); return dest
    monkeypatch.setattr(manage, 'stage', stage)
    monkeypatch.setattr(manage, 'attest', lambda path: calls.append(('attest', path)))
    def execve(path, argv, env):
        assert path == dest / 'product/bin/python' and argv[1:3] == ['-IB', str(dest/'source/installer/release_manage.py')]
        calls.append('reexec'); raise StopIteration()
    monkeypatch.setattr(manage.os, 'execve', execve)
    # Fence the test to its own temp fd; main normally closes this lock on exec.
    import os
    open_fd, close_fd, umask = os.open, os.close, os.umask
    old_mask = umask(0o077)
    with ExitStack() as stack:
        stack.callback(umask, old_mask)
        def open_local(path, flags):
            assert path == base; fd = open_fd(path, flags); stack.callback(close_fd, fd); return fd
        monkeypatch.setattr(manage.os, 'open', open_local)
        if valid:
            with pytest.raises(StopIteration): manage.main()
            assert calls == (['bound'] if assemble else []) + ['stage', ('attest', dest), 'reexec']
        else:
            with pytest.raises(ValueError, match='digest/type'): manage.main()
            assert calls == (['bound'] if assemble else ['stage'])


def test_release_manifest():
    spec = p.manifest(); assert {r: len(v) for r,v in spec.items()} == {'product':106,'worker':74,'bootstrap':1,'gateway':1}
    assert spec['product']['tradecore-0.1.0a5-py3-none-any.whl'] == p.CORE[1]
    assert any(k.startswith('pysui_fastcrypto-') for k in spec['product'])
    assert any(k.startswith('lighter_sdk-') for k in spec['product'])
    assert not any(k.startswith('apexomni-') for k in spec['product'])
    assert any(k.startswith('apexomni-') for k in spec['worker'])
