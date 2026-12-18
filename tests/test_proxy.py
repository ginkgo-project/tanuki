import asyncio
import json
from pathlib import Path

import httpx
import pytest
import respx
from aiohttp import web

from tanuki.config import Price
from tanuki.proxy.app import make_app
from tanuki.proxy.client import ProxyAdmin
from tanuki.proxy.usage import Usage, add_usage, parse_sse_usage

SSE = (Path(__file__).parent / "data" / "stream.sse").read_bytes()
PRICES = {"claude-haiku-5-5": Price(input=1.0, output=5.0, cache_write=1.25, cache_read=0.1)}
ADMIN = {"Authorization": "Bearer admin-secret"}
JOB = "j" * 40


def test_cost_computation():
    u = add_usage(Usage(), {"input_tokens": 1_000_000, "output_tokens": 200_000,
                            "cache_creation_input_tokens": 400_000, "cache_read_input_tokens": 1_000_000},
                  PRICES["claude-haiku-5-5"])
    assert u.cost_usd == pytest.approx(1.0 + 1.0 + 0.5 + 0.1)
    assert (u.input_tokens, u.output_tokens, u.cache_write_tokens, u.cache_read_tokens, u.requests) == (
        1_000_000, 200_000, 400_000, 1_000_000, 1)
    assert add_usage(u, {"input_tokens": 1}, PRICES["claude-haiku-5-5"]).requests == 2


def test_parse_sse_usage_across_chunk_boundaries():
    chunks = [SSE[i:i + 7] for i in range(0, len(SSE), 7)]
    assert parse_sse_usage(chunks) == {"input_tokens": 100, "cache_creation_input_tokens": 20,
                                       "cache_read_input_tokens": 30, "output_tokens": 50}


@pytest.fixture
async def upstream(aiohttp_server):
    seen = []

    async def messages(request):
        body = await request.json()
        seen.append({"headers": dict(request.headers), "body": body, "query": request.query_string})
        if body.get("stream"):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "request-id": "req_1"})
            await resp.prepare(request)
            for i in range(0, len(SSE), 50):
                await resp.write(SSE[i:i + 50])
                await asyncio.sleep(0)
            await resp.write_eof()
            return resp
        return web.json_response({"id": "msg_2", "type": "message", "content": [],
                                  "usage": {"input_tokens": 10, "output_tokens": 4}})

    async def count(request):
        seen.append({"headers": dict(request.headers), "body": await request.json(), "query": ""})
        return web.json_response({"input_tokens": 12})

    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_post("/v1/messages", messages)
    app.router.add_post("/v1/messages/count_tokens", count)
    server = await aiohttp_server(app)
    server.seen = seen
    return server


@pytest.fixture
async def proxy(aiohttp_client, upstream):
    app = make_app(str(upstream.make_url("")).rstrip("/"), "real-key", "admin-secret", PRICES)
    client = await aiohttp_client(app)
    r = await client.post("/admin/jobs", headers=ADMIN, json={
        "token": JOB, "job_id": 7, "budget_usd": 1.0, "models": ["claude-haiku-5-5"]})
    assert r.status == 201
    return client


def model_headers(token=JOB):
    return {"x-api-key": token, "anthropic-version": "2023-06-01", "anthropic-beta": "b1",
            "content-type": "application/json", "user-agent": "claude-cli", "x-extra": "drop"}


async def test_key_swapped_and_job_token_not_forwarded(proxy, upstream):
    r = await proxy.post("/v1/messages?beta=true", headers=model_headers(),
                         json={"model": "claude-haiku-5-5", "max_tokens": 5, "messages": []})
    assert r.status == 200
    h = {k.lower(): v for k, v in upstream.seen[-1]["headers"].items()}
    assert h["x-api-key"] == "real-key" and JOB not in json.dumps(h)
    assert h["anthropic-version"] == "2023-06-01" and h["anthropic-beta"] == "b1"
    assert "x-extra" not in h and "authorization" not in h
    assert upstream.seen[-1]["query"] == "beta=true"


async def test_unknown_token_401(proxy, upstream):
    r = await proxy.post("/v1/messages", headers=model_headers("x" * 40), json={"model": "claude-haiku-5-5"})
    assert r.status == 401 and upstream.seen == []


async def test_disallowed_model_403(proxy, upstream):
    r = await proxy.post("/v1/messages", headers=model_headers(), json={"model": "claude-opus-5-5"})
    assert r.status == 403 and upstream.seen == []


