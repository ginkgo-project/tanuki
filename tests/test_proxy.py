import asyncio
import json
from pathlib import Path

import httpx
import pytest
import respx
from aiohttp import web

from tanuki.config import LongContextPrice, Price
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


HAIKU = Price(input=0.10, output=0.50, cache_write=0.125, cache_read=0.01, cache_write_1h=0.20,
              long_context=LongContextPrice(above_tokens=100_000, input=0.50, output=2.50,
                                            cache_write=0.625, cache_read=0.05, cache_write_1h=1.00))


def test_prompt_over_threshold_priced_at_long_context_level():
    # The prompt counts input, cache-write and cache-read tokens.
    over = add_usage(Usage(), {"input_tokens": 1, "cache_creation_input_tokens": 50_000,
                               "cache_read_input_tokens": 50_000, "output_tokens": 1_000}, HAIKU)
    assert over.cost_usd == pytest.approx((1 * 0.50 + 50_000 * 0.625 + 50_000 * 0.05
                                           + 1_000 * 2.50) / 1e6)
    at = add_usage(Usage(), {"input_tokens": 0, "cache_creation_input_tokens": 50_000,
                             "cache_read_input_tokens": 50_000, "output_tokens": 1_000}, HAIKU)
    assert at.cost_usd == pytest.approx((50_000 * 0.125 + 50_000 * 0.01 + 1_000 * 0.50) / 1e6)


def test_one_hour_cache_writes_priced_separately():
    u = add_usage(Usage(), {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 40_000,
                            "cache_creation": {"ephemeral_5m_input_tokens": 30_000,
                                               "ephemeral_1h_input_tokens": 10_000}}, HAIKU)
    assert u.cost_usd == pytest.approx((30_000 * 0.125 + 10_000 * 0.20) / 1e6)
    # Without a 1-hour price, all cache writes use cache_write.
    flat = add_usage(Usage(), {"cache_creation_input_tokens": 40_000,
                               "cache_creation": {"ephemeral_1h_input_tokens": 10_000}},
                     PRICES["claude-haiku-5-5"])
    assert flat.cost_usd == pytest.approx(40_000 * 1.25 / 1e6)


def test_parse_sse_usage_keeps_cache_write_breakdown():
    start = {"type": "message_start", "message": {"usage": {
        "input_tokens": 5, "cache_creation_input_tokens": 7, "cache_read_input_tokens": 0,
        "cache_creation": {"ephemeral_5m_input_tokens": 3, "ephemeral_1h_input_tokens": 4}}}}
    sse = f"event: message_start\ndata: {json.dumps(start)}\n\n".encode()
    assert parse_sse_usage([sse])["cache_creation"] == {"ephemeral_5m_input_tokens": 3,
                                                        "ephemeral_1h_input_tokens": 4}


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


async def test_client_identification_forwarded(proxy, upstream):
    sent = {**model_headers(), "user-agent": "claude-cli/2.1.352 (external, sdk-cli)", "x-app": "cli",
            "accept": "application/json", "x-claude-code-session-id": "s-1",
            "anthropic-dangerous-direct-browser-access": "true", "x-stainless-lang": "js",
            "x-stainless-package-version": "0.128.0", "authorization": "Bearer nope",
            "cookie": "c=1", "anthropic-workspace-id": "wrkspc_x"}
    r = await proxy.post("/v1/messages", headers=sent,
                         json={"model": "claude-haiku-5-5", "max_tokens": 5, "messages": []})
    assert r.status == 200
    h = {k.lower(): v for k, v in upstream.seen[-1]["headers"].items()}
    for name in ("user-agent", "x-app", "accept", "x-claude-code-session-id",
                 "anthropic-dangerous-direct-browser-access", "x-stainless-lang",
                 "x-stainless-package-version"):
        assert h.get(name) == sent[name], name
    for name in ("authorization", "cookie", "anthropic-workspace-id", "x-extra"):
        assert name not in h, name


async def test_proxy_adds_no_user_agent_of_its_own(proxy, upstream):
    headers = {k: v for k, v in model_headers().items() if k != "user-agent"}
    r = await proxy.post("/v1/messages", headers=headers, skip_auto_headers=("User-Agent",),
                         json={"model": "claude-haiku-5-5", "max_tokens": 5, "messages": []})
    assert r.status == 200
    h = {k.lower(): v for k, v in upstream.seen[-1]["headers"].items()}
    assert "user-agent" not in h, h.get("user-agent")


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
