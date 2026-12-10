"""Classic direct execution: no backend or backend credentials installed."""
from contextlib import contextmanager
import json
from pathlib import Path
from release_payload import need
from release_custody import STATE,DATA

UNITS={r:('system','kam-classic-'+r+'.service') for r in ('telegram','webtrade','webtrade2')}


def fence(fresh,probe):
    for name in ('kam-trade-backend','hermes-gateway','webtrade','webtrade2','trade-web','kam-socket-hermes-gateway','kam-socket-webtrade','kam-socket-webtrade2'):
        for scope in ('system','user'):
            d=probe((scope,name+'.service'));need(d['LoadState'] in ('masked','not-found') and d['ActiveState']=='inactive' and d['MainPID']=='0','conflicting prior writer service')
    from plugins.trade import classic_policy as policy
    if fresh:need(not STATE.exists(),'existing authority on fresh host')
    elif STATE.exists():
        with policy._locked() as grant:need(not grant.read_bytes(),'disable direct grant before lifecycle transition')


@contextmanager
def authority():
    from plugins.trade import classic_policy as p
    if STATE.exists():
        with p._locked(exclusive=True) as grant:need(not grant.read_bytes(),'Classic writes must be disabled');yield
    else:yield


def backup_authority():return authority()


def initialize():
    from plugins.trade import classic_policy as p
    import os
    STATE.mkdir(mode=0o700)
    for n in ('owner.lock',p.GRANT):os.close(os.open(STATE/n,os.O_EXCL|os.O_CREAT|os.O_WRONLY,0o600))


def configuration(dest,roles):return {}
def validate(rec,probe):
    for role in rec['units']:
        validate_role(rec,probe,role)


def validate_role(rec,probe,role):
        from classic_frontend_measure import expected
        surfaces=('telegram-perp','telegram-spot') if role=='telegram' else (role,);wanted={s:{k:v['target'] for k,v in expected(s)['slots'].items()} for s in surfaces}
        pid=int(probe(UNITS[role])['MainPID']);row=json.loads((Path('/run/kam-classic-private')/(role+'.json')).read_text());ticks=Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[19];need(row['pid']==pid and row['boot']==Path('/proc/sys/kernel/random/boot_id').read_text().strip() and row['ticks']==ticks and row['rev']==rec['rev'] and row['slots']==wanted,'stale Classic registration')

def operator(action,dest):
    from plugins.trade import classic_policy as p
    need(action in ('enable-writes','disable-writes'),'no backend grant in Classic');p.permission(dest/'source',action=='enable-writes')
    with p._locked() as g:need(g.read_text()==(p.grant_value(dest/'source') if action=='enable-writes' else ''),'direct grant readback failed')
