"""
Mock vendor API to simulate third-party payment gateways.

Default behaviour is a strict nested schema (v2) that rejects the legacy flat
payload with HTTP 400 (syntactic drift).

For tests, the vendor can also drift silently. When AUTOHEAL_VENDOR_ADMIN=1,
/admin/config lets a harness change:
    schema    "v1" (legacy flat {user_id, amount}) or "v2" (nested, default)
    scale     multiplies the charged amount (e.g. 100 = silent 100x re-scale)
    increment adds increment * n to the charged amount on the n-th live call
    reset     restore defaults and zero the call counter

A successful live call returns amount_charged = amount * scale + increment * n.
The dry-run response never includes the charged amount: it validates shape only.
"""
from fastapi import FastAPI, HTTPException, Request
import uvicorn
import sys
import os
import threading

# Avoid unicode encode errors on Windows
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

app = FastAPI()

SCHEMAS = ("v1", "v2")
_DEFAULT_CONFIG = {"schema": "v2", "scale": 1.0, "increment": 0.0}


class VendorState:
    """ Mutable vendor behaviour plus the live-call counter (thread-safe). """

    def __init__(self):
        self._lock = threading.Lock()
        self.config = dict(_DEFAULT_CONFIG)
        self.calls = 0

    def snapshot(self) -> dict:
        with self._lock:
            return {**self.config, "calls": self.calls}

    def reset(self):
        with self._lock:
            self.config = dict(_DEFAULT_CONFIG)
            self.calls = 0

    def update(self, **changes):
        with self._lock:
            self.config.update(changes)

    def next_call(self) -> tuple:
        """ Count one live successful call; return (n, scale, increment). """
        with self._lock:
            self.calls += 1
            return self.calls, self.config["scale"], self.config["increment"]


state = VendorState()


def _admin_enabled() -> bool:
    return os.environ.get("AUTOHEAL_VENDOR_ADMIN", "") == "1"


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@app.get("/admin/config")
async def get_config():
    """ Current vendor behaviour (test harness only). """
    if not _admin_enabled():
        raise HTTPException(status_code=404)
    return state.snapshot()


@app.post("/admin/config")
async def set_config(request: Request):
    """ Change vendor behaviour (test harness only). """
    if not _admin_enabled():
        raise HTTPException(status_code=404)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")

    changes = {}
    if "schema" in body:
        if body["schema"] not in SCHEMAS:
            raise HTTPException(status_code=422, detail=f"schema must be one of {SCHEMAS}")
        changes["schema"] = body["schema"]
    for key in ("scale", "increment"):
        if key in body:
            if not _is_number(body[key]):
                raise HTTPException(status_code=422, detail=f"{key} must be a number")
            changes[key] = float(body[key])

    if body.get("reset") is True:
        state.reset()
    state.update(**changes)
    return state.snapshot()


def _validate_v2(payload) -> float:
    """ Nested schema: {transaction: {total_amount, user_uuid}}. Returns the amount. """
    transaction = payload.get("transaction", {}) if isinstance(payload, dict) else {}
    if (not isinstance(payload, dict)
            or "transaction" not in payload
            or not isinstance(transaction, dict)
            or "total_amount" not in transaction
            or "user_uuid" not in transaction):
        error_msg = (
            "Schema Validation Failed: 'amount' and 'user_id' at the root level "
            "are deprecated. You must pass a nested 'transaction' object containing "
            "'total_amount' and 'user_uuid'."
        )
        print(f"[Vendor API] Rejecting request with 400. Reason: {error_msg}")
        raise HTTPException(status_code=400, detail=error_msg)
    amount = transaction["total_amount"]
    return float(amount) if _is_number(amount) else 0.0


def _validate_v1(payload) -> float:
    """ Legacy flat schema: {user_id, amount}. Returns the amount. """
    if not isinstance(payload, dict) or "user_id" not in payload or "amount" not in payload:
        error_msg = "Schema Validation Failed: expected a flat payload with 'user_id' and 'amount'."
        print(f"[Vendor API] Rejecting request with 400. Reason: {error_msg}")
        raise HTTPException(status_code=400, detail=error_msg)
    amount = payload["amount"]
    return float(amount) if _is_number(amount) else 0.0


@app.post("/pay")
async def process_payment(request: Request):
    """ Process payment endpoint. """
    payload = await request.json()
    is_dry_run = request.headers.get("X-Dry-Run", "").lower() == "true"
    idempotency_key = request.headers.get("Idempotency-Key", None)

    mode_label = "DRY-RUN" if is_dry_run else "LIVE"
    print(f"[Vendor API] [{mode_label}] Received payload: {payload}")
    if idempotency_key:
        print(f"[Vendor API] Idempotency-Key: {idempotency_key}")

    schema = state.snapshot()["schema"]
    if schema == "v1":
        amount = _validate_v1(payload)
    else:
        amount = _validate_v2(payload)

    if is_dry_run:
        print("[Vendor API] Schema validated (Dry-Run). No payment processed.")
        return {
            "status": "dry_run_success",
            "message": "Schema validated. No payment processed.",
            "idempotency_key": idempotency_key
        }

    n, scale, increment = state.next_call()
    amount_charged = amount * scale + increment * n
    print(f"[Vendor API] Payment Processed Successfully! (call #{n}, amount_charged={amount_charged})")
    return {
        "status": "success",
        "transaction_id": "txn_987654321",
        "amount_charged": amount_charged,
    }


if __name__ == "__main__":

    print("Starting Mock Vendor API on port 8000...")
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))