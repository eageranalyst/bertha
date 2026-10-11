"""FastAPI app: the REST API. The UI lives in web/ (Next.js) as its
own process, talking to this over HTTP -- see web/lib/api.ts.

The scheduler runs on two background threads (everything it does --
sqlite, docker-py, PyGithub -- is blocking I/O): a fast one for local
session progress and a slow one for GitHub polling, see TickThread and
lifespan() below. API handlers are defined as plain `def`s so FastAPI
dispatches them to its threadpool instead of the asyncio loop, which
keeps this simple: nothing here needs to be async.
"""

import json
import logging
import os
import re
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import asyncio
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import uvicorn

from . import agent_settings, context_tools, cron, github_tools, model_relay
from . import models as model_registry
from . import providers, store
from .config import get_settings
from .skills import parse_skill
from .docker_runner import DockerRunner
from .github_client import GitHubClient
from .preflight import run_preflight
from .scheduler import Scheduler
from .wiki_indexer import WikiIndexer

if os.environ.get("FACTORY_SKIP_PREFLIGHT") != "1":
    run_preflight()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("factory.main")

BASE_DIR = Path(__file__).resolve().parent.parent
# Skills that ship with Bertha, one folder each with a SKILL.md.
BUILTIN_SKILLS_DIR = BASE_DIR / "skills"
AGENT_IMAGE_DIR = BASE_DIR / "images" / "agent"
WIKI_IMAGE_DIR = BASE_DIR / "images" / "wiki"

_state: dict[str, object] = {}


class TickThread(threading.Thread):
    """Runs one tick function on its own interval. There are two of
    these -- see lifespan() -- so local session progress (fast) isn't
    held hostage by the GitHub-polling cadence (slow).
    """

    def __init__(self, name: str, tick_fn: Callable[[], None], interval_seconds: int):
        super().__init__(daemon=True, name=f"factory-{name}")
        self.tick_fn = tick_fn
        self.interval_seconds = interval_seconds
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick_fn()
            except Exception:
                logger.exception("%s tick failed", self.name)
            self._stop.wait(self.interval_seconds)

    def stop(self) -> None:
        self._stop.set()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    store.init_db(settings.db_path)
    _seed_builtin_skills()
    try:
        model_registry.refresh(settings)
    except Exception as exc:
        # The model server may not be up yet; the registry keeps what it has.
        logger.warning("could not discover models from the model server: %s", exc)
    store.fail_interrupted_wiki_indexes()
    for repo in settings.repos:
        store.create_repo(repo)
    runner = DockerRunner(settings.agent_image_tag, settings.wiki_image_tag, isolate=settings.egress_isolation)
    # Closed and archived sessions' workspaces, if any outlived them.
    runner.remove_finished_volumes([store.workspace_of(s) for s in store.list_sessions()
                                    if s["status"] in ("closed", "archived")])
    runner.ensure_image(AGENT_IMAGE_DIR)
    runner.ensure_image(WIKI_IMAGE_DIR, tag=settings.wiki_image_tag)
    if settings.egress_isolation:
        model_host, model_port = settings.model_host_port
        runner.ensure_egress(BASE_DIR / "app", settings.egress_allow, model_host, model_port,
                             tools_port=settings.tools_port)
    else:
        logger.warning("FACTORY_EGRESS=open: agent containers can reach the host and the internet")
    gh = GitHubClient(settings.github_token, settings.github_bot_username)
    # The push_branch tool runs its helper container through the same runner.
    github_tools.configure(runner, settings.model_host_port[1])
    scheduler = Scheduler(settings, runner, gh)
    fast_thread = TickThread("fast", scheduler.tick_fast, settings.fast_poll_interval_seconds)
    slow_thread = TickThread("slow", scheduler.tick_slow, settings.poll_interval_seconds)
    fast_thread.start()
    slow_thread.start()
    _state["scheduler"] = scheduler
    _state["gh"] = gh
    wiki = WikiIndexer(settings, runner)
    # Build containers outlive this process; pick up their output again.
    wiki.resume()
    _state["wiki"] = wiki
    scheduler.wiki = wiki  # rebuilds wikis that merges made out of date
    _state["threads"] = [fast_thread, slow_thread]
    tools_server = _start_tools_server(settings.tools_port)
    logger.info(
        "Agent Factory started, watching %s every %ss (session progress every %ss)",
        settings.repos, settings.poll_interval_seconds, settings.fast_poll_interval_seconds,
    )
    yield
    fast_thread.stop()
    slow_thread.stop()
    tools_server.should_exit = True


