"""Hardened FastAPI backend: tenant-scoped rate limiting & cache, JSON-safe SSE,
structured audit ring buffer, and Nano Banana Workbench UI at GET /.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import OrderedDict, deque
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from src.agents.graph import build_default_graph
from src.guardrails.filters import AgentResponse, QueryRequest
from src.llm import provider
from src.ui.workbench import render_workbench_html

app = FastAPI(title="netops-copilot", version="0.2.0")
graph = build_default_graph()

# --- per-tenant token-bucket rate limiter (bounded) ---
_RATE = 5.0
_MAX = 20.0
_MAX_BUCKETS = 2048
_BUCKETS: dict[str, tuple[float, float]] = {}


def _bucket_id(req: Request) -> str:
    api_key = req.headers.get("x-api-key")
    if api_key:
        return f"key:{api_key[:16]}"
    return req.client.host if req.client else "local"


def _allow(bucket: str = "default", n: int = 1) -> bool:
    now = time.monotonic()
    if len(_BUCKETS) >= _MAX_BUCKETS and bucket not in _BUCKETS:
        stale = [
            k
            for k, (tok, ts) in _BUCKETS.items()
            if min(_MAX, tok + (now - ts) * _RATE) >= _MAX
        ]
        for k in stale:
            del _BUCKETS[k]
        if len(_BUCKETS) >= _MAX_BUCKETS:
            return False
    tokens, last = _BUCKETS.get(bucket, (_MAX, now))
    tokens = min(_MAX, tokens + (now - last) * _RATE)
    if tokens >= n:
        _BUCKETS[bucket] = (tokens - n, now)
        return True
    _BUCKETS[bucket] = (tokens, now)
    return False


# --- session-scoped bounded LRU fallback cache ---
_MAX_CACHE = 512
CACHE: OrderedDict[tuple[str, str], dict] = OrderedDict()
AUDIT_LOG: deque[dict] = deque(maxlen=200)


class Health(BaseModel):
    status: str
    version: str
    llm: str = "mock"


def _record_audit(req_id: str, session_id: str, resp: AgentResponse) -> None:
    AUDIT_LOG.appendleft({
        "request_id": req_id,
        "session_id": session_id,
        "intent": resp.intent,
        "blocked": resp.blocked,
        "abstained": resp.abstained,
        "crag_score": resp.crag_score,
        "model": resp.model,
        "summary": (
            f"Guardrail triggered ({len(resp.guardrail_events)} checks)"
            if resp.blocked
            else (
                f"Abstained (crag={resp.crag_score})"
                if resp.abstained
                else f"Grounded ({len(resp.sources)} sources, crag={resp.crag_score})"
            )
        ),
        "ts": round(time.time(), 3),
    })


@app.get("/", response_class=HTMLResponse)
async def workbench_ui() -> HTMLResponse:
    return HTMLResponse(render_workbench_html())


@app.get("/healthz", response_model=Health)
async def healthz() -> Health:
    return Health(status="ok", version=app.version, llm=provider.model_name())


@app.get("/audit")
async def get_audit() -> list[dict]:
    return list(AUDIT_LOG)


@app.get("/evals/summary")
async def evals_summary() -> dict:
    from evals.battery import INJECTION_CASES, RETRIEVAL_CASES

    return {
        "retrieval_cases": len(RETRIEVAL_CASES),
        "injection_cases": len(INJECTION_CASES),
        "measured_passed": None,
        "status": "not_run",
    }


@app.post("/query", response_model=AgentResponse)
async def query(req: QueryRequest, request: Request) -> AgentResponse:
    req_id = uuid.uuid4().hex[:12]
    bucket = _bucket_id(request)
    cache_key = (req.session_id, req.query.strip().lower())

    if not _allow(bucket):
        if cache_key in CACHE:
            c = CACHE[cache_key]
            resp = AgentResponse(
                answer=c["answer"] + "\n[cached fallback: rate-limited]",
                intent=c["intent"],
                sources=c["sources"],
                blocked=c.get("blocked", False),
                citations=c.get("citations", []),
                trace=c.get("trace", []),
                guardrail_events=c.get("guardrail_events", []),
                crag_score=c.get("crag_score", 1.0),
                abstained=c.get("abstained", False),
                model=c.get("model", "mock"),
            )
            _record_audit(req_id, req.session_id, resp)
            return resp
        raise HTTPException(status_code=429, detail="rate limited, retry later")

    state = await asyncio.to_thread(graph.run, req.query, req.session_id)
    resp = AgentResponse(
        answer=state.answer,
        intent=state.intent,
        sources=state.sources,
        blocked=state.blocked,
        model=state.model,
        citations=state.citations,
        trace=state.trace,
        guardrail_events=state.guardrail_events,
        crag_score=state.crag_score,
        abstained=state.abstained,
    )
    CACHE[cache_key] = resp.model_dump()
    if len(CACHE) > _MAX_CACHE:
        CACHE.popitem(last=False)
    _record_audit(req_id, req.session_id, resp)
    return resp


@app.post("/query/stream")
async def query_stream(req: QueryRequest, request: Request):
    bucket = _bucket_id(request)
    if not _allow(bucket, 2):
        raise HTTPException(status_code=429, detail="rate limited, retry later")
    req_id = uuid.uuid4().hex[:12]
    state = await asyncio.to_thread(graph.run, req.query, req.session_id)
    resp = AgentResponse(
        answer=state.answer,
        intent=state.intent,
        sources=state.sources,
        blocked=state.blocked,
        model=state.model,
        citations=state.citations,
        trace=state.trace,
        guardrail_events=state.guardrail_events,
        crag_score=state.crag_score,
        abstained=state.abstained,
    )
    cache_key = (req.session_id, req.query.strip().lower())
    CACHE[cache_key] = resp.model_dump()
    _record_audit(req_id, req.session_id, resp)
    if len(CACHE) > _MAX_CACHE:
        CACHE.popitem(last=False)

    async def gen() -> AsyncIterator[str]:
        # Chunk preserving exact newlines and markdown code fences via JSON framing
        chunk_size = 24
        text = state.answer
        for i in range(0, max(1, len(text)), chunk_size):
            piece = text[i : i + chunk_size]
            yield f"data: {json.dumps({'token': piece, 'intent': state.intent, 'blocked': state.blocked})}\n\n"
            await asyncio.sleep(0)
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.exception_handler(HTTPException)
async def http_handler(_: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
