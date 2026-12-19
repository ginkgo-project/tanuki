"""The model proxy: job tokens in, the real API key out, budgets enforced.

Reviewer containers reach only this proxy. It swaps each job's token for the
real key, allows only the job's models, stops a job at its budget and counts
usage. It never logs bodies or keys.
"""

from __future__ import annotations

import hmac
import io
import json
import logging
import time
from dataclasses import dataclass, field

import aiohttp
from aiohttp import web

from tanuki.config import Price
from tanuki.proxy.usage import Usage, add_usage, parse_sse_usage

log = logging.getLogger("tanuki.proxy")

MAX_REQUEST_BYTES = 64 * 1024 * 1024
# API options and the client's own identification pass through; credentials do not.
_FORWARD_HEADERS = {"accept", "content-type", "user-agent", "x-app"}
_FORWARD_PREFIXES = ("anthropic-", "x-stainless-", "x-claude-code-")
_NEVER_FORWARD = {"anthropic-workspace-id"}
_DROP_RESPONSE_HEADERS = {"content-length", "transfer-encoding", "connection", "content-encoding",
                          "keep-alive", "server", "date"}
_MIN_TOKEN = 32
_SESSION = web.AppKey("session", aiohttp.ClientSession)


@dataclass
class _Job:
    job_id: int
    budget_usd: float
    models: frozenset[str]
    usage: Usage = field(default_factory=Usage)


def _error(status: int, message: str) -> web.Response:
    kind = {401: "authentication_error", 403: "permission_error", 404: "not_found_error",
            400: "invalid_request_error", 409: "invalid_request_error"}.get(status, "api_error")
    return web.json_response({"type": "error", "error": {"type": kind, "message": message}},
                             status=status)


def make_app(upstream: str, api_key: str, admin_token: str, prices: dict[str, Price]) -> web.Application:
    jobs: dict[str, _Job] = {}
    upstream = upstream.rstrip("/")

    def admin_ok(request: web.Request) -> bool:
        given = request.headers.get("Authorization", "")
        return hmac.compare_digest(given.encode(), f"Bearer {admin_token}".encode())

    async def on_startup(app):
        app[_SESSION] = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=900),
            auto_decompress=False)

    async def on_cleanup(app):
        await app[_SESSION].close()

    async def model_route(request: web.Request) -> web.StreamResponse:
        token = request.headers.get("x-api-key", "")
        job = jobs.get(token)
        if job is None:
            return _error(401, "unknown job token")
        raw = await request.read()
        try:
            model = json.loads(raw).get("model")
        except (ValueError, AttributeError):
            return _error(400, "body is not a JSON object")
        if model not in job.models:
            return _error(403, f"model {model!r} is not allowed for this job")
        if job.usage.cost_usd >= job.budget_usd:
            return _error(403, "the review's budget is used up")
        counts = not request.path.endswith("/count_tokens")

        headers = {k: v for k, v in request.headers.items()
                   if (k.lower() in _FORWARD_HEADERS or k.lower().startswith(_FORWARD_PREFIXES))
                   and k.lower() not in _NEVER_FORWARD}
        headers["x-api-key"] = api_key
        headers["accept-encoding"] = "identity"
        url = upstream + request.path + (f"?{request.query_string}" if request.query_string else "")
        start = time.monotonic()
        try:
            up = await request.app[_SESSION].post(url, data=io.BytesIO(raw), headers=headers,
                                                  skip_auto_headers=("User-Agent",))
        except aiohttp.ClientError as e:
            log.warning("job %s model %s upstream error %s", job.job_id, model, type(e).__name__)
            return _error(502, "upstream unreachable")
        async with up:
            resp = web.StreamResponse(status=up.status, headers={
                k: v for k, v in up.headers.items() if k.lower() not in _DROP_RESPONSE_HEADERS})
            await resp.prepare(request)
            chunks: list[bytes] = []
            async for chunk in up.content.iter_any():
                chunks.append(chunk)
                await resp.write(chunk)
            await resp.write_eof()
        usage = {}
        if counts and up.status == 200:
            if up.headers.get("Content-Type", "").startswith("text/event-stream"):
                usage = parse_sse_usage(chunks)
            else:
                try:
                    usage = json.loads(b"".join(chunks)).get("usage") or {}
                except (ValueError, AttributeError):
                    usage = {}
            job.usage = add_usage(job.usage, usage, prices[model])
        log.info("job %s model %s status %s in %s out %s cache_w %s cache_r %s %.1fs",
                 job.job_id, model, up.status, usage.get("input_tokens", 0),
                 usage.get("output_tokens", 0), usage.get("cache_creation_input_tokens", 0),
                 usage.get("cache_read_input_tokens", 0), time.monotonic() - start)
        return resp

    async def register(request: web.Request) -> web.Response:
        if not admin_ok(request):
            return _error(401, "admin token required")
        try:
            body = await request.json()
            token = str(body["token"])
            job_id = int(body["job_id"])
            budget = float(body["budget_usd"])
            models = frozenset(str(m) for m in body["models"])
        except (ValueError, KeyError, TypeError):
            return _error(400, "expected token, job_id, budget_usd and models")
        if len(token) < _MIN_TOKEN or budget <= 0 or not models:
            return _error(400, "token too short, budget not positive or no models")
        if not models <= prices.keys():
            return _error(400, f"no price for {sorted(models - prices.keys())}")
        if token in jobs:
            return _error(409, "token already registered")
        jobs[token] = _Job(job_id, budget, models)
        return web.json_response({}, status=201)

    async def get_job(request: web.Request) -> web.Response:
        if not admin_ok(request):
            return _error(401, "admin token required")
        job = jobs.get(request.match_info["token"])
        if job is None:
            return _error(404, "unknown job")
        return web.json_response(job.usage.to_dict())

    async def delete_job(request: web.Request) -> web.Response:
        if not admin_ok(request):
            return _error(401, "admin token required")
        job = jobs.pop(request.match_info["token"], None)
        if job is None:
            return _error(404, "unknown job")
        return web.json_response(job.usage.to_dict())

    @web.middleware
    async def not_found(request, handler):
        try:
            return await handler(request)
        except web.HTTPNotFound:
            return _error(404, "not found")
        except web.HTTPMethodNotAllowed:
            return _error(404, "not found")

    app = web.Application(client_max_size=MAX_REQUEST_BYTES, middlewares=[not_found])
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.router.add_post("/v1/messages", model_route)
    app.router.add_post("/v1/messages/count_tokens", model_route)
    app.router.add_post("/admin/jobs", register)
    app.router.add_get("/admin/jobs/{token}", get_job)
    app.router.add_delete("/admin/jobs/{token}", delete_job)
    return app
