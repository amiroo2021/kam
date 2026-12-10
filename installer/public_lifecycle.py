"""Public installer bootstrap; canonical TradeCore release-tools export (not in the wheel)."""
import argparse
import fcntl
import getpass
import importlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import warnings
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_manage as m
from release_payload import need, trusted, syncdir
from release_custody import keyfile

PRODUCT = 'kam' if m.PRODUCT == 'classic' else 'unitrade'
KEY = Path('/etc') / (PRODUCT + '-release-keys') / 'backup.key'
ARCHIVES = Path('/var/backups') / (PRODUCT + '-release')


def reject_observer():
    if PRODUCT != 'unitrade':
        return
    def old(record):
        return isinstance(record, dict) and ('observer' in record or any(old(record.get(k)) for k in ('before', 'after')))
    msg = 'historical observer deployment: no automatic migration; nothing stopped or removed'
    for path in (m.ACTIVE, m.PENDING, m.HISTORY):
        need(not old(m.load(path)), msg)
    need(not os.path.lexists('/run/unitrade-origin-observer.sock'), msg)
    for suffix in ('service', 'socket'):
        unit = ('system', 'unitrade-origin-observer.' + suffix)
        # Sockets do not expose a service MainPID. Require the common unit properties explicitly.
        fields=('LoadState','ActiveState','FragmentPath','DropInPaths')
        result=subprocess.run(['/usr/bin/systemctl','--system','show','--all',*['--property='+f for f in fields],unit[1]],env=m.ENV,cwd='/',stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=10)
        row=dict(line.split('=',1) for line in result.stdout.splitlines() if '=' in line)
        need(result.returncode in (0,4) and set(fields)<=row.keys(), 'cannot exclude historical observer deployment')
        need(not os.path.lexists(m.unitpath(unit)) and row['LoadState'] == 'not-found' and row['ActiveState'] == 'inactive' and not row['FragmentPath'] and not row['DropInPaths'], msg)


def exclusive_file(path, data):
    # Pre-existing credentials (even empty or malformed ones) are never replaced.
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), 'wb') as f:
        f.write(data); f.flush(); os.fsync(f.fileno())
    syncdir(path.parent)


def ensure_key(create):
    if not os.path.lexists(KEY):
        need(create, 'backup key missing; do not replace lost backup credentials')
        m.private_dir(KEY.parent)
        exclusive_file(KEY, secrets.token_bytes(32))
    trusted(KEY.parent); need(stat.S_IMODE(KEY.parent.stat().st_mode) == 0o700, 'unsafe backup key directory')
    keyfile(KEY)


def literal(value):
    # New entries must round-trip unchanged through all supported dotenv parsers.
    need(value and value == value.strip() and not any(ord(c) < 32 or c in "\"'\\$#`" for c in value), 'value requires manual private .env provisioning')
    return value


