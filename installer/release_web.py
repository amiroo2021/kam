"""Managed web listeners; exported with the product bootstrap, outside the runtime wheel."""
import importlib


def endpoint(role):
    if role == 'webtrade':
        from tradecore.webtrade_config import _read_env as read, load_config
        if not all(read(k) for k in ('WEB_PASSWORD', 'WEB_SESSION_SECRET')):
            raise ValueError('WebTrade requires a password and a stable session secret before binding')
        config = load_config()
        host = read('WEBTRADE_HOST') or config.host
    elif role == 'webtrade2':
        from tradecore.webtrade2_config import _env as read, WebTrade2Config
        for field in ('PASSWORD', 'SESSION_SECRET'):
            if not any((read(p + field) or '').strip() for p in ('WEBTRADE2_', 'TRADE_WEB_', 'WEB_')):
                raise ValueError('WebTrade2 requires a password and a stable session secret before binding')
        config = WebTrade2Config()
        host = config.host
    else:
        raise ValueError('not a web frontend')
    if not config.password.strip() or not config.session_secret.strip() or not host.strip() or not 1 <= config.port <= 65535:
        raise ValueError('invalid web listener configuration')
    return host, config.port


def serve(role):
    host, port = endpoint(role)
    import uvicorn
    module = importlib.import_module('plugins.trade.' + role + '.app')
    uvicorn.run(module.app, host=host, port=port, reload=False, log_level='info')
