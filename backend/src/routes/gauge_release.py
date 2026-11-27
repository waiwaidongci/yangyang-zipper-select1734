"""HTTP compatibility surface for gauge calibration and batch release gates.

The framework-free policy and ledger live in ``src.domain.gauge_release``. These
routes accept permissive JSON objects because the business brief intentionally
does not freeze a request schema.
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from src.controllers.dependencies import Actor, Writer
from src.domain.gauge_release import GaugeReleaseWorkflow, evaluate_batch, process

router = APIRouter()
_workflow = GaugeReleaseWorkflow()


def get_workflow() -> GaugeReleaseWorkflow:
    return _workflow


async def _json(request: Request) -> dict:
    if not request.headers.get("content-type"):
        try:
            return await request.json()
        except Exception:
            return {}
    try:
        return await request.json()
    except Exception:
        return {}


@router.post("")
@router.post("/")
async def root_process(request: Request, actor: Writer):
    payload = await _json(request)
    key = request.headers.get("Idempotency-Key")
    if key and isinstance(payload, dict):
        payload.setdefault("idempotency_key", key)
        payload.setdefault("request_id", key)
    return process(payload)


@router.post("/evaluate")
async def evaluate(request: Request, actor: Writer):
    payload = await _json(request)
    return evaluate_batch(payload)


@router.post("/events")
async def event(request: Request, actor: Writer):
    payload = await _json(request)
    key = request.headers.get("Idempotency-Key")
    if key and isinstance(payload, dict):
        payload.setdefault("event_id", key)
        payload.setdefault("idempotency_key", key)
    return _workflow.handle(payload)


@router.get("/state")
async def state(actor: Actor):
    return _workflow.snapshot()


@router.post("/reset")
async def reset(actor: Writer):
    global _workflow
    _workflow = GaugeReleaseWorkflow()
    return {"ok": True}


@router.post("/standards")
async def add_standard(request: Request, actor: Writer):
    return _workflow.add_standard(await _json(request))


@router.post("/calibrations")
async def add_calibration(request: Request, actor: Writer):
    return _workflow.add_standard(await _json(request))


@router.get("/standards")
async def list_standards(actor: Actor):
    return _workflow.state["calibration_records"]


@router.post("/batches")
async def register_batch(request: Request, actor: Writer):
    return _workflow.register_batch(await _json(request))


@router.get("/batches")
async def list_batches(actor: Actor):
    return _workflow.list_batches()


@router.get("/batches/{batch_id}")
async def get_batch(batch_id: str, actor: Actor):
    return _workflow.get_batch(batch_id)


@router.post("/batches/{batch_id}/evaluate")
async def evaluate_named_batch(batch_id: str, request: Request, actor: Writer):
    payload = await _json(request)
    return _workflow.evaluate_batch(payload.get("batch_id", batch_id))


@router.post("/batches/{batch_id}/release")
async def release_named_batch(batch_id: str, request: Request, actor: Writer):
    payload = await _json(request)
    key = request.headers.get("Idempotency-Key") or payload.get("idempotency_key") or payload.get("request_id")
    return _workflow.release_batch(batch_id, idempotency_key=key)


@router.post("/release")
async def release_body(request: Request, actor: Writer):
    payload = await _json(request)
    batch_id = payload.get("batch_id") or payload.get("id")
    key = request.headers.get("Idempotency-Key") or payload.get("idempotency_key") or payload.get("request_id")
    return _workflow.release_batch(batch_id, idempotency_key=key)


@router.post("/corrections")
async def correction(request: Request, actor: Writer):
    return _workflow.submit_correction(await _json(request))


@router.post("/batches/{batch_id}/corrections")
async def batch_correction(batch_id: str, request: Request, actor: Writer):
    payload = await _json(request)
    payload["batch_id"] = batch_id
    return _workflow.submit_correction(payload)


@router.post("/batches/{batch_id}/recalculate")
async def recalculate(batch_id: str, actor: Writer):
    return _workflow.recalculate_batch(batch_id)


@router.post("/recalculate-pending")
async def recalculate_pending(actor: Writer):
    return {"results": _workflow.run_pending()}


@router.post("/settle")
async def settle(actor: Writer):
    return {"results": _workflow.run_pending()}


@router.post("/certificates")
async def issue_certificate(request: Request, actor: Writer):
    payload = await _json(request)
    key = request.headers.get("Idempotency-Key") or payload.get("idempotency_key") or payload.get("key")
    return _workflow.issue_certificate(payload.get("batch_id") or payload.get("id"), idempotency_key=key)


@router.get("/certificates")
async def certificates(actor: Actor, batch_id: str | None = None):
    return _workflow.list_certificates(batch_id)


@router.get("/certificates/{key_or_id}")
async def certificate(key_or_id: str, actor: Actor):
    return _workflow.get_certificate(key_or_id)


@router.post("/claims")
async def claim(request: Request, actor: Writer):
    payload = await _json(request)
    key = request.headers.get("Idempotency-Key") or payload.get("idempotency_key") or payload.get("request_id")
    return _workflow.claim_batch(payload.get("batch_id") or payload.get("id"),
                                quantity=int(payload.get("quantity", 1)), idempotency_key=key)
