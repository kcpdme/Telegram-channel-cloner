"""Password-protected page for choosing chats and topics to copy."""

import asyncio
import hmac
import os
from pathlib import Path

os.chdir(Path(__file__).resolve().parents[1])

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from webapp import engine

STATIC = Path(__file__).resolve().parent / "static"
PASSWORD_FILE = Path(os.environ.get("WEB_PASSWORD_FILE", Path.cwd() / ".web_password"))
COOKIE = "tgbackup"
_fails: dict[str, tuple[int, float]] = {}


def _password() -> str:
    try:
        secret = PASSWORD_FILE.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"Missing password file {PASSWORD_FILE}") from exc
    if len(secret) < 12:
        raise RuntimeError("Password file is too short")
    return secret


def _token() -> str:
    return hmac.new(_password().encode("utf-8"), b"tg-backup-ok", "sha256").hexdigest()


def _authorized(request: Request) -> bool:
    given = request.cookies.get(COOKIE, "")
    return hmac.compare_digest(given, _token())


def require(request: Request) -> None:
    if not _authorized(request):
        raise HTTPException(status_code=401, detail="Sign in first")


class LoginBody(BaseModel):
    password: str = ""


class StartBody(BaseModel):
    source_id: str
    dest_id: str
    use_topics: bool = False
    topic_ids: list[int] = Field(default_factory=list)
    start_over: bool = False


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _password()
    await engine.connect()
    watcher = asyncio.create_task(engine.watch_session())
    try:
        yield
    finally:
        watcher.cancel()
        await engine.disconnect()


app = FastAPI(title="Telegram backup", lifespan=lifespan)


@app.middleware("http")
async def no_cache(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
async def health():
    return {"ok": True}


@app.post("/api/login")
async def login(body: LoginBody, request: Request):
    import time

    host = request.client.host if request.client else "local"
    count, locked_until = _fails.get(host, (0, 0.0))
    now = time.time()
    if locked_until > now:
        raise HTTPException(status_code=429, detail="Too many tries. Wait a minute.")
    if not hmac.compare_digest(body.password.strip(), _password()):
        count += 1
        _fails[host] = (count, now + 60 if count >= 8 else 0.0)
        raise HTTPException(status_code=401, detail="Wrong password")
    _fails.pop(host, None)
    response = JSONResponse({"ok": True})
    response.set_cookie(COOKIE, _token(), httponly=True, samesite="strict", path="/", max_age=60 * 60 * 24 * 14)
    return response


@app.post("/api/logout")
async def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE, path="/")
    return response


@app.get("/api/me")
async def me(request: Request):
    require(request)
    try:
        who = await engine.account()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return who


@app.get("/api/chats")
async def chats(request: Request, refresh: bool = False):
    require(request)
    try:
        return {"chats": await engine.list_chats(refresh=refresh)}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/topics")
async def topics(request: Request, chat_id: str):
    require(request)
    try:
        return await engine.list_topics(chat_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/checkpoint")
async def saved(request: Request, source_id: str, dest_id: str):
    require(request)
    return engine.checkpoint(source_id, dest_id)


@app.get("/api/job")
async def current_job(request: Request):
    require(request)
    return engine.job_snapshot()


@app.post("/api/job")
async def start(request: Request, body: StartBody):
    require(request)
    try:
        return await engine.start_job(body.source_id, body.dest_id, body.use_topics, body.topic_ids, body.start_over)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/job/stop")
async def stop(request: Request):
    require(request)
    return await engine.stop_job()
