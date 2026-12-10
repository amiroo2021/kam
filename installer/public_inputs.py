"""Public bootstrap, exported verbatim from TradeCore release-tools (not the runtime wheel)."""
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
import zipfile

OWNER = 'amiroo2021'
CORE = 'tradecore-0.1.0a6-py3-none-any.whl'
CORE_HASH = 'f80187704a0306ce367d7f4265df6e60e582bd7adfe8aca3ebe210ca10bb68e7'
TARGET = 'linux-x86_64-cp311-release-v1'
HOSTS = {'github.com', 'release-assets.githubusercontent.com',
         'codeload.github.com', 'files.pythonhosted.org'}
ENV = {'HOME': '/nonexistent', 'PATH': '/usr/bin:/bin', 'LC_ALL': 'C',
       'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0',
       'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_OPTIONAL_LOCKS': '0', 'GIT_ALLOW_PROTOCOL': 'https'}
LIMIT = 128 * 1024 * 1024


def require(ok, message):
    if not ok:
        raise ValueError(message)


def product_name(product):
    require(product in ('kam', 'unitrade'), 'unknown product')
    return product


def allowed(url):
    p = urllib.parse.urlsplit(url)
    require(p.scheme == 'https' and p.netloc in HOSTS and not p.fragment,
            'input URL is not an approved HTTPS origin')
    return url


class Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Only GitHub asset delivery may redirect, never to a different registry or plain HTTP.
        require(urllib.parse.urlsplit(req.full_url).hostname == 'github.com' and
                urllib.parse.urlsplit(allowed(newurl)).hostname == 'release-assets.githubusercontent.com',
                'unexpected release redirect')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def transfer(url, output, limit=LIMIT):
    request = urllib.request.Request(allowed(url), headers={'User-Agent': 'product-release/1'})
    opener = urllib.request.build_opener(Redirect())
    with opener.open(request, timeout=60) as response:
        require(response.status == 200, 'incomplete HTTPS response')
        length = response.headers.get('Content-Length')
        if length is not None:
            require(0 <= int(length) <= limit, 'unexpected input size')
        count = 0
        while chunk := response.read(1024 * 1024):
            count += len(chunk)
            require(count <= limit, 'input size limit exceeded')
            output.write(chunk)
        require(length is None or count == int(length), 'truncated input')


