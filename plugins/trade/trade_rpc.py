"""Internal read/planning protocol; no caller-selected attribute dispatch."""
from __future__ import annotations

from .canonical_codec import _encode as encode_value, _decode_value as decode_value, response_from_dict
from .canonical_codec import protection_plan_from_dict


def response_to_wire(result):
    """Use canonical fields, not display strings, including optional nested values."""
    return encode_value(result)


def response_from_wire(payload):
    return response_from_dict(decode_value(payload))


def decode_result(name, result):
    if name == "plan_ladder":
        return response_from_wire(result)
    if name == "plan_protection":
        from .summative_protection import ProtectionPlan, ProtectionTarget, Exclusion
        return protection_plan_from_dict(result, ProtectionPlan, ProtectionTarget, Exclusion)
    return decode_value(result)


def dispatch_call(backend, message):
    market = message.get("desk")
    if market not in ("spot", "perp"):
        return {"ok": False, "error": "unknown desk"}
    desk = backend.spot if market == "spot" else backend.perp
    name = message.get("name")
    try:
        args = decode_value(message.get("args", []))
        if desk is None or message.get("kwargs") or not isinstance(args, list):
            raise ValueError
        if name == "list_exchanges" and not args:
            result = desk.list_exchanges()
        elif name == "list_accounts" and len(args) == 1:
            result = desk.list_accounts(args[0])
        elif name == "capabilities" and len(args) == 1:
            result = desk.capabilities(args[0])
        elif name == "progress_capability" and len(args) == 1:
            result = desk.progress_capability(args[0])
        elif market == "perp" and name == "ladder_max_orders_per_instrument" and len(args) == 1:
            result = desk.ladder_max_orders_per_instrument(args[0])
        elif market == "spot" and name == "plan_ladder" and len(args) == 1:
            result = desk.plan_ladder(args[0])
        elif market == "perp" and name == "plan_protection" and len(args) == 1:
            result = desk.plan_protection(**args[0])
        elif market == "spot" and name == "reconcile_ladder" and len(args) == 4:
            result = desk.reconcile_ladder(*args)
        elif market == "spot" and name == "reconcile_orders" and len(args) == 4:
            result = desk.reconcile_orders(*args)
        elif market == "perp" and name == "preview_price" and len(args) == 3:
            result = desk.preview_price(*args)
        elif market == "perp" and name == "preview_ladder_children" and len(args) == 2:
            result = desk.preview_ladder_children(*args)
        else:
            return {"ok": False, "error": "method not exposed"}
        return {"ok": True, "result": encode_value(result)}
    except ValueError as exc:
        # Only the fixed, public planner codes may cross the transport.
        codes = {"INVALID_PRICE", "UNSUPPORTED_DISTRIBUTION", "INVALID_INCREMENT", "INVALID_ORDER_COUNT",
                 "INVALID_DISTRIBUTION", "INSUFFICIENT_VOLUME_FOR_ORDER_COUNT"}
        code = str(exc) if str(exc) in codes else "invalid planning request"
        return {"ok": False, "error": code, "invalid_plan": True}
    except Exception:
        return {"ok": False, "error": "read or planning method unavailable"}
