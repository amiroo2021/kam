"""Measure the actual registered callbacks and direct desk against an independently frozen V3 ABI."""
from hashlib import sha256
import importlib
import json
from pathlib import Path
import sys
import sysconfig
from types import CodeType,MethodType

ROOT=Path(__file__).resolve().parents[1]


def codes(c):
    yield c
    for v in c.co_consts:
        if isinstance(v,CodeType):yield from codes(v)


def expected(surface):
    return json.loads((ROOT/'installer/classic-frontend-abi.json').read_bytes())[surface]


def measure(surface):
    from plugins.trade.frontend_binding import direct_frontend_desk
    from plugins.trade.tradedesk import TradeDesk
    from plugins.trade.spotdesk import SpotDesk
    spec=expected(surface);mod,fn=spec['resolver'].split(':');resolver=getattr(importlib.import_module(mod),fn);handlers,bodies=resolver();slots=spec['slots'];core=json.loads((ROOT/'installer/tradecore-origin.json').read_bytes());site=Path(sysconfig.get_path('purelib'));prefix='tradecore/browser_assets/'+surface+'/';assets={k:v for k,v in core['files'].items() if k.startswith(prefix)}
    if set(handlers)!=set(slots) or assets!={k:sha256(b).hexdigest() for k,b in bodies.items()}:raise RuntimeError('registered slots or served assets differ')
    spot=surface=='telegram-spot';desk=direct_frontend_desk('spot' if spot else 'perp');cls=SpotDesk if spot else TradeDesk
    if type(desk) is not cls or desk.execute.__self__ is not desk or desk.execute.__func__ is not cls.execute:raise RuntimeError('direct desk substitution')
    for slot,method in handlers.items():
        entry=slots[slot];module,qual=entry['target'].split(':');owner,name=qual.split('.');receiver=getattr(sys.modules[module],owner);rel=module.replace('.','/')+'.py';path=site/rel;data=path.read_bytes()
        if (type(method) is not MethodType or type(method.__self__) is not receiver or method.__func__ is not vars(receiver)[name] or vars(method.__self__).get(entry['adapter_attr']) is not desk or Path(method.__func__.__code__.co_filename).resolve()!=path or sha256(data).hexdigest()!=core['files'][rel]):raise RuntimeError('wrong installed implementation/desk: '+slot)
        matches=[c for c in codes(compile(data,str(path),'exec',dont_inherit=True,optimize=sys.flags.optimize)) if c.co_qualname==qual]
        if matches!=[method.__func__.__code__]:raise RuntimeError('callback bytecode not pinned: '+slot)
    return {slot:e['target'] for slot,e in slots.items()}