def remote_git(repo, prefix, command, *args):
    """Use only the canonical owner remote. Existing SSH authentication is optional for public reads."""
    require(repo in ('tradecore', 'kam', 'unitrade'), 'unknown release repository')
    for proto, url in [('ssh', f'git@github.com:{OWNER}/{repo}.git'),
                       ('https', f'https://github.com/{OWNER}/{repo}.git')]:
        env = dict(ENV, GIT_ALLOW_PROTOCOL=proto)
        if proto == 'ssh':
            env['GIT_SSH_COMMAND'] = '/usr/bin/ssh -oBatchMode=yes -oForwardAgent=no -oStrictHostKeyChecking=yes -oUpdateHostKeys=no -oConnectTimeout=5'
            if os.environ.get('SSH_AUTH_SOCK'): env['SSH_AUTH_SOCK'] = os.environ['SSH_AUTH_SOCK']
        result = subprocess.run(['/usr/bin/git','-c','core.hooksPath=/dev/null','-c','http.followRedirects=false',
                                 *prefix, *command, url, *args], cwd='/', env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
        if not result.returncode: return result.stdout
    raise ValueError('cannot read canonical Git repository: ' + repo)


def git_tags(repo):
    refs = dict((ref, sha) for sha, ref in (line.split('\t') for line in
                remote_git(repo, [], ['ls-remote', '--tags'], 'refs/tags/v0.1.0a*').splitlines()))
    result = {}
    for ref, sha in refs.items():
        if re.fullmatch(r'refs/tags/v0\.1\.0a[1-9][0-9]{0,5}', ref):
            commit = refs.get(ref + '^{}', sha)
            require(re.fullmatch('[0-9a-f]{40}', commit), 'invalid release ref')
            result[ref.split('/')[-1]] = commit
    return result


def fetch_exact(repo, revision, directory):
    require(re.fullmatch('[0-9a-f]{40}', revision), 'invalid release commit')
    remote_git(repo, ['-C', directory], ['fetch','--quiet','--depth=1','--no-tags'], revision)
    require(git('-C', directory,'rev-parse','FETCH_HEAD^{commit}') == revision, 'fetched commit mismatch')


def git_file(repo, rev, filename):
    with tempfile.TemporaryDirectory() as tmp:
        git('init','--quiet','--bare','--template=',tmp)
        fetch_exact(repo, rev, tmp)
        return subprocess.check_output(['/usr/bin/git','-C',tmp,'cat-file','blob',rev+':'+filename], env=ENV)


def git_manifest(repo, rev):
    return json.loads(git_file(repo, rev, 'RELEASE.json'))


def select_revision(product, checkout):
    repo = product_name(product)
    require(sys.platform == 'linux' and platform.machine() == 'x86_64' and sys.version_info[:2] == (3, 11),
            'requires Linux x86-64 and CPython 3.11')
    tags = git_tags(repo)
    for tag in sorted(tags, key=lambda s:int(s.split('a')[-1]), reverse=True):
        if int(tag.split('a')[-1]) < 6: continue
        rev = tags[tag]
        manifest = git_manifest(repo, rev)
        require(manifest['product'] == repo and manifest['release_series'] == tag[1:], 'tag/manifest mismatch')
        if manifest.get('target') == TARGET and manifest['wheel_sha256'] == CORE_HASH:
            return rev
    raise ValueError('no compatible version tag')


def admin(path):
    p = Path(path)
    require(p.is_absolute() and p.resolve(strict=True) == p, 'unsafe bootstrap directory')
    for a in (p, *p.parents):
        s = a.stat()
        require(s.st_uid == 0 and not s.st_mode & 0o022, 'bootstrap directory must be admin-controlled')
    return p


def git(*args):
    return subprocess.check_output(['/usr/bin/git', '-c', 'core.hooksPath=/dev/null', '-c',
                                    'protocol.allow=never', '-c', 'protocol.https.allow=always', *args],
                                   env=ENV, stdin=subprocess.DEVNULL, text=True).strip()


def clean(path, revision):
    admin(path)
    require(re.fullmatch('[0-9a-f]{40}', revision) and git('-C', path, 'rev-parse', 'HEAD') == revision and
            not git('-C', path, 'status', '--porcelain=v1', '--untracked-files=all', '--ignored'),
            'selected checkout is not the exact clean approved revision')
    # Status alone can be fooled by assume-unchanged/skip-worktree, clean filters or stat cache.
    # This release ABI has only regular files. Hash the real on-disk blobs, not the index.
    records = subprocess.check_output(['/usr/bin/git', '-C', path, 'ls-tree', '-rz', '--full-tree', revision],
                                      env=ENV, stdin=subprocess.DEVNULL)
    for row in records.rstrip(b'\0').split(b'\0'):
        info, raw = row.split(b'\t', 1)
        mode, kind, digest = info.split()
        target = admin(Path(path) / os.fsdecode(raw))
        require(kind == b'blob' and mode in (b'100644', b'100755') and target.is_file() and
                bool(target.stat().st_mode & 0o100) == (mode == b'100755'), 'product tree type/mode mismatch')
        data = target.read_bytes()
        actual = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest().encode()
        require(actual == digest, 'product tree bytes differ from approved commit')


def materialize_checkout(product, revision, destination):
    """Never pull into an existing clone. Caller first obtains revision from select_revision."""
    destination = Path(destination)
    admin(destination.parent)
    require(re.fullmatch('[0-9a-f]{40}', revision), 'invalid product revision')
    destination.mkdir(mode=0o700)
    git('init', '--quiet', '--template=', destination)
    fetch_exact(product_name(product), revision, destination)
    git('-C', destination, 'checkout', '--quiet', '--detach', revision)
    clean(destination, revision)
    return destination


def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def download(record, directory):
    digest = record['sha256']
    require(re.fullmatch('[a-f0-9]{64}', digest), 'invalid archive pin')
    target = directory / digest
    if not target.exists():
        with target.open('xb') as f:
            transfer(record['url'], f)
    require(sha(target) == digest, 'downloaded archive digest mismatch')
    return target


def gateway(archive, spec, output):
    # Emit only independently locked regular members, never extract upstream paths.
    prefix = 'hermes-agent-' + spec['commit'] + '/'
    members = spec['members']
    with tarfile.open(archive, 'r:gz') as src:
        rows = {}
        for m in src:
            if not m.name.startswith(prefix):
                continue
            name = m.name[len(prefix):]
            if name in members:
                require(m.isfile() and name not in rows and not Path(name).is_absolute() and
                        '..' not in Path(name).parts, 'invalid gateway member')
                rows[name] = m
        require(rows.keys() == members.keys(), 'upstream gateway member set differs')
        with output.open('xb') as f, gzip.GzipFile(filename='', mode='wb', fileobj=f, mtime=0, compresslevel=9) as gz, \
                tarfile.open(mode='w', fileobj=gz, format=tarfile.USTAR_FORMAT) as out:
            for name in sorted(rows):
                f = src.extractfile(rows[name])
                if f is None:
                    raise ValueError('missing gateway member bytes')
                with f:
                    data = f.read()
                require(hashlib.sha256(data).hexdigest() == members[name], 'gateway member digest mismatch')
                item = tarfile.TarInfo(name)
                item.size, item.mode, item.mtime = len(data), 0o644, 1700000000
                out.addfile(item, io.BytesIO(data))
    require(sha(output) == spec['sha256'], 'derived gateway digest mismatch')


def unpack_regular(archive, directory, python_only=False):
    with tarfile.open(archive, 'r:gz') as src:
        for member in src:
            name = Path(member.name)
            require(not name.is_absolute() and '..' not in name.parts, 'unsafe source archive')
            if python_only:
                # The isolated interpreter needs only the actual binary, shared library and stdlib.
                if not (member.name in ('python/bin/python3.11', 'python/lib/libpython3.11.so.1.0') or
                        member.name.startswith('python/lib/python3.11/')) or not member.isfile():
                    continue
            elif member.isdir():
                continue
            require(member.isfile(), 'unexpected non-regular source member')
            path = directory / name
            path.parent.mkdir(exist_ok=True, parents=True)
            srcfile = src.extractfile(member)
            if srcfile is None:
                raise ValueError('missing source member bytes')
            with srcfile, path.open('xb') as f:
                shutil.copyfileobj(srcfile, f)
            if python_only:
                path.chmod(0o700 if member.name == 'python/bin/python3.11' else 0o600)
            else:
                # Retain the measured sdist read/execute bits, not group/world write or special bits.
                path.chmod(0o600 | (member.mode & (0o755 if member.mode & 0o100 else 0o644)))


def build_tools(catalog, tmp):
    root = tmp / 'tools'
    root.mkdir()
    unpack_regular(download(catalog['build_python'], tmp), tmp, python_only=True)
    for name, record in catalog['build_tools'].items():
        with zipfile.ZipFile(download(record, tmp)) as wheel:
            for member in wheel.infolist():
                path = Path(member.filename)
                require(not path.is_absolute() and '..' not in path.parts, 'unsafe tool wheel')
                wheel.extract(member, root)
    return root


def build_sdist(archive, name, tmp, tools, output):
    with tempfile.TemporaryDirectory(dir=tmp) as scratch:
        work = Path(scratch)
        tree, dist = work / 'tree', work / 'dist'
        tree.mkdir(); dist.mkdir()
        unpack_regular(archive, tree)
        [src] = tree.iterdir()
        require(src.is_dir(), 'invalid source root')
        # No host home, worktree, credentials, network, writeable system paths or capabilities.
        cmd = ['/usr/bin/bwrap', '--unshare-all', '--new-session', '--die-with-parent', '--clearenv',
               '--cap-drop', 'ALL', '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp', '--dir', '/home/build',
               '--ro-bind', '/usr/lib', '/usr/lib', '--ro-bind', '/usr/lib64', '/usr/lib64',
               '--symlink', 'usr/lib', '/lib', '--symlink', 'usr/lib64', '/lib64', '--ro-bind', tmp / 'python', '/py',
               '--ro-bind', tools, '/toolshed', '--bind', src, '/src', '--bind', dist, '/dist',
               '--chdir', '/src', '--setenv', 'HOME', '/home/build', '--setenv', 'PATH', '/py/bin',
               '--setenv', 'SOURCE_DATE_EPOCH', '1700000000', '--', '/py/bin/python3.11', '-ISB', '-c',
               "import os,sys;os.umask(0o077);assert sys.version_info[:3] == (3,11,16);sys.path[:0]=['/toolshed','/src'];"
               "from setuptools import build_meta;build_meta.build_wheel('/dist')"]
        subprocess.run(cmd, check=True, env=ENV, stdin=subprocess.DEVNULL, cwd='/', timeout=180)
        require([p.name for p in dist.iterdir()] == [name] and (dist/name).is_file() and
                not (dist/name).is_symlink(), 'unexpected wheel build output')
        shutil.copyfile(dist / name, output)


def core_asset(info):
    commit = info['tradecore_tag_commit']
    tag = 'v' + info['tradecore_version']
    require(re.fullmatch('[0-9a-f]{40}', commit) and git_tags('tradecore').get(tag) == commit,
            'TradeCore tag does not match pinned commit')
    data = git_file('tradecore', commit, 'packages/' + CORE)
    require(hashlib.sha256(data).hexdigest() == CORE_HASH, 'TradeCore wheel digest mismatch')
    return data


def populate(spec, catalog, gateway_lock, core, output, tmp):
    tools = None
    names = {name for entries in spec.values() for name in entries} - {CORE, 'gateway.tar.gz'}
    require(names == catalog['archives'].keys(), 'catalog differs from locked inventory')
    for role, entries in spec.items():
        sub = output / role
        sub.mkdir(mode=0o700)
        for name, digest in entries.items():
            require(Path(name).name == name, 'invalid locked basename')
            target = sub / name
            if name == 'gateway.tar.gz':
                if tools is None:
                    tools = build_tools(catalog, tmp)
                archive = download(catalog['gateway_source'], tmp)
                # Serialize using the same archive-pinned CPython as the wheel builds. No gateway
                # code is imported; only this bootstrap and the locked subset of the upstream tar.
                lockpath = tmp / 'gateway-members.json'
                with lockpath.open('x') as lockfile:
                    json.dump(gateway_lock, lockfile)
                program = ("import json,runpy,sys;from pathlib import Path as P;"
                           "runpy.run_path(sys.argv[1])['gateway'](P(sys.argv[2]),"
                           "json.loads(P(sys.argv[3]).read_text()),P(sys.argv[4]))")
                subprocess.run([tmp/'python/bin/python3.11', '-ISB', '-c', program, Path(__file__).resolve(),
                                archive, lockpath, target], check=True, env=ENV, stdin=subprocess.DEVNULL, cwd='/')
            elif name == CORE:
                require(digest == CORE_HASH, 'TradeCore lock mismatch')
                target.write_bytes(core)
            else:
                record = catalog['archives'][name]
                require(record['sha256'] == digest, 'catalog/lock digest mismatch: ' + name)
                if record.get('kind') == 'sdist':
                    if tools is None:
                        tools = build_tools(catalog, tmp)
                    source = download({'url': record['url'], 'sha256': record['source_sha256']}, tmp)
                    build_sdist(source, name, tmp, tools, target)
                else:
                    shutil.copyfile(download(record, tmp), target)
            require(sha(target) == digest, 'final artifact digest mismatch: ' + name)
            target.chmod(0o400)


def acquire(product, checkout, cache):
    checkout, cache = Path(checkout), Path(cache)
    revision = select_revision(product, checkout)
    clean(checkout, revision)
    admin(cache.parent)
    require(not os.path.lexists(cache), 'cache destination already exists')
    installed = checkout / 'installer'
    # Reuse this exact product's unchanged lock parser/bootstrap constants, not an ambient import.
    script = "import sys,json;sys.path.insert(0,sys.argv[1]);from release_provision import manifest;print(json.dumps(manifest()))"
    spec = json.loads(subprocess.check_output([sys.executable, '-IB', '-c', script, installed], env=ENV, cwd='/'))
    require(spec['product'].get(CORE) == CORE_HASH, 'incompatible TradeCore lock')
    release_info = json.loads((checkout/'RELEASE.json').read_text())
    require(release_info['product'] == product, 'wrong product checkout')
    catalog = json.loads((installed/'public-catalog.json').read_text())
    lock = json.loads((installed/'release-lock/gateway.json').read_text())
    record = core_asset(release_info)  # Fail before downloading other dependencies if publication is incomplete.
    with tempfile.TemporaryDirectory(dir=cache.parent) as scratch:
        root = Path(scratch)
        staged = root / 'cache'; staged.mkdir(mode=0o700)
        populate(spec, catalog, lock, record, staged, root)
        clean(checkout, revision)
        # Reserve the previously absent destination, then atomically replace only our empty directory.
        cache.mkdir(mode=0o700)
        os.replace(staged, cache)
    return cache
