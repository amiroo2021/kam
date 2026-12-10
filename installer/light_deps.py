"""Install or reuse a verified pair of release environments, never Hermes itself."""
import base64
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile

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


def product_name():
    return json.loads((HERE.parent/'RELEASE.json').read_text())['product']


def _trusted(path, *, links=False, depth=0):
    """Walk from / down: never traverse an untrusted directory or unchecked link."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts or depth > 16:
        raise ValueError(f'unsafe dependency path: {path}')
    current = Path('/')
    for part in path.parts[1:]:
        current /= part
        st = current.lstat()
        if st.st_uid not in (0, os.geteuid()):
            raise ValueError(f'foreign owner: {current}')
        if stat.S_ISLNK(st.st_mode):
            if not links:
                raise ValueError(f'unexpected dependency symlink: {current}')
            current = _trusted(current.parent/current.readlink(), links=True, depth=depth+1)
        elif st.st_mode & 0o022 and not (stat.S_ISDIR(st.st_mode) and st.st_mode & stat.S_ISVTX and current != path):
            raise ValueError(f'writable dependency path: {current}')
    return current


def _release_path(root):
    return (root.parent.name == 'releases' and root.parent.parent.name == product_name()
            and re.fullmatch('[0-9a-f]{40}', root.name))


def _pair_source(root, source):
    base = root.parent.parent
    if not (_release_path(root) and ((source.parent == root.parent and _release_path(source)) or
            (source.parent == base/'envs' and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', source.name)))):
        raise ValueError('not a dependency pair under this product’s releases/<sha> or envs/<name>')
    for role in ROLES:
        if not _trusted(source/role).is_dir():
            raise ValueError(f'missing {role} environment')


def _base(hermes_python=None, *, expected=None):
    home = Path(os.environ.get('HERMES_HOME', Path.home()/'.hermes'))
    for exe in (hermes_python, home/'hermes-agent/venv/bin/python', home/'hermes-agent/.venv/bin/python',
                '/usr/local/lib/hermes-agent/venv/bin/python', sys.executable, '/usr/bin/python3.11',
                '/usr/local/bin/python3.11', shutil.which('python3.11')):
        if not exe:
            continue
        try:
            exe = _trusted(Path(exe), links=True)
        except (OSError, ValueError):
            continue
        if (expected is not None and exe != expected) or not os.access(exe, os.X_OK):
            continue
        probe = 'import ensurepip,os,platform,sys,sysconfig,venv;sys.exit(not (sys.version_info[:2]==(3,11) and sys.implementation.name=="cpython" and sys.platform=="linux" and platform.machine()=="x86_64" and sysconfig.get_config_var("SOABI")=="cpython-311-x86_64-linux-gnu" and tuple(map(int,os.confstr("CS_GNU_LIBC_VERSION").split()[1].split("."))) >= (2,34)))'
        if subprocess.run([exe, '-ISB', '-c', probe], env=_env(), stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0:
            return exe
    if expected is not None:
        raise ValueError(f'unapproved dependency interpreter: {expected}')
    raise RuntimeError('The catalog needs Linux x86-64/glibc >=2.34 and CPython 3.11 with venv and ensurepip.')


def _pip(py, *args):
    subprocess.run([py, '-IB', '-m', 'pip', '--isolated', '--disable-pip-version-check', '--no-cache-dir',
                    *args], cwd='/', env=_env(), check=True)


def prepare(prefix, hermes_python=None, *, wheel_cache=None, reuse_from=None):
    """Link a verified immutable pair in place, or provision a new pair at final paths."""
    root = Path(prefix).absolute()
    ancestor = root
    while not os.path.lexists(ancestor):
        ancestor = ancestor.parent
    _trusted(ancestor)
    if '..' in root.parts:
        raise ValueError('unsafe revision prefix')
    if any(os.path.lexists(root/r) for r in ROLES):
        raise FileExistsError('dependency destination already exists')
    if _release_path(root):
        _trusted(root)
        sources = ([Path(reuse_from)] if reuse_from else []) + sorted(
            p for p in root.parent.iterdir() if p != root and re.fullmatch('[0-9a-f]{40}', p.name))
        for source in dict.fromkeys(sources):
            links = []
            accepted = False
            try:
                # A prior release can already use an operator-provided pair. Flatten only
                # the exact same-product link shape accepted by verify(), never a link chain.
                if _release_path(source) and source.parent == root.parent:
                    source = _pair(source)
                _pair_source(root, source)
                for role in ROLES:
                    link = root/role
                    link.symlink_to(source/role, target_is_directory=True)
                    links.append(link)
                # Check through the exact interpreter paths that will serve this release.
                result = verify(root)
                accepted = True
            except Exception as exc:
                # Malformed/incompatible candidates are optional, not an install failure.
                print(f'Cannot reuse {source}: {exc}', flush=True)
            finally:
                if not accepted:
                    for link in links:
                        link.unlink()
            if accepted:
                print(f'Reusing verified product + Apex worker at {source}; retain that pair.', flush=True)
                return result
    print('No reusable verified pair; installing both pinned environments fresh.', flush=True)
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


def _pair(root):
    _trusted(root)
    linked = [r for r in ROLES if (root/r).is_symlink()]
    if not linked:
        return root
    if any((root/r).lstat().st_uid not in (0, os.geteuid()) for r in linked):
        raise ValueError('foreign dependency link owner')
    source = (root/linked[0]).readlink().parent
    if len(linked) != len(ROLES) or any((root/r).readlink() != source/r for r in ROLES):
        raise ValueError('mixed or redirected dependency pair')
    _pair_source(root, source)
    return source


def _audit(env, base):
    _trusted(env)
    allowed = {env/'bin'/p for p in ('python', 'python3', 'python3.11')}
    for p in env.rglob('*'):
        st = p.lstat()
        if st.st_uid not in (0, os.geteuid()):
            raise ValueError(f'foreign dependency file: {p}')
        if stat.S_ISLNK(st.st_mode):
            if p == env/'lib64' and p.readlink() == Path('lib'):
                continue
            if p in allowed and _trusted(p, links=True) == base:
                continue
            raise ValueError(f'unsafe dependency symlink: {p}')
        if (st.st_mode & 0o022 or not (stat.S_ISDIR(st.st_mode) or
                (stat.S_ISREG(st.st_mode) and st.st_nlink == 1))):
            raise ValueError(f'unsafe dependency file: {p}')
    exe = env/'bin/python'
    if _trusted(exe, links=True) != base:
        raise ValueError(f'unexpected base interpreter: {exe}')
    # A copied venv may still import successfully while its installed CLI scripts run
    # another release. Accept only in-place launchers, including pip’s long-path form.
    for script in (env/'bin').iterdir():
        if script in allowed or script.name in {'activate','activate.csh','activate.fish','Activate.ps1'}:
            continue
        with script.open('rb') as stream:
            header = stream.readline(4096).rstrip()
            wrapper = stream.readline(4096) if header == b'#!/bin/sh' else b''
        interpreters = [os.fsencode(p) for p in allowed if p.is_symlink()]
        if not any(header == b'#!' + py or (header == b'#!/bin/sh' and
                   wrapper.strip() == b"'''exec' " + py + b' "$0" "$@"') for py in interpreters):
            raise ValueError(f'unexpected or relocated venv script: {script}')
    cfg = {}
    for line in (env/'pyvenv.cfg').read_text().splitlines():
        key, value = line.split(' = ', 1)
        if key not in {'home', 'version', 'executable', 'command', 'prompt', 'include-system-site-packages'} or key in cfg:
            raise ValueError(f'ambiguous venv configuration: {env}')
        cfg[key] = value
    if (cfg.get('include-system-site-packages') != 'false' or
            not re.fullmatch(r'3\.11\.[0-9]+', cfg.get('version','')) or
            _trusted(Path(cfg.get('home', '')), links=True) != base.parent or
            _trusted(Path(cfg.get('executable', '')), links=True) != base):
        raise ValueError(f'unsafe venv configuration: {env}')


def _norm(name):
    return re.sub(r'[-_.]+', '-', name.lower())


def _inventory(site, required, optional, bundled):
    # Inspect as data, before pip, site .pth processing or native imports. An
    # installed RECORD and PEP 610 receipt are evidence only in an admin-owned tree.
    seen, files = set(), {}
    env = site.parents[2]
    for dist in metadata.distributions(path=[str(site)]):
        name = _norm(dist.metadata['Name'] or '')
        if name in seen or name not in required.keys() | optional.keys():
            raise ValueError(f'unexpected distribution: {name}')
        seen.add(name)
        version, hashes = (required if name in required else optional)[name]
        direct = json.loads(dist.read_text('direct_url.json') or '{}')
        digest = direct.get('archive_info', {}).get('hashes', {}).get('sha256')
        if not direct and bundled and (name == 'pip' or (name == 'setuptools' and name not in required)):
            # Older ensurepip seeds have no PEP 610 receipt. Validate installed
            # payload against the base’s wheel; pip must match the catalog hash too.
            if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)+', dist.version):
                raise ValueError(f'invalid bootstrap {name} version')
            wheel = bundled/f'{name}-{dist.version}-py3-none-any.whl'
            if not wheel.exists():  # Debian splits the base interpreter’s ensurepip wheels.
                wheel = Path('/usr/share/python-wheels')/wheel.name
            wheel = _trusted(wheel)
            if name in required and (dist.version != version or hashlib.sha256(wheel.read_bytes()).hexdigest() not in hashes):
                raise ValueError(f'bootstrap archive hash mismatch: {name}')
            with zipfile.ZipFile(wheel) as z:
                for member in z.namelist():
                    if member.endswith(('/', '.dist-info/RECORD')):
                        continue
                    if not (site/member).is_file() or (site/member).read_bytes() != z.read(member):
                        raise ValueError(f'modified ensurepip {name} payload')
        elif dist.version != version or digest not in hashes:
            raise ValueError(f'version or archive hash mismatch: {name}')
        if not dist.files:
            raise ValueError(f'missing installed RECORD: {name}')
        for item in dist.files:
            path = Path(os.path.normpath(site/item))
            if not path.is_relative_to(env):
                raise ValueError(f'RECORD outside venv: {item}')
            if path.suffix == '.pyc' and path.parent.name == '__pycache__':
                continue
            h = item.hash
            if not h and not (path.name == 'RECORD' and path.parent.name.endswith('.dist-info')):
                raise ValueError(f'missing RECORD hash: {item}')
            if h and h.mode != 'sha256':
                raise ValueError(f'unsupported RECORD hash: {item}')
            files.setdefault(path, set()).update([h.value] if h else [])
    if required.keys() - seen:
        raise ValueError('missing pinned distributions: '+', '.join(sorted(required.keys()-seen)))
    for path, hashes in files.items():
        if not path.is_file():
            raise ValueError(f'missing installed file: {path}')
        if hashes:
            with path.open('rb') as f:
                digest = hashlib.file_digest(f, 'sha256').digest()
            if base64.urlsafe_b64encode(digest).decode().rstrip('=') not in hashes:
                raise ValueError(f'installed file hash mismatch: {path}')
    for p in site.rglob('*'):
        if p.is_file() and p not in files:
            if p.suffix == '.pyc' and p.parent.name == '__pycache__' and (p.parent.parent/(p.name.split('.')[0]+'.py')).is_file():
                continue
            raise ValueError(f'unrecorded installed payload: {p}')


# Run checks inside the exact target interpreter, with no caller site or credentials.
_CHECK = '''
import hashlib, json, os, platform, sys, sysconfig
from pathlib import Path
from importlib import metadata
spec = json.load(sys.stdin)
site = Path(sysconfig.get_path('purelib')).resolve()
if sys.prefix == sys.base_prefix or Path(sys.prefix) != Path(spec['prefix']) or site != Path(spec['site']):
    raise ValueError('wrong dependency interpreter')
if (sys.implementation.name != 'cpython' or sys.version_info[:2] != (3,11) or sys.platform != 'linux'
        or platform.machine() != 'x86_64' or sysconfig.get_config_var('SOABI') != 'cpython-311-x86_64-linux-gnu'
        or tuple(map(int, os.confstr('CS_GNU_LIBC_VERSION').split()[1].split('.'))) < (2,34)):
    raise ValueError('wrong dependency interpreter ABI')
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
    source = _pair(root)
    base = _base(sys.executable, expected=_trusted(source/'product/bin/python', links=True))
    for role in ROLES:
        env = source/role
        _audit(env, base)
        required = {_norm(n):(v, {rec['sha256'],rec.get('source_sha256',rec['sha256'])})
                    for n,v,_,rec in _rows(role,data)}
        required['pip'] = ('24.0',{data['archives']['pip-24.0-py3-none-any.whl']['sha256']})
        optional = {_norm(w.split('-')[0]):(w.split('-')[1],{rec['sha256']}) for w,rec in data['build_tools'].items()
                    if (role == 'worker' or w.startswith('setuptools-'))}
        _inventory(env/'lib/python3.11/site-packages', required, optional,
                   base.parent.parent/'lib/python3.11/ensurepip/_bundled')
    for role in ('worker', 'product'):
        py = result[role+'_python']
        _pip(py, 'check')
        pins = [(n, v, [rec['sha256'], rec.get('source_sha256', rec['sha256'])]) for n,v,_,rec in _rows(role, data)]
        payload = dict(prefix=str(root/role), site=str(source/role/'lib/python3.11/site-packages'),
                       pins=pins, role=role, origin=origin)
        with tempfile.TemporaryDirectory() as home:
            env = dict(_env(), HOME=home, HERMES_HOME=home, TRADECORE_APEX_SDK_PYTHON=result['worker_python'])
            probe = subprocess.run([py, '-IB', '-c', _CHECK], cwd='/', env=env,
                                   input=json.dumps(payload), text=True, capture_output=True, timeout=120)
            if probe.returncode:
                reason = probe.stderr.strip().splitlines() or [f'exit {probe.returncode}']
                raise ValueError(f'{role} readiness refused: {reason[-1]}')
    return result
