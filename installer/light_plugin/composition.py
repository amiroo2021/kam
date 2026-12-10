"""Bind both genuine Classic receivers to the direct product desk singletons."""

from pathlib import Path


def compose(cfg):
    from plugins.trade import wizard, tradespot_wizard
    from plugins.trade.frontend_binding import direct_frontend_desk
    import tradecore
    from tradecore.telegram.receipt_keyboard import telegram_actor_key

    source = Path(cfg["source"])
    site = Path(cfg["venv"]) / "lib/python3.11/site-packages"
    if Path(tradecore.__file__) != site / "tradecore/__init__.py":
        raise RuntimeError("unexpected wheel location")
    modules = {"trade": wizard, "tradespot": tradespot_wizard}
    for m in modules.values():
        if Path(m.__file__).parent != source / "plugins/trade":
            raise RuntimeError("unexpected desk module location")
        m.register_serving()

    def verify():
        for d, market in [("trade", "perp"), ("tradespot", "spot")]:
            handlers, _ = modules[d].resolve_registration()
            desk = direct_frontend_desk(market)
            if set(handlers) != {"command", "callback", "text"} or any(
                f.__self__._desk is not desk for f in handlers.values()
            ):
                raise RuntimeError("wrong direct Telegram authority")

    def active(d, msg):
        m = modules[d]
        receiver = getattr(m, f"handle_{d}_text").__self__
        return (
            telegram_actor_key(receiver, m._workflow._chat_key_from_message(msg), msg.from_user)
            in receiver._states
        )

    return modules, verify, active
