"""AI Copper Maker's server: puts the modules together and serves the page."""
import asyncio
from contextlib import asynccontextmanager

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

import agent
import apk
import backup
import calendars
import chats
import code_runner
import core
import db
import files_api
import game_files
import games
import image_api
import lsp
import mail
import mailspring
import model_library
import ollama_model
import project_check
import project_run
import projects
import rea
import routines
import search_api
import settings_api
import skills
import system_api
from procs import kill_tree
from security import LocalOnlyMiddleware


@asynccontextmanager
async def lifespan(app: FastAPI):
    with db.connection() as conn:
        db._migrate_from_json(conn)
    routines.scheduler = AsyncIOScheduler()
    routines.scheduler.start()
    routines._load_and_schedule_routines()
    routines.scheduler.add_job(mail._check_new_mail, IntervalTrigger(minutes=5), id="mail-poll", replace_existing=True)
    # Runs once now (fire-and-forget — 3 network calls to provider APIs
    # shouldn't delay the app actually starting to serve requests) and every
    # 24h after, so a configured cloud default silently going stale gets
    # caught automatically instead of sitting unnoticed for months.
    asyncio.create_task(model_library._validate_cloud_defaults())
    routines.scheduler.add_job(model_library._validate_cloud_defaults, IntervalTrigger(hours=24), id="cloud-model-check", replace_existing=True)
    # Same idea for the curated CATALOG (Ollama registry entries +
    # OpenRouter free-tier entries): a hand-edited list goes stale the same
    # way — an entry gets renamed/pulled from its registry and the app never
    # notices until a user's pull 404s. See _validate_catalog()'s own note.
    asyncio.create_task(model_library._validate_catalog())
    routines.scheduler.add_job(model_library._validate_catalog, IntervalTrigger(hours=24), id="catalog-check", replace_existing=True)
    # Same idea for the Language Servers panel: rust-analyzer/pylsp/
    # typescript-language-server/bash-language-server are all externally-
    # managed tools this app never updates on its own.
    asyncio.create_task(lsp._check_lsp_updates())
    routines.scheduler.add_job(lsp._check_lsp_updates, IntervalTrigger(hours=24), id="lsp-update-check", replace_existing=True)
    # NOTE: this app uses a custom lifespan, which means @app.on_event
    # handlers never fire — anything that must run at boot (skill/vendor
    # import) or shutdown (LSP client cleanup) has to be wired in HERE.
    await skills._register_builtin_skills()
    yield
    routines.scheduler.shutdown(wait=False)
    await ollama_model.release()
    # A "Run Code" dev server (npx expo start / flutter run) is deliberately
    # left running in the background after its request ends — kill any that
    # are still alive rather than leaking them past this process's lifetime.
    # Shutdown must actually wait for these to die (with a kill fallback)
    # instead of firing a signal and returning immediately — otherwise the
    # process can sit in a "stopping" state indefinitely on a slow child,
    # which is what was tripping the OS's TimeoutStopFailureMode=abort
    # (SIGABRT + coredump) under systemd during ordinary restarts.
    child_procs = [s.get("process") for s in project_run.RUNNING_PROJECT_RUNS.values()]
    for proc in child_procs:
        await kill_tree(proc)
    for client in lsp._lsp_clients.values():
        try:
            if client.proc and client.proc.returncode is None:
                client.proc.terminate()
        except Exception:
            pass
    all_procs = child_procs + [c.proc for c in lsp._lsp_clients.values()]
    for proc in all_procs:
        if not proc:
            continue
        try:
            await asyncio.wait_for(proc.wait(), timeout=3)
        except (TimeoutError, asyncio.TimeoutError):
            try:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:
                pass
        except Exception:
            pass

app = FastAPI(title="AI Copper Maker", lifespan=lifespan)
app.add_middleware(LocalOnlyMiddleware)

# No CORS middleware, deliberately: the frontend is served from this same
# origin so it doesn't need one, and this API has no authentication of its
# own while it can read/write files, execute code, and read mail. With
# allow_origins=["*"], any webpage you visit could drive all of it
# cross-origin from the browser. Same-origin requests need no CORS headers;
# everything else is denied by the browser by default — which is what we
# want here.

for module in (
    code_runner, project_check, project_run, system_api, search_api, image_api, files_api,
    model_library, agent, lsp, apk, projects, chats,
    settings_api, mail, mailspring, calendars, skills, routines, backup, rea, games, game_files,
):
    app.include_router(module.router)

# ── Serve Frontend ─────────────────────────────────────────────────────────────

class NoCacheStaticFiles(StaticFiles):
    """This app's frontend is a single actively-edited HTML file — browser
    caching here just causes confusing "why isn't my fix showing up" sessions
    where a backend restart doesn't matter because the browser tab is still
    holding an old cached copy. "no-cache" still lets the browser keep a copy,
    but makes it ask whether that copy is current before every use."""
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response

if core.FRONTEND_DIR.exists():
    app.mount("/", NoCacheStaticFiles(directory=str(core.FRONTEND_DIR), html=True), name="frontend")
