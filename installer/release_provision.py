"""Build an exact private wheelhouse from previously obtained, licensed offline artifacts."""
import argparse
import json
from pathlib import Path
import re
import shutil
import sys

# -I deliberately excludes the script directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_payload import LOCKS, ROOT, bound, hashfile, need, pins, trusted

PIP = 'pip-24.0-py3-none-any.whl'
PIP_HASH = 'ba0d021a166865d2265246961bec0152ff124de910c5cc39f1156ce3fa7c69dc'
CORE = ('0.1.0a6', 'f80187704a0306ce367d7f4265df6e60e582bd7adfe8aca3ebe210ca10bb68e7')


def manifest():
    result = {}
    for role in ('product', 'worker'):
        rows = pins(LOCKS / (role + '.lock'))
        if role == 'product':
            need(rows.get('tradecore') == CORE, 'incorrect TradeCore pin')
        names = (LOCKS / (role + '.filenames')).read_text().splitlines()
        files = {}
        for name in names:
            need(re.fullmatch(r'[\w.+-]+\.whl', name), 'invalid pinned wheel name')
            parts = name[:-4].split('-')
            key = re.sub('[-_.]+', '-', parts[0].lower())
            need(len(parts) in (5, 6) and key in rows and rows[key][0] == parts[1], 'filename/lock mismatch')
            files[name] = rows.pop(key)[1]
        need(not rows, 'incomplete filename inventory')
        result[role] = files
    gateway = json.loads((LOCKS / 'gateway.json').read_text())
    need(gateway['file'] == 'gateway.tar.gz', 'unexpected gateway filename')
    result['gateway'] = {gateway['file']: gateway['sha256']}
    result['bootstrap'] = {PIP: PIP_HASH}
    return result


def checked_file(path, digest):
    need(trusted(path).is_file() and hashfile(path) == digest, 'artifact digest/type differs: ' + path.name)
    return path


def prepare(spec, roots, output=None):
    # Caches may contain unrelated artifacts. Only open exact reviewed basenames.
    inputs = {}
    for role, entries in spec.items():
        root = trusted(roots[role]); need(root.is_dir(), 'not a cache directory')
        for name, digest in entries.items():
            inputs[role, name] = checked_file(root / name, digest)
    if output is not None:
        trusted(output.parent); need(output.is_absolute() and output.name not in ('', '.', '..'), 'invalid destination')
        output.mkdir(mode=0o700)  # Never merge, overwrite, link or select a partial prior attempt.
        for role in spec:
            (output / role).mkdir(mode=0o700)
        for (role, name), path in inputs.items():
            target = output / role / name
            with path.open('rb') as src, target.open('xb') as dst:
                shutil.copyfileobj(src, dst)
            target.chmod(0o400); checked_file(target, spec[role][name])
    return {role: len(entries) for role, entries in spec.items()}


def inspect_house(house):
    """Recheck exact filename and byte set even when reusing a sealed release."""
    spec = manifest(); roles = {p.name for p in trusted(house).iterdir()}
    if 'bootstrap' not in roles:
        # Compatibility only with a reviewed checkout containing the identical pip artifact.
        bootstrap = checked_file(ROOT / 'installer/release-bootstrap' / PIP, PIP_HASH)
        del spec['bootstrap']
    else:
        bootstrap = house / 'bootstrap' / PIP
    need(roles == set(spec), 'foreign or missing release namespace')
    for role, entries in spec.items():
        root = trusted(house / role)
        need({p.name for p in root.iterdir()} == set(entries), 'wheelhouse membership differs: ' + role)
        for name, digest in entries.items():
            checked_file(root / name, digest)
    return bootstrap


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--revision', required=True)
    for role in ('product', 'worker', 'gateway', 'bootstrap'):
        parser.add_argument('--' + role + '-cache', required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check-only', action='store_true'); mode.add_argument('--output', type=Path)
    args = parser.parse_args(); bound(ROOT, args.revision)
    spec = manifest(); roots = {role: getattr(args, role + '_cache') for role in spec}
    counts = prepare(spec, roots, args.output)
    if args.output is not None:
        inspect_house(args.output)
    print(json.dumps({'mode': 'verified-cache' if args.check_only else 'prepared', 'files': counts}, sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError) as exc:
        sys.exit('refused: ' + str(exc))
