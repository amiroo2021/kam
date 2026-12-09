"""Authenticated frontend adapters expose receipts, never the authority journal."""
from pathlib import Path
from fastapi.responses import FileResponse, JSONResponse


def receipt_script():
    return FileResponse(Path(__file__).with_name("operation_receipts.js"), media_type="application/javascript")


def operation_status(desk, operation_id):
    status = getattr(desk, "status", None)
    headers = {"Cache-Control": "no-store"}
    if not callable(status):
        return JSONResponse({"available": False}, headers=headers)
    try:
        row = status(operation_id)
    except (OSError, ValueError, RuntimeError):
        return JSONResponse({"operation_id": operation_id, "state": "unknown"}, status_code=503, headers=headers)
    if not row.get("ok"):
        return JSONResponse({"operation_id": operation_id, "state": "unknown"}, status_code=404, headers=headers)
    public = {key: row[key] for key in ("operation_id", "state", "events", "result") if key in row}
    return JSONResponse(public, headers=headers)