async def test_budget_exhausted_403(aiohttp_client, upstream):
    app = make_app(str(upstream.make_url("")).rstrip("/"), "real-key", "admin-secret", PRICES)
    client = await aiohttp_client(app)
    await client.post("/admin/jobs", headers=ADMIN, json={
        "token": JOB, "job_id": 7, "budget_usd": 0.00001, "models": ["claude-haiku-5-5"]})
    body = {"model": "claude-haiku-5-5", "max_tokens": 5, "messages": []}
    assert (await client.post("/v1/messages", headers=model_headers(), json=body)).status == 200
    r = await client.post("/v1/messages", headers=model_headers(), json=body)
    assert r.status == 403 and len(upstream.seen) == 1


async def test_stream_passed_through_and_usage_counted(proxy):
    r = await proxy.post("/v1/messages", headers=model_headers(),
                         json={"model": "claude-haiku-5-5", "stream": True, "messages": []})
    assert r.status == 200 and r.headers["Content-Type"].startswith("text/event-stream")
    assert r.headers["request-id"] == "req_1"
    assert await r.read() == SSE
    u = await (await proxy.get(f"/admin/jobs/{JOB}", headers=ADMIN)).json()
    assert (u["input_tokens"], u["output_tokens"], u["cache_write_tokens"], u["cache_read_tokens"]) == (100, 50, 20, 30)
    assert u["cost_usd"] == pytest.approx((100 * 1.0 + 50 * 5.0 + 20 * 1.25 + 30 * 0.1) / 1e6)


async def test_json_response_usage_counted(proxy):
    r = await proxy.post("/v1/messages", headers=model_headers(), json={"model": "claude-haiku-5-5", "messages": []})
    assert (await r.json())["id"] == "msg_2"
    u = await (await proxy.delete(f"/admin/jobs/{JOB}", headers=ADMIN)).json()
    assert (u["input_tokens"], u["output_tokens"], u["requests"]) == (10, 4, 1)
    assert (await proxy.get(f"/admin/jobs/{JOB}", headers=ADMIN)).status == 404


async def test_count_tokens_forwarded_without_cost(proxy):
    r = await proxy.post("/v1/messages/count_tokens", headers=model_headers(),
                         json={"model": "claude-haiku-5-5", "messages": []})
    assert (await r.json()) == {"input_tokens": 12}
    u = await (await proxy.get(f"/admin/jobs/{JOB}", headers=ADMIN)).json()
    assert u["cost_usd"] == 0 and u["requests"] == 0


async def test_admin_requires_token(proxy):
    assert (await proxy.get(f"/admin/jobs/{JOB}")).status == 401
    assert (await proxy.get(f"/admin/jobs/{JOB}", headers={"Authorization": "Bearer wrong"})).status == 401
    r = await proxy.post("/admin/jobs", headers={"x-api-key": JOB},
                         json={"token": "k" * 40, "job_id": 1, "budget_usd": 1, "models": ["claude-haiku-5-5"]})
    assert r.status == 401


async def test_admin_rejects_bad_registration(proxy):
    for body in ({"token": "short", "job_id": 1, "budget_usd": 1, "models": ["claude-haiku-5-5"]},
                 {"token": "k" * 40, "job_id": 1, "budget_usd": 1, "models": ["unpriced"]},
                 {"token": JOB, "job_id": 1, "budget_usd": 1, "models": ["claude-haiku-5-5"]}):
        assert (await proxy.post("/admin/jobs", headers=ADMIN, json=body)).status in (400, 409)


async def test_unknown_path_404(proxy):
    assert (await proxy.get("/v1/models", headers=model_headers())).status == 404
    assert (await proxy.post("/api/event_logging/batch", headers=model_headers(), json={})).status == 404


async def test_large_request_accepted(proxy):
    big = "x" * (3 * 1024 * 1024)
    r = await proxy.post("/v1/messages", headers=model_headers(),
                         json={"model": "claude-haiku-5-5", "messages": [{"role": "user", "content": big}]})
    assert r.status == 200


def test_proxy_admin_client():
    with respx.mock(base_url="http://proxy.test") as mock:
        reg = mock.post("/admin/jobs").respond(201, json={})
        usage = {"input_tokens": 1, "output_tokens": 2, "cache_write_tokens": 0, "cache_read_tokens": 0,
                 "cost_usd": 0.5, "requests": 1}
        mock.get(f"/admin/jobs/{JOB}").respond(200, json=usage)
        mock.delete(f"/admin/jobs/{JOB}").respond(200, json=usage)
        admin = ProxyAdmin("http://proxy.test", "admin-secret")
        admin.register(JOB, 7, 1.0, ["claude-haiku-5-5"])
        assert reg.calls.last.request.headers["Authorization"] == "Bearer admin-secret"
        assert json.loads(reg.calls.last.request.content) == {
            "token": JOB, "job_id": 7, "budget_usd": 1.0, "models": ["claude-haiku-5-5"]}
        assert admin.usage(JOB).cost_usd == 0.5
        assert admin.unregister(JOB) == Usage(1, 2, 0, 0, 0.5, 1)
