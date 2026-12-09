"""Immutable short-lived order/ladder preview plans for WebTrade."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from threading import Lock
from typing import Any, Dict, Optional, Tuple


class PreviewPlanStore:
    """HMAC-signed preview tokens + one-shot consume set.

    Plan body is embedded in the token (stateless across workers) while
    consume tracking is process-local to block double execution.
    """

    def __init__(self, secret: str, ttl_seconds: int = 300) -> None:
        self._secret = (secret or "").encode("utf-8")
        self.ttl_seconds = int(ttl_seconds)
        self._consumed = {}
        self.issuer = secrets.token_hex(16)
        self._lock = Lock()

    def issue(self, plan: Dict[str, Any]) -> str:
        body = dict(plan, issuer=self.issuer)
        body["iat"] = int(time.time())
        body["exp"] = int(time.time()) + self.ttl_seconds
        body["nonce"] = secrets.token_urlsafe(12)
        if not body.get("operation_id"):
            body["operation_id"] = secrets.token_hex(16)
        raw = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")).decode(
            "ascii"
        )
        sig = hmac.new(self._secret, raw.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{raw}.{sig}"

    def issue_write(self, plan, desk):
        """Persist the normalized write in the signed token before showing it."""
        from ..confirmation import bind_preview
        kind = plan["kind"]
        if kind == "management":
            req = dict(plan["fields"])
        elif kind == "order":
            req = dict(operation="new_order", exchange=plan["exchange"], account=plan["account"],
                       symbol=plan["native_symbol"], side=plan["side"], order_type="limit",
                       price=plan["final_price"], volume=plan["final_size"])
        elif kind == "ladder":
            req = dict(plan["exec"], operation="ladder", exchange=plan["exchange"],
                       account=plan["account"], preview_children=plan["children"])
        else:
            raise ValueError("unknown write preview")
        if "reduce_only" in plan:
            req["reduce_only"] = plan["reduce_only"]
        # LIVE permits dispatch, not an override of venue-specific dry-run policy.
        if plan.get("dry_run"):
            req["dry_run"] = True
        ident = bind_preview(plan, req, desk="perp", client=None if plan.get("dry_run") else desk, new=True)
        plan["request"] = dict(req, desk="perp", operation_id=ident)
        return self.issue(plan)

    def management(self, fields, desk, **context):
        plan = dict(kind="management", exchange=fields["exchange"], account=fields["account"],
                    fields=fields, **context)
        token = self.issue_write(plan, desk)
        return dict(success=True, status="PREVIEW", preview_id=token,
                    operation_id=plan["operation_id"], request=fields, dry_run=plan.get("dry_run", False))

    def remember(self, plan, result):
        with self._lock:
            self._consumed[plan["nonce"]] = (plan["exp"], dict(result))

    def receipt(self, plan, client):
        from ..confirmation import read_receipt
        with self._lock:
            cached = self._consumed[plan["nonce"]][1].copy()
        if cached.get("status") in {"PENDING", "UNKNOWN"}:
            return read_receipt(client, plan["operation_id"]) or cached
        return cached

    def _decode(self, token: str) -> Optional[Dict[str, Any]]:
        if not isinstance(token, str) or "." not in token:
            return None
        raw, _, sig = token.partition(".")
        if not raw or not sig:
            return None
        expected = hmac.new(self._secret, raw.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return None
        try:
            payload = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        if int(payload.get("exp") or 0) < int(time.time()):
            return None
        return payload

    def peek(self, token: str) -> Optional[Dict[str, Any]]:
        return self._decode(token)

    def consume(self, token: str, *, audience=None, client=None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Return (plan, error_code). error_code is EXPIRED|INVALID|CONSUMED."""
        plan = self._decode(token)
        if plan is None:
            # Distinguish expired vs bad signature roughly
            if token and "." in token:
                raw, _, sig = token.partition(".")
                try:
                    payload = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
                    if isinstance(payload, dict) and int(payload.get("exp") or 0) < int(time.time()):
                        expected = hmac.new(self._secret, raw.encode("ascii"), hashlib.sha256).hexdigest()
                        if hmac.compare_digest(expected, sig):
                            return None, "PREVIEW_EXPIRED"
                except Exception:
                    pass
            return None, "PREVIEW_INVALID"
        if audience is not None and plan.get("audience") != audience:
            return None, "PREVIEW_INVALID"
        # Local desks have no durable receipt. A restarted/foreign worker
        # cannot know whether this token was used; it must never dispatch it.
        if plan.get("issuer") != self.issuer and not callable(getattr(client, "register_preview", None)):
            return None, "PREVIEW_INVALID"
        nonce = str(plan.get("nonce") or "")
        with self._lock:
            if nonce in self._consumed:
                return plan, "PREVIEW_CONSUMED"
            self._consumed[nonce] = (plan["exp"], {"success": False, "status": "PENDING",
                                     "operation_id": plan["operation_id"],
                                     "message": "Confirmation already received. Check status; do not resubmit."})
            if len(self._consumed) > 5000:
                now = time.time()
                self._consumed = {n: row for n, row in self._consumed.items() if row[0] >= int(now)}
        return plan, None
