"""Product-selected boot; never accepts an execution route from request data."""
import importlib
import inspect
import json
import os
from pathlib import Path
import runpy
import sys
import sysconfig

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'installer'))
from release_payload import BASE,PRODUCT,attest,need,run,write


def boot(role):
    dest=ROOT.parent;rec=json.loads((BASE/'active.json').read_text());need(not (BASE/'pending.json').exists() and rec['rev']==dest.name and role in rec['units'] and Path(sys.prefix)==dest/'product','uncommitted, stale or unselected service')
    # Cold simultaneous workers can exhaust their immutable handshake deadline under emulation.
    # Serialize measurement, not execution. Each role still performs every check, once, with the original timeout.
    import fcntl, stat, time
    def mark(stage):print('cold_role='+role+' stage='+stage+' monotonic_ns='+str(time.monotonic_ns()),file=sys.stderr,flush=True)
    from release_payload import trusted
    lockdir=trusted(Path('/run/kam-classic-private'));need(lockdir.stat().st_mode&0o777==0o700,'unsafe bootstrap lock directory')
    fd=os.open(lockdir/'bootstrap.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
    try:
        st=os.fstat(fd);need(st.st_uid==0 and st.st_nlink==1 and stat.S_ISREG(st.st_mode) and st.st_mode&0o777==0o600,'unsafe bootstrap lock')
        mark('lock-wait');fcntl.flock(fd,fcntl.LOCK_EX);mark('lock-held');attest(dest);mark('seal-verified')
        from release_custody import CFG
        for name in ('build.json','frontends.json','telegram_adapter.py'):
            if name in rec['config']:need((CFG/name).read_text()==rec['config'][name],'boot configuration drift')
        need(not os.getenv('PYTHONPATH') and not os.getenv('PYTHONHOME') and sys.flags.isolated,'ambient import path');os.environ['TRADECORE_APEX_SDK_PYTHON']=str(dest/'worker/bin/python')
        run(sys.executable,'-IB',ROOT/'installer/release_ready.py')
    finally:os.close(fd)
    if role=='telegram':
        gateway=dest/'gateway-serving';need((gateway/'hermes_cli/main.py').is_file(),'locked gateway missing');sys.path.insert(0,str(gateway))
        from pin_trade_src import install_trade_finder
        install_trade_finder(str(ROOT))
        from release_custody import CFG
        overlay=CFG/'telegram_adapter.py';need(overlay.read_text()==rec['config']['telegram_adapter.py'],'Telegram overlay drift')
        actual=gateway/'plugins/platforms/telegram/adapter.py';need(actual.read_bytes()==overlay.read_bytes(),'serving adapter differs from measured routing configuration')
    else:sys.path.insert(0,str(ROOT))
    need(not os.getenv('TRADE_BACKEND_SOCKET') and not os.getenv('TRADE_BACKEND_TOKEN'),'ambiguous Classic authority')
    from classic_frontend_measure import measure
    if role=='telegram':
        for name in ('wizard','tradespot_wizard'):importlib.import_module('plugins.trade.'+name).register_serving()
        rows={s:measure(s) for s in ('telegram-perp','telegram-spot')}
    else:
        mod=importlib.import_module('plugins.trade.'+role+'.app');app=mod.app;rows={role:measure(role)}
    pid=os.getpid();bootid=Path('/proc/sys/kernel/random/boot_id').read_text().strip();ticks=Path('/proc/self/stat').read_text().rsplit(')',1)[1].split()[19];write(Path('/run/kam-classic-private')/(role+'.json'),{'pid':pid,'boot':bootid,'ticks':ticks,'rev':dest.name,'slots':rows})
    if role=='telegram':sys.argv=['hermes','gateway','run'];runpy.run_module('hermes_cli.main',run_name='__main__',alter_sys=True)
    elif role=='webtrade':
        # The pinned WebTrade CLI hardcodes a wildcard bind. Serve the same measured
        # ASGI object and configured port, without delegating the bind to that CLI.
        import uvicorn
        uvicorn.run(app,host='127.0.0.1',port=mod.load_config().port,reload=False,log_level='info')
    else:runpy.run_module('plugins.trade.'+role,run_name='__main__',alter_sys=True)

if __name__=='__main__':
    role,=sys.argv[1:];sys.argv=['backend_admin','serve'] if role=='backend' else [role];boot(role)