def _seed_builtin_skills() -> None:
    """Puts the skills in skills/ into the library, keeping your edits."""
    for path in sorted(BUILTIN_SKILLS_DIR.glob("*/SKILL.md")):
        content = path.read_text(encoding="utf-8")
        try:
            name, description = parse_skill(content)
        except ValueError as exc:
            logger.warning("skipping built-in skill %s: %s", path.parent.name, exc)
            continue
        outcome = store.seed_builtin_skill(name, description, content)
        if outcome == "kept":
            logger.info("built-in skill %s has your edits, so this version of Bertha left it alone", name)
        elif outcome != "current":
            logger.info("built-in skill %s %s", name, outcome)


def _start_tools_server(port: int) -> uvicorn.Server:
    """The GitHub tool server (app/github_tools.py) on its own port, so agent
    containers can be given a route to it without a route to this API."""
    if not any(getattr(r, "path", None) == "/context/mcp" for r in github_tools.app.routes):
        github_tools.app.include_router(context_tools.router)  # the context tools share the port and keys
        github_tools.app.include_router(model_relay.router)  # and so does the model relay
    server = uvicorn.Server(uvicorn.Config(github_tools.app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=lambda: asyncio.run(server.serve()), name="factory-tools", daemon=True).start()
    return server


app = FastAPI(title="Agent Factory", lifespan=lifespan)

# The UI is a separate Next.js dev/prod server on its own port, not
# served from here -- it needs CORS to call this API cross-origin.
app.add_middleware(
    CORSMiddleware,
    # 3001 too: when another web dev server already holds 3000, Next
    # moves the UI to 3001 and the API would otherwise reject its preflights.
    allow_origins=[
        "http://localhost:3000", "http://127.0.0.1:3000",
        "http://localhost:3001", "http://127.0.0.1:3001",
    ],
    allow_methods=["*"],
    allow_headers=["*"],
)


class MessageIn(BaseModel):
    text: str


class NewSessionIn(BaseModel):
    session_type: str
    repo: str | None = None
    prompt: str | None = None
    # A registered model key. Omitted, the session gets the default.
    model: str | None = None
    # Eval runs: commit in the workspace, but never push or open a PR.
    dry_run: bool = False
    # Give the agent Bertha's GitHub tools for the session's repo.
    github_tools: bool = False
    # Write a spec for review on a draft PR before building (app/specs.py).
    spec_first: bool = False
    # An issue in the repo this session works on: the PR closes it, a spec is
    # named after it, and its text is the prompt when none is given.
    issue_number: int | None = None


class RepoIn(BaseModel):
    full_name: str


class WikiIndexIn(BaseModel):
    force: bool = False


def _repo_or_404(repo_id: int) -> dict:
    repo = store.get_repo(repo_id)
    if not repo:
        raise HTTPException(404, "repo not found")
    return repo


def _get_or_404(session_id: int) -> dict:
    session = store.get_session(session_id)
    if not session:
        raise HTTPException(404, "session not found")
    return session


@app.get("/api/sessions")
def api_list_sessions():
    return store.list_sessions()


@app.get("/api/sessions/by-ref/{ref}")
def api_get_session_by_ref(ref: str):
    session = store.get_session_by_ref(ref)
    if not session:
        raise HTTPException(404, "session not found")
    return session


@app.get("/api/sessions/{session_id}")
def api_get_session(session_id: int):
    return _get_or_404(session_id)


@app.get("/api/sessions/{session_id}/logs")
def api_get_logs(session_id: int):
    _get_or_404(session_id)
    return store.list_logs(session_id)


# How often a session's event stream checks for changes, and how far back it
# looks each time. Two threads can commit log writes out of timestamp order,
# so each check also re-reads the last couple of seconds and skips anything
# already sent.
EVENTS_CHECK_SECONDS = 0.2
EVENTS_LOOKBACK_SECONDS = 2.0
# Each stream ends after this long and the browser reconnects, picking up
# where it left off. A stream that never ended would hold up the server's
# shutdown (and every `--reload`) for as long as the page stayed open.
EVENTS_MAX_SECONDS = 25.0
EVENTS_RETRY_MS = 500


def _sse(event: str, data: Any, event_id: float | None = None) -> str:
    head = f"id: {event_id!r}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data)}\n\n"


async def _session_events(session_id: int, request: Request, resume_from: float | None):
    """A snapshot of the session and its logs, then each change as it lands:
    `session` when the row changes, `logs` with every entry added or changed
    (an ask reply arrives as the same entry, growing). Each event's id is how
    far the logs have been sent; a reconnect passes it back (Last-Event-ID)
    and gets the session and what changed since, instead of a new snapshot."""
    yield f"retry: {EVENTS_RETRY_MS}\n\n"
    session = await asyncio.to_thread(store.get_session, session_id)
    if resume_from is None:
        logs = await asyncio.to_thread(store.list_logs, session_id)
        sent = {log["id"]: log["updated_at"] for log in logs}
        since = max((log["updated_at"] or 0 for log in logs), default=0.0)
        yield _sse("snapshot", {"session": session, "logs": logs}, since)
    else:
        sent, since = {}, resume_from
        if session:
            yield _sse("session", session, since)
    session_seen = session["updated_at"] if session else None
    ends_at = time.monotonic() + EVENTS_MAX_SECONDS
    while time.monotonic() < ends_at and not await request.is_disconnected():
        await asyncio.sleep(EVENTS_CHECK_SECONDS)
        session = await asyncio.to_thread(store.get_session, session_id)
        if session is None:
            yield _sse("gone", {})
            return
        if session["updated_at"] != session_seen:
            session_seen = session["updated_at"]
            yield _sse("session", session, since)
        changed = await asyncio.to_thread(store.logs_changed_since, session_id, since - EVENTS_LOOKBACK_SECONDS)
        fresh = [log for log in changed if sent.get(log["id"]) != log["updated_at"]]
        for log in fresh:
            sent[log["id"]] = log["updated_at"]
            since = max(since, log["updated_at"])
        if fresh:
            yield _sse("logs", fresh, since)


@app.get("/api/sessions/{session_id}/events")
def api_session_events(session_id: int, request: Request):
    _get_or_404(session_id)
    try:
        resume_from = float(request.headers["last-event-id"])
    except (KeyError, ValueError):
        resume_from = None
    return StreamingResponse(
        _session_events(session_id, request, resume_from),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
    )


@app.post("/api/sessions/{session_id}/review")
def api_start_review(session_id: int):
    """QC reviews this session's pull request, in a new session."""
    session = _get_or_404(session_id)
    if session.get("review_of"):
        raise HTTPException(400, "this is a review session; review the session it checked instead")
    scheduler: Scheduler = _state["scheduler"]  # type: ignore[assignment]
    try:
        return scheduler.start_review(session, by="you")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/sessions/{session_id}/ci")
def api_session_ci(session_id: int):
    """The session's pull request and its CI checks; {"pr": null} without one."""
    session = _get_or_404(session_id)
    if not session["pr_number"] or not session["repo"]:
        return {"pr": None}
    try:
        return {"pr": github_tools.ci_summary(session["repo"], session["pr_number"])}
    except github_tools.ToolError as exc:
        return {"pr": None, "error": str(exc)}


@app.post("/api/sessions/{session_id}/message")
def api_send_message(session_id: int, body: MessageIn):
    _get_or_404(session_id)
    store.set_pending_message(session_id, body.text)
    # You've stepped in, so Bertha's automatic CI fixes start counting again.
    store.update_session(session_id, ci_fix_attempts=0)
    store.append_log(session_id, "user_message", body.text)
    return store.get_session(session_id)


class SessionModelIn(BaseModel):
    # A registered model key pins the session to it. "auto" or null hands the
    # session back to per-turn routing.
    model: str | None = None


@app.put("/api/sessions/{session_id}/model")
def api_set_session_model(session_id: int, body: SessionModelIn):
    _get_or_404(session_id)
    if body.model in (None, "", "auto"):
        store.update_session(session_id, model_pinned=0)
        store.append_log(session_id, "system", "Model set to automatic routing")
    else:
        chosen = store.get_model(body.model)
        if not chosen or not providers.usable(chosen):
            raise HTTPException(400, f"model {body.model} is not an enabled model")
        store.update_session(session_id, model=chosen["key"], model_pinned=1)
        store.append_log(session_id, "system", f"Model pinned to {chosen['key']}")
    return store.get_session(session_id)


@app.post("/api/sessions/{session_id}/stop")
def api_stop_session(session_id: int):
    session = _get_or_404(session_id)
    scheduler: Scheduler = _state["scheduler"]  # type: ignore[assignment]
    if not scheduler.stop_turn(session):
        raise HTTPException(409, "session is not running")
    return store.get_session(session_id)


def _teardown_volume(session_id: int, scheduler: Scheduler) -> None:
    """Deletes the session's docker volume -- its git clone and
    OpenCode's own conversation state. harness_session_id is cleared
    alongside it so a later Reopen starts a fresh OpenCode session
    instead of trying to -resume one whose backing data is gone.
    """
    session = store.get_session(session_id)
    if session:
        scheduler.runner.remove_volume(store.workspace_of(session))
    store.update_session(session_id, harness_session_id=None)


@app.post("/api/sessions/{session_id}/close")
def api_close_session(session_id: int):
    session = _get_or_404(session_id)
    scheduler: Scheduler = _state["scheduler"]  # type: ignore[assignment]
    if session["status"] == "running":
        scheduler.stop_turn(session)
    _teardown_volume(session_id, scheduler)
    store.update_session(
        session_id, status="closed", container_id=None, pending_message=None, attention=None
    )
    store.append_log(session_id, "system", "Closed from UI")
    return store.get_session(session_id)


@app.post("/api/sessions/{session_id}/archive")
def api_archive_session(session_id: int):
    session = _get_or_404(session_id)
    scheduler: Scheduler = _state["scheduler"]  # type: ignore[assignment]
    if session["status"] == "running":
        scheduler.stop_turn(session)
    _teardown_volume(session_id, scheduler)
    store.update_session(
        session_id, status="archived", container_id=None, pending_message=None, attention=None
    )
    store.append_log(session_id, "system", "Archived from UI")
    return store.get_session(session_id)


@app.post("/api/sessions/{session_id}/reopen")
def api_reopen_session(session_id: int):
    session = _get_or_404(session_id)
    # Only queue a turn if there's actually something to send; otherwise
    # it just goes back to waiting, like a freshly created session.
    status = "queued" if session["pending_message"] else "idle"
    store.update_session(session_id, status=status, attention=None)
    store.append_log(session_id, "system", "Reopened from UI")
    return store.get_session(session_id)


def _derive_title(prompt: str | None) -> str:
    text = (prompt or "").strip().splitlines()[0] if (prompt or "").strip() else ""
    if len(text) > 72:
        text = text[:71].rstrip() + "…"
    return text or "New session"


def _issue_reference(prompt: str, repo: str) -> int | None:
    """The one issue a code prompt is about, if it plainly names one: an issue
    URL in the repo, "issue 12", or a bare #12 in a short prompt. A longer
    prompt mentioning #12 in passing isn't linked, since the PR would close
    it; the agent can still read it."""
    clear = {int(n) for n in re.findall(rf"github\.com/{re.escape(repo)}/issues/(\d+)", prompt, re.I)}
    clear |= {int(n) for n in re.findall(r"\bissue\s+#?(\d+)\b", prompt, re.I)}
    bare = {int(n) for n in re.findall(r"(?<![\w/&])#(\d+)\b", prompt)}
    numbers = clear | bare
    if len(numbers) != 1:
        return None
    return numbers.pop() if clear or len(prompt) <= 200 else None


@app.post("/api/sessions")
def api_new_session(body: NewSessionIn):
    if body.session_type not in ("ask", "code"):
        raise HTTPException(400, "session_type must be 'ask' or 'code'")
    if body.spec_first and (body.session_type != "code" or not body.repo):
        raise HTTPException(400, "a spec-first session needs to be a code session with a repo")
    title = _derive_title(body.prompt)
    prompt = (body.prompt or "").strip()
    linked_from_prompt = False
    if body.issue_number is not None and (body.session_type != "code" or not body.repo):
        raise HTTPException(400, "linking an issue needs a code session with a repo")
    if body.issue_number is None and body.session_type == "code" and body.repo:
        body.issue_number = _issue_reference(prompt, body.repo)
        linked_from_prompt = body.issue_number is not None
    if body.issue_number is not None:
        gh: GitHubClient = _state["gh"]  # type: ignore[assignment]
        try:
            issue = gh.get_issue(body.repo, body.issue_number)
        except Exception:
            issue = None
        if issue is None or issue["pull_request"]:
            if not linked_from_prompt:
                raise HTTPException(400, f"#{body.issue_number} isn't an issue in {body.repo}")
            body.issue_number, linked_from_prompt = None, False  # a PR, or a number that isn't one
        else:
            issue_text = f"{issue['title']}\n\n{issue['body']}".strip()
            # The issue's text goes with the task, so the agent starts with it.
            body.prompt = f"{prompt}\n\n---\n\nIssue #{issue['number']}: {issue_text}" if prompt else issue_text
            if not prompt or not linked_from_prompt or len(prompt) <= 80:
                title = issue["title"]
    settings = get_settings()
    if body.model:
        chosen = store.get_model(body.model)
        if not chosen or not providers.usable(chosen):
            raise HTTPException(400, f"model {body.model} is not an enabled model")
        model_key = chosen["key"]
    else:
        default = model_registry.default_model(settings)
        model_key = default["key"] if default else None
    session_id = store.create_session(
        session_type=body.session_type,
        repo=body.repo,
        issue_number=body.issue_number,
        title=title,
        pending_message=body.prompt,
        model=model_key,
        # A model the user picked stays on this session; the default is routed per turn.
        model_pinned=bool(body.model),
        dry_run=body.dry_run,
        github_tools=body.github_tools and bool(body.repo),
        spec_first=body.spec_first,
    )
    store.append_log(session_id, "system", f"Started a new {body.session_type} session"
                     + (", spec first" if body.spec_first else "")
                     + (f", linked to issue #{body.issue_number}" if body.issue_number else "")
                     + (" (found in the prompt)" if linked_from_prompt else ""))
    if body.prompt:
        store.append_log(session_id, "user_message", body.prompt)
    return store.get_session(session_id)


@app.get("/api/repos")
def api_list_repos():
    return store.list_repos()


@app.post("/api/repos")
def api_create_repo(body: RepoIn):
    full_name = body.full_name.strip()
    if "/" not in full_name:
        raise HTTPException(400, "expected owner/repo")
    store.create_repo(full_name)
    return store.list_repos()


@app.delete("/api/repos/{repo_id}")
def api_delete_repo(repo_id: int):
    store.delete_repo(repo_id)
    return store.list_repos()


@app.get("/api/repos/{repo_id}/metadata")
def api_repo_metadata(repo_id: int):
    repo = _repo_or_404(repo_id)
    gh: GitHubClient = _state["gh"]  # type: ignore[assignment]
    github, github_error = None, None
    try:
        github = gh.repo_info(repo["full_name"])
    except Exception as exc:
        github_error = str(exc) or type(exc).__name__
    sessions = [s for s in store.list_sessions() if s["repo"] == repo["full_name"]]
    return {
        "repo": repo,
        "github": github,
        "github_error": github_error,
        "sessions": {
            "total": len(sessions),
            "active": sum(1 for s in sessions if s["status"] not in ("closed", "archived")),
            "with_pr": sum(1 for s in sessions if s["pr_number"] is not None),
        },
        "wiki": store.get_wiki_index(repo["full_name"]),
    }


@app.get("/api/repos/{repo_id}/wiki")
def api_get_wiki(repo_id: int):
    repo = _repo_or_404(repo_id)
    return {
        "index": store.get_wiki_index(repo["full_name"]),
        "pages": store.list_wiki_pages(repo["full_name"]),
    }


@app.get("/api/repos/{repo_id}/wiki/pages/{slug}")
def api_get_wiki_page(repo_id: int, slug: str):
    repo = _repo_or_404(repo_id)
    page = store.get_wiki_page(repo["full_name"], slug)
    if not page:
        raise HTTPException(404, "wiki page not found")
    return page


@app.post("/api/repos/{repo_id}/wiki/index")
def api_index_wiki(repo_id: int, body: WikiIndexIn | None = None):
    repo = _repo_or_404(repo_id)
    wiki: WikiIndexer = _state["wiki"]  # type: ignore[assignment]
    if not wiki.start(repo["full_name"], force=bool(body and body.force)):
        raise HTTPException(409, "this repo's wiki is already being indexed")
    return api_get_wiki(repo_id)


# -- skills library -----------------------------------------------------

class SkillIn(BaseModel):
    content: str


class SkillMetadataIn(BaseModel):
    metadata: dict[str, str]


class RepoSkillIn(BaseModel):
    enabled: bool


def _skill_or_404(skill_id: int) -> dict:
    skill = store.get_skill(skill_id)
    if not skill:
        raise HTTPException(404, "skill not found")
    return skill


@app.get("/api/skills")
def api_list_skills():
    return store.list_skills()


@app.post("/api/skills")
def api_save_skill(body: SkillIn):
    try:
        name, description = parse_skill(body.content)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    skill, created = store.save_skill(name, description, body.content)
    return {**skill, "created": created}


@app.get("/api/skills/by-name/{name}")
def api_get_skill_by_name(name: str):
    skill = store.get_skill_by_name(name)
    if not skill:
        raise HTTPException(404, "skill not found")
    return skill


@app.get("/api/skills/{skill_id}")
def api_get_skill(skill_id: int):
    return _skill_or_404(skill_id)


@app.put("/api/skills/{skill_id}/metadata")
def api_set_skill_metadata(skill_id: int, body: SkillMetadataIn):
    _skill_or_404(skill_id)
    for key, value in body.metadata.items():
        if not key.strip() or len(key) > 64 or len(value) > 500:
            raise HTTPException(400, "metadata keys must be 1-64 characters and values 500 at most")
    store.set_skill_metadata(skill_id, {k.strip(): v for k, v in body.metadata.items()})
    return _skill_or_404(skill_id)


@app.delete("/api/skills/{skill_id}")
def api_delete_skill(skill_id: int):
    if _skill_or_404(skill_id).get("builtin"):
        raise HTTPException(400, "built-in skills ship with Bertha and can't be deleted; edit it instead")
    store.delete_skill(skill_id)
    return {"ok": True}


@app.get("/api/repos/{repo_id}/skills")
def api_repo_skills(repo_id: int):
    repo = _repo_or_404(repo_id)
    return store.library_for_repo(repo["full_name"])


class AutoReviewIn(BaseModel):
    on: bool


@app.put("/api/repos/{repo_id}/auto-review")
def api_set_auto_review(repo_id: int, body: AutoReviewIn):
    _repo_or_404(repo_id)
    store.set_repo_auto_review(repo_id, body.on)
    return store.get_repo(repo_id)


@app.put("/api/repos/{repo_id}/skills/{skill_id}")
def api_set_repo_skill(repo_id: int, skill_id: int, body: RepoSkillIn):
    repo = _repo_or_404(repo_id)
    if _skill_or_404(skill_id).get("builtin"):
        raise HTTPException(400, "built-in skills are on for every repo")
    store.set_repo_skill(repo["full_name"], skill_id, body.enabled)
    return store.library_for_repo(repo["full_name"])


# -- models -------------------------------------------------------------

class ModelIn(BaseModel):
    tier: str | None = None
    description: str | None = None
    enabled: bool | None = None
    # Hosted models only; null clears. A local model's context is what its server reports.
    context_length: int | None = None
    price_in: float | None = None
    price_out: float | None = None


class HostedModelIn(BaseModel):
    provider: str
    model_id: str


# -- schedules -------------------------------------------------------------

class ScheduleIn(BaseModel):
    name: str
    prompt: str
    cron: str
    timezone: str
    repo: str | None = None
    timeout_minutes: int = 60
    model: str | None = None
    session_type: str = "code"
    github_tools: bool = False
    enabled: bool = True


class CronPreviewIn(BaseModel):
    cron: str
    timezone: str


def _validate_schedule(body: ScheduleIn) -> float | None:
    """Checks a schedule and returns its next run time (UTC epoch)."""
    if not body.name.strip() or not body.prompt.strip():
        raise HTTPException(400, "a schedule needs a name and a prompt")
    if body.session_type not in ("ask", "code"):
        raise HTTPException(400, "session_type must be 'ask' or 'code'")
    if not 1 <= body.timeout_minutes <= 24 * 60:
        raise HTTPException(400, "the timeout must be between 1 minute and 24 hours")
    if body.repo and body.repo not in {r["full_name"] for r in store.list_repos()}:
        raise HTTPException(400, f"{body.repo} isn't a registered repo")
    if body.github_tools and not body.repo:
        raise HTTPException(400, "GitHub tools need a repo")
    if body.model:
        chosen = store.get_model(body.model)
        if not chosen or not providers.usable(chosen):
            raise HTTPException(400, f"model {body.model} is not an enabled model")
    try:
        ZoneInfo(body.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(400, f"unknown time zone {body.timezone}")
    try:
        return cron.next_run(body.cron, body.timezone, datetime.now(timezone.utc)).timestamp()
    except cron.CronError as exc:
        raise HTTPException(400, f"cron: {exc}")


def _schedule_view(schedule: dict) -> dict:
    return {**schedule, "last_run": store.last_schedule_run(schedule["id"])}


def _schedule_or_404(schedule_id: int) -> dict:
    schedule = store.get_schedule(schedule_id)
    if not schedule:
        raise HTTPException(404, "schedule not found")
    return schedule


@app.get("/api/schedules")
def api_list_schedules():
    return [_schedule_view(s) for s in store.list_schedules()]


@app.post("/api/schedules")
def api_create_schedule(body: ScheduleIn):
    next_run_at = _validate_schedule(body)
    schedule_id = store.create_schedule(**body.model_dump(), next_run_at=next_run_at if body.enabled else None)
    return _schedule_view(store.get_schedule(schedule_id))


@app.post("/api/schedules/preview")
def api_preview_cron(body: CronPreviewIn):
    try:
        ZoneInfo(body.timezone)
        times = cron.upcoming(body.cron, body.timezone, datetime.now(timezone.utc), count=5)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HTTPException(400, str(exc) or "unknown time zone")
    return {"next": [t.timestamp() for t in times]}


@app.get("/api/schedules/{schedule_id}")
def api_get_schedule(schedule_id: int):
    return _schedule_view(_schedule_or_404(schedule_id))


@app.put("/api/schedules/{schedule_id}")
def api_update_schedule(schedule_id: int, body: ScheduleIn):
    _schedule_or_404(schedule_id)
    next_run_at = _validate_schedule(body)
    store.update_schedule(schedule_id, **body.model_dump(), next_run_at=next_run_at if body.enabled else None)
    return _schedule_view(store.get_schedule(schedule_id))


@app.delete("/api/schedules/{schedule_id}")
def api_delete_schedule(schedule_id: int):
    _schedule_or_404(schedule_id)
    store.delete_schedule(schedule_id)
    return {"ok": True}


@app.post("/api/schedules/{schedule_id}/run")
def api_run_schedule_now(schedule_id: int):
    schedule = _schedule_or_404(schedule_id)
    scheduler: Scheduler = _state["scheduler"]  # type: ignore[assignment]
    return scheduler.start_schedule_run(schedule, time.time())


@app.get("/api/schedules/{schedule_id}/runs")
def api_schedule_runs(schedule_id: int):
    _schedule_or_404(schedule_id)
    return store.list_schedule_runs(schedule_id)


# -- GitHub changes made by a session --------------------------------------

@app.get("/api/sessions/{session_id}/github")
def api_session_github_calls(session_id: int):
    _get_or_404(session_id)
    return store.list_tool_calls(session_id)


@app.post("/api/sessions/{session_id}/github/undo")
def api_undo_session_github(session_id: int):
    session = _get_or_404(session_id)
    if session["status"] in ("running", "queued"):
        raise HTTPException(409, "stop the session before undoing its GitHub changes")
    results = github_tools.undo_session(session_id)
    store.append_log(session_id, "system",
                     f"Undid {sum(r['undone'] for r in results)} GitHub change(s) from the UI")
    return results


# -- spec-first sessions ------------------------------------------------------

@app.get("/api/sessions/{session_id}/spec")
def api_session_spec(session_id: int):
    """The session's spec as it is on its branch, with where to review it."""
    session = _get_or_404(session_id)
    if not session.get("spec_phase"):
        raise HTTPException(404, "this session has no spec")
    gh: GitHubClient = _state["gh"]  # type: ignore[assignment]
    path, branch = session.get("spec_path"), session.get("branch_name")
    content = gh.file_at(session["repo"], path, branch) if path and branch and session["pr_number"] else None
    return {
        "phase": session["spec_phase"],
        "path": path,
        "content": content,
        "url": f"https://github.com/{session['repo']}/blob/{branch}/{path}" if content else None,
        "pr_url": f"https://github.com/{session['repo']}/pull/{session['pr_number']}" if session["pr_number"] else None,
    }


def _spec_in_review_or_409(session_id: int) -> dict:
    session = _get_or_404(session_id)
    if session.get("spec_phase") != "review":
        raise HTTPException(409, "the spec isn't waiting on review")
    if session["status"] in ("running", "queued"):
        raise HTTPException(409, "wait for the current turn to finish")
    return session


@app.post("/api/sessions/{session_id}/spec/approve")
def api_approve_spec(session_id: int):
    session = _spec_in_review_or_409(session_id)
    scheduler: Scheduler = _state["scheduler"]  # type: ignore[assignment]
    scheduler.approve_spec(session, "you, in Bertha", from_ui=True)
    return store.get_session(session_id)


@app.post("/api/sessions/{session_id}/spec/abandon")
def api_abandon_spec(session_id: int):
    session = _spec_in_review_or_409(session_id)
    scheduler: Scheduler = _state["scheduler"]  # type: ignore[assignment]
    scheduler.abandon_spec(session, "you, in Bertha", from_ui=True)
    return store.get_session(session_id)


@app.get("/api/security")
def api_security():
    """How well agent containers are contained, for the Settings screen."""
    settings = get_settings()
    gh: GitHubClient = _state["gh"]  # type: ignore[assignment]
    try:
        token, token_error = gh.token_info(), None
    except Exception as exc:
        token, token_error = None, str(exc) or type(exc).__name__
    repos = []
    for repo in store.list_repos():
        try:
            protected = gh.repo_info(repo["full_name"])["default_branch_protected"]
        except Exception:
            protected = None
        repos.append({"full_name": repo["full_name"], "default_branch_protected": protected})
    limits = agent_settings.current()
    return {
        "egress_isolation": settings.egress_isolation,
        "egress_allow": settings.egress_allow,
        "agent_user": "node (uid 1000), without the GitHub token",
        "container_limits": {
            "memory_gb": limits["container_memory_gb"],
            "cpus": limits["container_cpus"],
            "pids": agent_settings.CONTAINER_PIDS_LIMIT,
        },
        "token": token,
        "token_error": token_error,
        "repos": repos,
    }


# -- agent context notes (app/agent_context.py) ------------------------


class ContextNoteIn(BaseModel):
    title: str | None = None
    body: str | None = None
    status: str | None = None


class VoteIn(BaseModel):
    delta: int


def _note_or_404(note_id: int) -> dict[str, Any]:
    note = store.get_context_note(note_id)
    if not note:
        raise HTTPException(404, "no such note")
    return note


@app.get("/api/context-notes")
def api_list_context_notes(repo: str | None = None, status: str | None = None):
    return store.list_context_notes(repo=repo, status=status)


@app.patch("/api/context-notes/{note_id}")
def api_update_context_note(note_id: int, body: ContextNoteIn):
    _note_or_404(note_id)
    fields = {k: v.strip() for k, v in body.model_dump().items() if v is not None}
    if fields.get("status") and fields["status"] not in store.CONTEXT_STATUSES:
        raise HTTPException(400, f"status must be one of {', '.join(store.CONTEXT_STATUSES)}")
    if ("title" in fields and not fields["title"]) or ("body" in fields and not fields["body"]):
        raise HTTPException(400, "a note needs a title and a body")
    if fields:
        store.update_context_note(note_id, **fields)
    return store.get_context_note(note_id)


@app.post("/api/context-notes/{note_id}/vote")
def api_vote_context_note(note_id: int, body: VoteIn):
    _note_or_404(note_id)
    if body.delta not in (1, -1):
        raise HTTPException(400, "delta must be 1 or -1")
    store.vote_context_note(note_id, body.delta)
    return store.get_context_note(note_id)


@app.get("/api/settings")
def api_get_settings():
    return agent_settings.describe()


@app.put("/api/settings")
def api_update_settings(body: dict[str, Any]):
    try:
        store.set_settings_values(agent_settings.validate_update(body))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return agent_settings.describe()


class ReviewersIn(BaseModel):
    # Model keys; null or "" is Auto.
    reviewer_model: str | None = None
    reviewer_backup_model: str | None = None


@app.get("/api/reviewers")
def api_get_reviewers():
    """Which models QC reviews on, set on the Models page."""
    return model_registry.reviewer_choices()


@app.put("/api/reviewers")
def api_set_reviewers(body: ReviewersIn):
    values = body.model_dump()
    for key in values.values():
        if key and not store.get_model(key):
            raise HTTPException(400, f"{key} isn't a registered model")
    store.set_settings_values({k: v or "" for k, v in values.items()})
    return model_registry.reviewer_choices()


@app.get("/api/models")
def api_list_models():
    # usable: enabled, and its provider is still set up in .env, so it can be chosen.
    return [{**m, "usable": providers.usable(m)} for m in store.list_models()]


@app.post("/api/models/refresh")
def api_refresh_models():
    try:
        return model_registry.refresh(get_settings())
    except Exception as exc:
        raise HTTPException(502, f"could not reach the model server: {exc}")


@app.post("/api/models")
def api_add_model(body: HostedModelIn):
    """Adds one of a hosted provider's models."""
    try:
        return model_registry.add_hosted(get_settings(), body.provider, body.model_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"could not reach {body.provider}: {exc}")


@app.patch("/api/models/{key}")
def api_update_model(key: str, body: ModelIn):
    model = store.get_model(key)
    if not model:
        raise HTTPException(404, "model not found")
    if body.tier is not None and body.tier not in model_registry.TIERS:
        raise HTTPException(400, f"tier must be one of {', '.join(model_registry.TIERS)}")
    sent = body.model_dump(exclude_unset=True)
    hosted_only = {"context_length", "price_in", "price_out"} & set(sent)
    if hosted_only and not providers.is_hosted(model["provider"]):
        raise HTTPException(400, f"a local model's {', '.join(sorted(hosted_only))} can't be set")
    for name in ("context_length", "price_in", "price_out"):
        if (sent.get(name) or 0) < 0:
            raise HTTPException(400, f"{name} can't be negative")
    # Prices and context can be cleared; the rest can only be changed.
    fields = {k: v for k, v in sent.items() if v is not None or k in hosted_only}
    store.update_model(key, **fields)
    return store.get_model(key)


@app.delete("/api/models/{key}")
def api_delete_model(key: str):
    """Removes a hosted model. Local models are rediscovered from the server,
    so they're disabled instead."""
    model = store.get_model(key)
    if not model:
        raise HTTPException(404, "model not found")
    if not providers.is_hosted(model["provider"]):
        raise HTTPException(400, "local models can't be removed; disable it instead")
    store.delete_model(key)
    return {"ok": True}


@app.get("/api/providers")
def api_list_providers():
    """Providers and the model settings in .env, which the Models page shows read-only."""
    return providers.describe(get_settings())


@app.get("/api/providers/{provider}/models")
def api_provider_models(provider: str):
    """What a hosted provider offers, to choose models to add from."""
    settings = get_settings()
    if not providers.is_hosted(provider) or provider not in providers.BY_ID:
        raise HTTPException(404, "no such hosted provider")
    if not providers.configured(settings, provider):
        raise HTTPException(400, f"{providers.label(settings, provider)} isn't set up in .env")
    try:
        return providers.available_models(settings, provider)
    except Exception as exc:
        raise HTTPException(502, f"could not reach {providers.label(settings, provider)}: {exc}")


