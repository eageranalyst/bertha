"""The model relay: how agents reach hosted model providers without a key.

An agent's OpenCode is pointed at /llm/<provider>/ on the tools server (on the
host, reached through the egress proxy like the GitHub tools), with its turn's
key in place of an API key. The relay checks that key, checks the request is
for a model that's added and enabled on the Models page, swaps in the real
key from .env, and streams the provider's reply back. The key never enters the
container, and an agent can't run up a bill on a model nobody chose.
"""

import json
import logging
import re
from collections.abc import AsyncIterator

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from . import providers, store
from .config import get_settings

logger = logging.getLogger("factory.model_relay")

router = APIRouter()

# Long enough for a slow model writing a long reply.
TIMEOUT = httpx.Timeout(connect=10, read=600, write=60, pool=10)
# Request headers passed through to the provider; the rest (auth, host) are replaced.
PASS_HEADERS = ("content-type", "accept", "anthropic-version", "anthropic-beta")
# Response headers passed back; transfer framing is the relay's own.
RETURN_HEADERS = ("content-type", "retry-after", "request-id", "x-request-id")

# Where the provider names the model that answered: the top of a JSON reply,
# each streamed chunk, or Anthropic's message_start.
SERVED_MODEL = re.compile(rb'"model"\s*:\s*"([^"]+)"')
# How far into a reply to look for it before giving up.
SERVED_MODEL_SCAN = 64 * 1024

_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=TIMEOUT)
    return _client


async def _noting_served_model(chunks: AsyncIterator[bytes], session_id: int,
                               asked_for: str) -> AsyncIterator[bytes]:
    """Passes the reply on as it arrives, and records on the session the model
    the provider says answered when that isn't the one asked for -- what a
    router like openrouter/auto chose."""
    head = b""
    async for chunk in chunks:
        if head is not None:
            head += chunk
            match = SERVED_MODEL.search(head)
            if match or len(head) > SERVED_MODEL_SCAN:
                head = None
                served = match.group(1).decode(errors="replace") if match else None
                if served and served != asked_for:
                    session = store.get_session(session_id)
                    if session and session.get("served_model") != served:
                        store.update_session(session_id, served_model=served)
                        store.append_log(session_id, "system", f"Answered by {served}")
        yield chunk


def _without_prefill(request: dict) -> bool:
    """Turns a conversation that ends on an assistant message into one that
    ends on a user message; True if it changed. OpenCode ends a run's last
    allowed step with an assistant note ("maximum steps reached", asking for a
    summary instead of tools), and newer models refuse a request that ends on
    an assistant message. Said by the user, the note does the same job."""
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    last = messages[-1]
    if not isinstance(last, dict) or last.get("role") != "assistant" or last.get("tool_calls"):
        return False
    content = last.get("content")
    text_only = isinstance(content, str) or (
        isinstance(content, list)
        and all(isinstance(part, dict) and part.get("type") == "text" for part in content))
    if not text_only:
        return False
    messages[-1] = {"role": "user", "content": content}
    return True


def _error(status: int, message: str) -> JSONResponse:
    # Shaped like both OpenAI's and Anthropic's errors, so OpenCode shows the message.
    return JSONResponse({"type": "error", "error": {"type": "relay_error", "message": message}}, status_code=status)


@router.post("/llm/{provider}/{path:path}")
async def relay(provider: str, path: str, request: Request) -> Response:
    key = (request.headers.get("x-api-key")
           or request.headers.get("authorization", "").removeprefix("Bearer ").strip())
    grant = store.get_grant(key) if key else None
    if not grant:
        return _error(401, "invalid or revoked key")
    settings = get_settings()
    if not providers.is_hosted(provider) or not providers.configured(settings, provider):
        return _error(404, f"{provider} isn't set up in Bertha's .env")
    body = await request.body()
    try:
        payload = json.loads(body or b"{}")
        model_id = payload.get("model")
    except (ValueError, AttributeError):
        return _error(400, "the request body isn't JSON")
    allowed = {m["model_id"] for m in store.list_models() if m["provider"] == provider and providers.usable(m)}
    if model_id not in allowed:
        return _error(403, f"{model_id} isn't an enabled {providers.label(settings, provider)} model in Bertha")

    if _without_prefill(payload):
        body = json.dumps(payload).encode()
    native = providers.BY_ID[provider].api == "anthropic" if provider in providers.BY_ID else False
    headers = {k: v for k, v in request.headers.items() if k.lower() in PASS_HEADERS}
    headers.update(providers.auth_headers(settings, provider, native=native))
    # Plain bytes back, so they can be passed on as they arrive.
    headers["accept-encoding"] = "identity"
    upstream = _http().build_request("POST", f"{providers.api_base(settings, provider)}/{path}",
                                     headers=headers, content=body)
    try:
        response = await _http().send(upstream, stream=True)
    except httpx.HTTPError as exc:
        logger.warning("model relay to %s failed: %s", provider, exc)
        return _error(502, f"couldn't reach {providers.label(settings, provider)}: {exc}")
    chunks = response.aiter_raw()
    if response.status_code == 200:
        chunks = _noting_served_model(chunks, grant["session_id"], model_id)
    return StreamingResponse(
        chunks,
        status_code=response.status_code,
        headers={k: v for k, v in response.headers.items() if k.lower() in RETURN_HEADERS},
        background=BackgroundTask(response.aclose),
    )
