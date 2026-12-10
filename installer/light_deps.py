"""Install the two pinned dependency sets into a new product revision, not Hermes."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROLES = ('product', 'worker')
PYPI = 'https://files.pythonhosted.org/'


def catalog():
    return json.loads((HERE/'public-catalog.json').read_text())


def _rows(role, data):
    """Bind the pinned name/version and wheel digest to the shipped public URL."""
    if role not in ROLES:
        raise ValueError('unknown dependency set')
    lock = HERE/'release-lock'
    release = json.loads((HERE.parent/'RELEASE.json').read_text())
    for req, wheel in zip((lock/f'{role}.lock').read_text().splitlines(),
                          (lock/f'{role}.filenames').read_text().splitlines(), strict=True):
        pin, digest = req.split(' --hash=sha256:')
        name, version = pin.split('==')
        if (not re.fullmatch('[0-9a-f]{64}', digest) or Path(wheel).name != wheel or
                not wheel.startswith(f"{name.replace('-', '_')}-{version}-")):
            raise ValueError(f'inconsistent pin: {wheel}')
        if name == 'tradecore':
            if (wheel, version, digest) != (release['wheel'], release['tradecore_version'], release['wheel_sha256']):
                raise ValueError('TradeCore manifest differs from lock')
            record = {'url': f'https://raw.githubusercontent.com/amiroo2021/tradecore/v{version}/packages/{wheel}',
                      'sha256': digest}
        else:
            record = data['archives'][wheel]
            if record['sha256'] != digest or not record['url'].startswith(PYPI):
                raise ValueError(f'catalog differs from lock: {wheel}')
        yield name, version, wheel, record


def _requirement(wheel, record, cache):
    url, digest = record['url'], record.get('source_sha256', record['sha256'])
    if cache is not None:
        cache = Path(cache).absolute()
        if (cache/wheel).is_file():
            url, digest = (cache/wheel).as_uri(), record['sha256']
        elif (cache/url.rsplit('/', 1)[-1]).is_file():
            url = (cache/url.rsplit('/', 1)[-1]).as_uri()
    return f'{url} --hash=sha256:{digest}'


def requirements(role, data, wheel_cache=None):
    return [_requirement(w, rec, wheel_cache) for _, _, w, rec in _rows(role, data)]


def _env():
    # Do not inherit pip's install target, private index, user site or pythonpath.
    env = {k: v for k, v in os.environ.items() if k in {
        'PATH', 'TMPDIR', 'HTTPS_PROXY', 'HTTP_PROXY', 'NO_PROXY', 'https_proxy', 'http_proxy', 'no_proxy',
        'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE', 'LANG', 'LC_ALL'}}
    return dict(env, PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK='1', OPENBLAS_NUM_THREADS='1')


def _base(hermes_python):
    home = Path(os.environ.get('HERMES_HOME', Path.home()/'.hermes'))
    for exe in (hermes_python, home/'hermes-agent/venv/bin/python', home/'hermes-agent/.venv/bin/python',
                '/usr/local/lib/hermes-agent/venv/bin/python', sys.executable, shutil.which('python3.11')):
        if not exe or not os.access(exe, os.X_OK):
            continue
        probe = 'import ensurepip,platform,sys,venv;sys.exit(not (sys.version_info[:2]==(3,11) and sys.implementation.name=="cpython" and sys.platform=="linux" and platform.machine()=="x86_64"))'
        if subprocess.run([exe, '-IB', '-c', probe], env=_env(), stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0:
            return exe
    raise RuntimeError('The catalog needs Linux x86-64/glibc >=2.34 and CPython 3.11 with venv and ensurepip.')


def _pip(py, *args):
    subprocess.run([py, '-IB', '-m', 'pip', '--isolated', '--disable-pip-version-check', '--no-cache-dir',
                    *args], cwd='/', env=_env(), check=True)


def prepare(prefix, hermes_python=None, *, wheel_cache=None):
    """Create *new* product/worker venvs. Never reuse or remove an existing environment."""
    root = Path(prefix).absolute()
    if root.resolve() != root:
        raise ValueError('revision prefix must not traverse symlinks')
    if any(os.path.lexists(root/r) for r in ROLES):
        raise FileExistsError('dependency destination already exists')
    base, data = _base(hermes_python), catalog()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    owned = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            reqs = Path(tmp)/'requirements.txt'
            for role in ROLES:
                dest = root/role
                dest.mkdir(mode=0o700)
                owned.append(dest)
                subprocess.run([base, '-IB', '-m', 'venv', dest], cwd='/', env=_env(), check=True)
                py = dest/'bin/python'
                # ensurepip varies by distro. Use the catalogued pip for its
                # PEP 517 switches and PEP 610 origin metadata, not Hermes' pip.
                tool = 'pip-24.0-py3-none-any.whl'
                reqs.write_text(_requirement(tool, data['archives'][tool], wheel_cache)+'\n')
                _pip(py, 'install', '--no-index', '--no-deps', '--require-hashes', '--force-reinstall', '-r', reqs)
                sets = [requirements(role, data, wheel_cache)]
                if any('.tar.gz ' in s for s in sets[0]):
                    # Three legacy, pure-Python Apex sdists. Bootstrap their backends
                    # explicitly; pip must never resolve missing build deps on a private index.
                    sets.insert(0, [_requirement(w, rec, wheel_cache) for w, rec in data['build_tools'].items()])
                for lines in sets:
                    reqs.write_text('\n'.join(lines)+'\n')
                    _pip(py, 'install', '--no-input', '--no-index', '--no-deps', '--no-build-isolation',
                         '--use-pep517', '--require-hashes', '--force-reinstall', '-r', reqs)
        return verify(root)
    except BaseException:
        for dest in owned:
            shutil.rmtree(dest)
        raise


# Run checks inside the exact target interpreter, with no caller site or credentials.
_CHECK = '''
import hashlib, json, sys, sysconfig
from pathlib import Path
from importlib import metadata
spec = json.load(sys.stdin)
site = Path(sysconfig.get_path('purelib')).resolve()
if sys.prefix == sys.base_prefix or Path(sys.prefix) != Path(spec['prefix']) or not site.is_relative_to(sys.prefix):
    raise ValueError('wrong dependency interpreter')
for name, version, hashes in spec['pins']:
    dist = metadata.distribution(name)
    if dist.version != version or dist.locate_file('').resolve() != site:
        raise ValueError('dependency version/origin mismatch: '+name)
    direct = json.loads(dist.read_text('direct_url.json') or '{}')
    if direct.get('archive_info', {}).get('hashes', {}).get('sha256') not in hashes:
        raise ValueError('archive hash mismatch: '+name)
if spec['role'] == 'worker':
    from apexomni.pc.linux_x86 import zklink_sdk
else:
    actual = {p.relative_to(site).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in (site/'tradecore').rglob('*') if p.is_file() and '__pycache__' not in p.parts}
    if actual != spec['origin']:
        raise ValueError('installed TradeCore payload differs from the wheel')
    import pysui_fastcrypto, solders.keypair, nacl.signing, hyperliquid.exchange, edgex_sdk, PIL.Image
    from lighter.signer_client import get_signer
    if not callable(get_signer().SignCreateOrder) or not callable(pysui_fastcrypto.decode_bech32):
        raise ValueError('native signer unavailable')
    from tradecore.venues import _apex_sdk
    client = _apex_sdk._Client()
    try:
        if 'create_order_v3' not in client._methods:
            raise ValueError('Apex worker readiness failed')
    finally:
        client._close()
'''


def verify(prefix):
    """Check both closures, archive provenance, installed core and native SDK readiness. No signing."""
    root, data = Path(prefix).absolute(), catalog()
    result = {r+'_python': str(root/r/'bin/python') for r in ROLES}
    origin = json.loads((HERE/'tradecore-origin.json').read_text())['files']
    for role in ('worker', 'product'):
        py = result[role+'_python']
        _pip(py, 'check')
        pins = [(n, v, [rec['sha256'], rec.get('source_sha256', rec['sha256'])]) for n,v,_,rec in _rows(role, data)]
        payload = dict(prefix=str(root/role), pins=pins, role=role, origin=origin)
        with tempfile.TemporaryDirectory() as home:
            env = dict(_env(), HOME=home, HERMES_HOME=home, TRADECORE_APEX_SDK_PYTHON=result['worker_python'])
            subprocess.run([py, '-IB', '-c', _CHECK], cwd='/', env=env, input=json.dumps(payload), text=True, check=True)
    return result