def secret(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter('error',getpass.GetPassWarning)  # Never fall back to echoing an answer.
        return literal(getpass.getpass(prompt))


def existing(path):
    if not os.path.lexists(path):
        return None
    st = trusted(path).stat()
    need(stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600 and st.st_nlink == 1 and st.st_size <= 1024 * 1024, 'unsafe .env file')
    rows = {}
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith('#'): continue
        k, sep, v = line.partition('='); k = k.strip()
        need(sep and re.fullmatch('[A-Za-z_][A-Za-z0-9_]*', k) and k not in rows, 'ambiguous .env assignment')
        rows[k] = v.strip().strip('"').strip("'").strip()
    return rows


def role_list(value):
    if value == 'all': return list(m.ROLES)
    roles = m.selected(value)
    need(roles or PRODUCT == 'unitrade', 'select at least one KAM frontend')
    return roles


def setup(roles, *, create):
    # Validate every existing profile and collect all answers before creating files.
    profiles = {}
    for role in ('backend', *roles): profiles.setdefault(m.profile(role), []).append(role)
    pending = {}
    for directory, selected in profiles.items():
        if os.path.lexists(directory):
            trusted(directory); need(directory.is_dir() and stat.S_IMODE(directory.stat().st_mode) == 0o700, 'unsafe profile directory')
        path = directory / '.env'; rows = existing(path); fresh = rows is None
        if fresh:
            need(create, 'missing existing profile; update will not create or replace credentials')
            rows = {}
            if 'backend' in selected:
                print('Exchange accounts: use your venue’s existing NAME=value keys in', path, file=sys.stderr)
                print('Optional wizard: HYPERLIQUID_<ALIAS>_WALLET and _SECRET. Leave alias blank to configure venues privately later.', file=sys.stderr)
                alias = input('Hyperliquid account alias (optional): ').strip()
                if alias:
                    need(re.fullmatch('[A-Z0-9]+', alias), 'use an uppercase account alias')
                    for field in ('WALLET','SECRET'):
                        key = f'HYPERLIQUID_{alias}_{field}'; rows[key] = secret(key + ': ')
            if 'telegram' in selected:
                rows['TELEGRAM_BOT_TOKEN'] = secret('Telegram bot token: ')
                rows['TELEGRAM_ALLOWED_USERS'] = secret('Allowed numeric Telegram user ID (sole operator): ')
            for role, prefix in [('webtrade','WEB_'), ('webtrade2','WEBTRADE2_')]:
                if role in selected:
                    rows[prefix+'PASSWORD'] = secret(role + ' password: '); rows[prefix+'SESSION_SECRET'] = secrets.token_urlsafe(48)
            pending[path] = rows
        if 'telegram' in selected:
            need(all(not rows.get(key) for key in ('GATEWAY_ALLOWED_USERS','TELEGRAM_GROUP_ALLOWED_USERS','TELEGRAM_GROUP_ALLOWED_CHATS')) and rows.get('GATEWAY_ALLOW_ALL_USERS','').lower() not in ('true','yes','on','1'), 'additional gateway access is incompatible with sole operator setup')
            need(rows.get('TELEGRAM_BOT_TOKEN') and re.fullmatch('[1-9][0-9]*', rows.get('TELEGRAM_ALLOWED_USERS', '')) and rows.get('TELEGRAM_ALLOW_ALL_USERS', '').lower() not in ('true','yes','1','on'), 'Telegram requires a bot token and one allowed user ID')
        for role, prefixes in [('webtrade', ('WEB_',)), ('webtrade2', ('WEBTRADE2_','TRADE_WEB_','WEB_'))]:
            if role in selected:
                need(all(any(rows.get(p+s) for p in prefixes) for s in ('PASSWORD','SESSION_SECRET')), 'existing web profile needs explicit password and session secret')
        if PRODUCT == 'unitrade' and 'backend' not in selected:
            prefixes = ('TELEGRAM_',) if 'telegram' in selected else ('WEB_', 'WEBTRADE2_', 'TRADE_WEB_', 'WEBTRADE_')
            need(all(k.startswith(prefixes) for k in rows), 'execution settings must not be placed in a socket frontend profile')
    for path, rows in pending.items():
        m.private_dir(m.DATA); m.private_dir(path.parent)
        exclusive_file(path, ''.join(f'{k}={v}\n' for k,v in rows.items()).encode())


def generation():
    if PRODUCT == 'unitrade':
        from plugins.trade.execution_owner import load_owner
        owner = load_owner(m.STATE/'owner.json'); need(owner and owner['owner'] == 'legacy', 'controlled offline transfer to legacy required')
        return owner['generation']
    return m.fingerprint(m.collect({'owner':m.STATE}))


def receipts():
    # The backend journal has its own stronger, schema-aware gate. These are
    # additional private per-venue child records, not permission to retry them.
    for folder in (m.profile('backend')/'cache/tradespot', m.profile('backend')/'cache/aftermath/signed-tx'):
        if os.path.lexists(folder):
            trusted(folder)
            for p in folder.rglob('*'):
                trusted(p)
                if p.is_dir(): continue
                msg='durable child submission evidence: independent reconciliation required; no automatic maintenance'
                st=p.stat();need(folder.name=='tradespot' and p.suffix=='.json' and stat.S_ISREG(st.st_mode) and st.st_nlink==1 and st.st_size<=8*1024*1024,msg)
                row=json.loads(p.read_text());need(isinstance(row,dict) and row.get('submission_state') in ('ACCEPTED','PARTIAL_REJECTED') and row.get('execution_id')==p.stem,msg)
                children=row.get('children');need(isinstance(children,list) and children,msg)
                ids=set()
                for child in children:
                    need(isinstance(child,dict) and child.get('submission_classification') in ('ACCEPTED','REJECTED'),msg)
                    cid=child.get('client_order_id');need(isinstance(cid,str) and cid and cid not in ids,msg);ids.add(cid)


def quiescent(rec, variant):
    variant.fence(False, m.probe)
    variant.pre_stop(rec, m.probe)
    receipts()
    return generation()


def rollback_binding(rec, g):
    anchor = m.load(m.BASE/'rollback.json'); previous = m.load(m.HISTORY)
    need(anchor and previous and re.fullmatch(r'[0-9a-f]{32}\.aesgcm', anchor['archive']), 'no authenticated previous release binding')
    ensure_key(False)
    binding = m.decode(KEY, ARCHIVES/anchor['archive'])['binding']
    need(binding['rev'] == previous['rev'] and binding['roles'] == previous['roles'] and binding['generation'] == g and binding['next_deployment'] == m.load(m.EPOCH) and binding['next_revision'] == rec['rev'], 'rollback ownership/deployment binding changed; custody preserved')
    if PRODUCT=='kam':need(binding.get('custody_state')==m.state_digest(), 'direct custody changed since update; no automatic rollback')
    return binding


def precheck(action, rec, variant):
    need(not m.load(m.PENDING), 'unfinished lifecycle transaction: review and recover before continuing')
    m.check(rec, variant)
    if rec is None:
        need(action == 'install' and not os.path.lexists(m.HISTORY) and not os.path.lexists(m.EPOCH), 'missing managed deployment or nonpristine history')
        variant.inspect_fresh(m.probe)
        need(not os.path.lexists(m.CFG) or trusted(m.CFG).is_dir() and not any(m.CFG.iterdir()), 'existing configuration; never initialize over a deployment')
        if os.path.lexists(m.DATA):
            trusted(m.DATA); need(m.DATA.is_dir() and stat.S_IMODE(m.DATA.stat().st_mode)==0o700,'unsafe existing profiles')
            allowed={m.profile(r) for r in ('backend',*m.ROLES)}
            for directory in m.DATA.iterdir():
                need(directory in allowed and trusted(directory).is_dir() and stat.S_IMODE(directory.stat().st_mode)==0o700,'unknown existing profile')
                need(all(file.name=='.env' for file in directory.iterdir()), 'nonpristine profile data; no migration or adoption')
                existing(directory/'.env')
        if os.path.lexists(KEY): ensure_key(False)
    else:
        need(rec.get('channel') == 'public', 'incompatible/nonpublic installation; no automatic migration')
        states=[]
        for role in rec['units']:
            d=m.probe(variant.UNITS[role]); running=d['ActiveState']=='active' and int(d['MainPID'])>0 and d['UnitFileState']=='enabled'
            stopped=(d['ActiveState'],d['SubState'],d['MainPID'],d['UnitFileState'],d['Result'])==('inactive','dead','0','disabled','success')
            need(running or stopped, 'unhealthy or transitioning service; no automatic stop'); states.append(running)
        need(len(set(states))<=1,'mixed service generations/states; independent inspection required')
        if any(states): variant.validate(rec,m.probe)
        else: m.empty_groups({variant.UNITS[r][1] for r in rec['units']},set())
        g = quiescent(rec, variant)
        ensure_key(False)
        if action == 'rollback': rollback_binding(rec, g)
    return rec


def apply_setup(a, rec, variant):
    # Called under the normal deployment lock in the selected sealed interpreter.
    reject_observer(); precheck(a.action, rec, variant)
    if rec:
        need(a.action in ('update','rollback'), 'deployment appeared during installation')
        roles = m.load(m.HISTORY)['roles'] if a.action == 'rollback' else rec['roles']
        need(a.frontends is None or m.selected(a.frontends)==roles, 'frontend selection changed')
        if a.action == 'rollback':
            b = rollback_binding(rec, generation()); a.expected_generation=b['generation']; a.expected_deployment=b['next_deployment']
        setup(roles,create=False)
        need(rec['custody_abi']==m.custody_abi_source(m.ROOT),'incompatible release: custody remains untouched')
        m.collect({'owner':m.STATE,'profiles':m.DATA,'config':m.CFG})  # fail before stopping on unsupported backup inputs
    else:
        need(a.action=='install', 'not installed'); setup(m.selected(a.frontends), create=True); ensure_key(True)


def confirm():
    need(sys.stdin.isatty() and sys.stderr.isatty(), 'interactive operator terminal required; no services changed')
    print('Independently inventory and fence all external, standalone, other-account and remote writers. Confirm no unfinished or ambiguous ladders, including external work. This does not grant writes.', file=sys.stderr)
    need(input('Type WRITERS FENCED to proceed: ') == 'WRITERS FENCED', 'external writer fence not established')


def run_child(dest, action, *extra, interpreter=None):
    subprocess.run([str(interpreter or dest/'product/bin/python'), '-IB', str(dest/'source/installer/public_lifecycle.py'), action, *extra], check=True, env=m.ENV, cwd='/')


def dispatch(a):
    import public_inputs as inputs
    os.umask(0o077)
    need(os.geteuid()==0 and Path('/proc/1/comm').read_text().strip()=='systemd', 'dedicated systemd host and root required')
    reject_observer()
    sys.path.insert(0,str(m.ROOT)); variant = importlib.import_module('release_variant')
    rec = m.load(m.ACTIVE); action = a.action
    if a.rollback:
        need(action == 'update', '--rollback is for update.sh'); action='rollback'
    if a.check or a.apply:
        dest=m.ROOT.parent; m.attest(dest)
        need(Path(sys.prefix)==dest/'product' and dest.parent==m.BASE/'releases', 'sealed product interpreter required')
        if a.check:
            need(rec and rec['rev']==dest.name, 'preflight requires active sealed revision'); precheck(action, rec, variant)
            if action=='verify': m.check(rec,variant,live=True); variant.validate(rec,m.probe)
            return
        need(a.external_fence and sys.stdin.isatty() and sys.stderr.isatty(), 'operator external fence acknowledgement required')
        if action!='rollback': need(inputs.select_revision(PRODUCT, m.ROOT)==dest.name, 'release approval changed')
        else: need(rec and (m.load(m.HISTORY) or {}).get('rev')==dest.name, 'rollback target changed')
        ns=SimpleNamespace(from_deployment=a.from_deployment,action=action, revision=dest.name, wheelhouse=dest, cache=None, confirm_writers_fenced=True, frontends=a.frontends, initialize_pristine=action=='install' and not rec, key_file=KEY, archive=ARCHIVES/(secrets.token_hex(16)+'.aesgcm'), expected_generation=None, expected_deployment=None)
        print(json.dumps(m.main(ns, public=True), sort_keys=True)); return
    need(not a.external_fence,'do not pass internal options')
    trusted(m.ROOT); need(not m.run('/usr/bin/git','-C',m.ROOT,'status','--porcelain','--ignored','--untracked-files=all'), 'dirty bootstrap checkout')
    need(not m.load(m.PENDING),'unfinished lifecycle transaction; no automatic action')
    if rec:
        need(rec.get('channel')=='public','incompatible/nonpublic installation; no automatic migration')
        current=m.source(rec); m.attest(current); run_child(current, action, '--check')
    else: precheck(action, rec, variant)
    prior=m.load(m.EPOCH) if rec else 'pristine'
    if action=='rollback':
        dest=m.source(m.load(m.HISTORY)); m.attest(dest); confirm(); run_child(dest, action,'--apply','--external-fence','--from-deployment',prior);return
    rev = m.revision(inputs.select_revision(PRODUCT, m.ROOT))
    if action=='install' and rec: need(rec['rev']==rev, 'use update.sh for a new release')
    with tempfile.TemporaryDirectory(dir=trusted(Path('/opt')), prefix='release-inputs-') as work:
        work=Path(work)
        if m.run('/usr/bin/git','-C',m.ROOT,'rev-parse','HEAD')!=rev:
            checkout=work/'checkout'; inputs.materialize_checkout(PRODUCT,rev,checkout); m.bound(checkout,rev)
            subprocess.run(['/usr/bin/python3','-IB',str(checkout/'installer/public_lifecycle.py'),action,*(['--frontends',a.frontends] if a.frontends else [])],env=m.ENV,cwd='/',check=True);return
        m.bound(m.ROOT, rev)
        if rec: need(rec['custody_abi']==m.custody_abi_source(m.ROOT), 'incompatible custody ABI; no service changed')
        confirm()
        roles=m.selected(','.join(rec['roles']) or 'none') if rec else role_list(a.frontends or input('Frontends (telegram,webtrade,webtrade2; all or comma-separated): ').strip())
        if rec and a.frontends: need(role_list(a.frontends)==roles, 'update preserves existing frontend selection')
        if rec and rec['rev']==rev:
            m.check(rec,variant,live=True); run_child(current,'verify','--check'); print('Already at verified approved revision '+rev);return
        cache=work/'cache'; house=work/'house'; inputs.acquire(PRODUCT,m.ROOT,cache)
        from release_provision import manifest,prepare
        spec=manifest(); prepare(spec,{r:cache/r for r in spec},house)
        m.private_dir(m.BASE)
        fd=os.open(m.BASE,os.O_RDONLY|os.O_DIRECTORY)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB); reject_observer();need(m.load(m.ACTIVE)==rec and not m.load(m.PENDING),'deployment changed during acquisition'); dest=m.stage(rev,house)
        finally: os.close(fd)
    run_child(dest,action,'--apply','--external-fence','--from-deployment',prior,'--frontends',','.join(roles) or 'none')


def main():
    p=argparse.ArgumentParser(allow_abbrev=False);p.add_argument('action',choices=('install','update','rollback','verify'));p.add_argument('--frontends',help='all or comma-separated telegram,webtrade,webtrade2');p.add_argument('--rollback',action='store_true',help='select the last authenticated compatible release, without restoring old state')
    for name in ('check','apply','external-fence'):p.add_argument('--'+name,action='store_true',help=argparse.SUPPRESS)
    p.add_argument('--from-deployment',help=argparse.SUPPRESS)
    args=p.parse_args()
    try: dispatch(args)
    except Exception as exc:
        # Do not echo credential-bearing input, SDK errors or traceback locals.
        import traceback
        frames=traceback.extract_tb(exc.__traceback__)
        safe=isinstance(exc,m.LifecycleRefusal) or (frames and frames[-1].name in ('need','require'))
        message=str(exc) if safe else type(exc).__name__
        sys.exit('refused: '+message+'; do not clear custody or retry operations. Inspect ./release status; after a failed update, ./update.sh --rollback requires a valid prior binding and quiescent writers.')

if __name__=='__main__':main()
