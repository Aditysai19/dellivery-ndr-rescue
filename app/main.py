"""FastAPI app for Dellivery NDR Rescue (Part 4: + per-brand config, eval harness).

Routes:
  GET  /  and  /health
  POST /api/webhooks/tms                              (wake-up only, payload ignored)
  POST /api/eval/conversations                        (only when ENABLE_EVAL_HOOKS=true)
  POST /api/eval/conversations/{id}/messages          (only when ENABLE_EVAL_HOOKS=true)

Customer chat UI / API:
  GET  /chat, GET /chat/{conversation_id}             (static shell; token lives in #fragment)
  GET  /api/chat/conversations/{id}                   (X-Chat-Token header)
  POST /api/chat/conversations/{id}/messages          (X-Chat-Token header)

Ops console (signed HttpOnly cookie):
  GET  /ops/login, POST /ops/login, POST /ops/logout, GET /ops
  GET  /api/ops/me
  GET  /api/ops/brands                                 (per-brand JSON configs, ops only)
  GET  /api/ops/conversations?view=&q=&status=&limit=&offset=
  POST /api/ops/conversations                         ({"awb": ...}, starts/returns chat)
  GET  /api/ops/conversations/{id}                    (transcript + draft + jobs + reminder + timeline)
  POST /api/ops/conversations/{id}/takeover
  POST /api/ops/conversations/{id}/reply              ({"text": ...})
  GET  /api/ops/timeline?awb=&limit=
  GET  /api/ops/metrics
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from .agent import handle_customer_message, start_conversation
from .auth import (
    OPS_COOKIE_NAME,
    check_ops_credentials,
    make_session_token,
    verify_chat_token,
    verify_session_token,
)
from .clients import ClientPool
from .brands import load_brand_configs
from .clock import now_utc
from .config import Settings, get_settings
from .db import SessionLocal, init_db
from .ingest import upsert_ndr
from .llm import build_extractor
from .llm.base import BaseExtractor
from .metrics import compute_metrics
from .models import Conversation, Message
from .ops import (
    OpsError,
    chat_page_url,
    chat_state,
    conversation_detail,
    list_conversations,
    list_timeline,
    send_operator_message,
    serialize_message,
    serialize_timeline,
    start_conversation_from_tms,
    takeover_conversation,
)
from .redact import SafeLogFilter
from .tms.errors import TmsAuthError, TmsError, TmsNotFoundError
from .worker import WorkerThread

log = logging.getLogger("ndr.app")

STATIC_DIR = Path(__file__).resolve().parent / "static"
CSP_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def configure_app_logging(settings: Settings) -> None:
    """Attach one redacting stream handler to the `ndr` logger tree (idempotent)."""
    logger = logging.getLogger("ndr")
    logger.setLevel(getattr(logging, str(settings.log_level or "INFO").upper(), logging.INFO))
    if not any(getattr(h, "_ndr_safe", False) for h in logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        handler.addFilter(SafeLogFilter())
        handler._ndr_safe = True  # type: ignore[attr-defined]
        logger.addHandler(handler)
    logger.propagate = False


class EvalConversationIn(BaseModel):
    awb: str = Field(min_length=1, max_length=64)
    tms_api_key: str = Field(min_length=1, max_length=256)


class EvalMessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class OpsConversationIn(BaseModel):
    awb: str = Field(min_length=1, max_length=64)


class OpsReplyIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


def create_app(
    *,
    settings: Settings | None = None,
    session_factory: sessionmaker | None = None,
    transport: Any = None,
    extractor: BaseExtractor | None = None,
    init_database: bool = True,
    now_fn: Callable[[], datetime] = now_utc,
    client_pool: ClientPool | None = None,
) -> FastAPI:
    """Build the FastAPI app. Tests inject settings, a session factory and a fake TMS transport."""
    settings = settings or get_settings()
    sessions = session_factory or SessionLocal
    ext = extractor if extractor is not None else build_extractor(settings)
    owns_pool = client_pool is None
    pool = client_pool or ClientPool(settings, transport=transport)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_app_logging(settings)
        if init_database:
            init_db()
        if settings.background_worker_enabled:
            worker = WorkerThread(
                sessions,
                settings=settings,
                client_for=pool.for_conversation,
                extractor=ext,
                now_fn=now_fn,
            )
            app.state.worker = worker
            worker.start()
        try:
            yield
        finally:
            worker_obj = getattr(app.state, "worker", None)
            if worker_obj is not None:
                worker_obj.stop()
            app.state.worker = None
            if owns_pool:
                pool.close()

    app = FastAPI(title="Dellivery NDR Rescue", version="0.4.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.extractor = ext
    app.state.clients = pool
    app.state.worker = None
    app.state.now_fn = now_fn

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if (
            path.startswith("/ops")
            or path.startswith("/chat")
            or path.startswith("/api/")
            or path.startswith("/static/")
        ):
            response.headers.setdefault("Content-Security-Policy", CSP_POLICY)
        if path.startswith("/ops") or path.startswith("/chat") or path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    def get_session() -> Iterator[Session]:
        db = sessions()
        try:
            yield db
        finally:
            db.close()

    def require_eval_hooks() -> None:
        if not settings.enable_eval_hooks:
            raise HTTPException(status_code=404, detail="Not Found")

    def _page(name: str) -> HTMLResponse:
        path = STATIC_DIR / name
        if not path.is_file():
            raise HTTPException(status_code=500, detail="UI asset missing")
        return HTMLResponse(path.read_text(encoding="utf-8"))

    def _ops_user(request: Request) -> str | None:
        return verify_session_token(
            request.cookies.get(OPS_COOKIE_NAME), settings, now=now_fn()
        )

    def require_ops_user(request: Request) -> str:
        user = _ops_user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="Ops login required")
        return user

    def _require_chat_token(request: Request, conversation_id: int) -> None:
        if not verify_chat_token(conversation_id, request.headers.get("x-chat-token"), settings):
            raise HTTPException(status_code=403, detail="Invalid chat link")

    def _reply_payload(conversation_id: int, conv: Conversation, reply: Any) -> dict[str, Any]:
        return {
            "conversation_id": conv.id,
            "status": conv.status,
            "outcome": conv.outcome,
            "language": conv.language,
            "silent": bool(reply.silent),
            "reply": reply.text,
            "template": reply.template,
            "handover": bool(reply.handover or conv.human_takeover),
        }

    def _handle_message_route(db: Session, conv: Conversation, text: str) -> dict[str, Any]:
        client = pool.for_conversation(conv)
        if client is None:
            raise HTTPException(
                status_code=503, detail="No TMS API key configured for this conversation"
            )
        try:
            reply = handle_customer_message(
                db,
                conv,
                text,
                client=client,
                extractor=ext,
                settings=settings,
                now=now_fn(),
                secret=settings.session_secret.get_secret_value(),
                backoff_base=0.05,
                backoff_max=1.0,
            )
        except Exception as exc:
            db.rollback()
            # Log the exception type only: never customer text or PII.
            log.error(
                "Message handling failed for conversation %s (%s)",
                conv.id,
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=500, detail="Internal error while handling the message"
            )
        db.refresh(conv)
        # Build messages list for API response, derived from the same text as payload["reply"].
        # If payload["reply"] is a non-empty string, messages[0]["text"] = payload["reply"].
        # Otherwise messages = [] (only when the reply field is empty/silent).
        payload = _reply_payload(conv.id, conv, reply)
        if payload["reply"] and payload["reply"].strip():
            payload["messages"] = [{"text": payload["reply"]}]
        else:
            payload["messages"] = []
        return payload

    # ------------------------------------------------------------------ basics
    @app.get("/")
    def root() -> dict[str, Any]:
        return {
            "service": "Dellivery NDR Rescue",
            "version": app.version,
            "health": "/health",
            "ops_console": "/ops",
        }

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "app": settings.app_name,
            "llm_provider": getattr(ext, "name", "unknown"),
            "eval_hooks": bool(settings.enable_eval_hooks),
            "background_worker": bool(settings.background_worker_enabled),
        }

    # --------------------------------------------------------------- webhooks
    @app.post("/api/webhooks/tms")
    async def tms_webhook(request: Request) -> dict[str, Any]:
        """Wake-up trigger only. The payload shape is unknown, so contents are ignored."""
        body = await request.body()
        try:
            if body:
                json.loads(body)
        except Exception:
            pass  # malformed body is fine: still just a wake-up
        woken = False
        worker_obj = getattr(app.state, "worker", None)
        if worker_obj is not None:
            try:
                worker_obj.wake()
                woken = True
            except Exception:  # pragma: no cover - defensive
                woken = False
        log.info("TMS webhook wake-up received (%d bytes); payload ignored", len(body))
        return {"ok": True, "wake": woken}

    # -------------------------------------------------------------- eval hooks
    @app.post("/api/eval/conversations", dependencies=[Depends(require_eval_hooks)])
    def create_eval_conversation(
        payload: EvalConversationIn, db: Session = Depends(get_session)
    ) -> dict[str, Any]:
        awb = payload.awb.strip()
        api_key = payload.tms_api_key.strip()
        if not awb or not api_key:
            raise HTTPException(status_code=422, detail="awb and tms_api_key are required")
        client = pool.for_key(api_key)
        assert client is not None
        try:
            listing = client.list_ndr(awb=awb)
        except TmsAuthError:
            raise HTTPException(status_code=401, detail="TMS rejected the API key")
        except TmsNotFoundError:
            raise HTTPException(status_code=404, detail="AWB not found")
        except TmsError:
            raise HTTPException(status_code=502, detail="TMS unavailable while looking up the AWB")

        items = [
            item for item in (listing.get("data") or [])
            if isinstance(item, dict) and item.get("ndr_id") and item.get("awb") == awb
        ]
        if not items:
            raise HTTPException(status_code=404, detail="No NDR found for this AWB")
        open_items = [i for i in items if str(i.get("status") or "open").lower() == "open"]
        item = open_items[0] if open_items else items[0]
        tms_status = "open" if open_items else str(item.get("status") or "closed")

        now = now_fn()
        try:
            ndr, _ = upsert_ndr(db, item, tms_status=tms_status, now=now)
        except (KeyError, TypeError, ValueError):
            db.rollback()
            raise HTTPException(status_code=502, detail="TMS returned an unexpected NDR payload")

        existing = db.scalar(select(Conversation).where(Conversation.ndr_id == ndr.ndr_id))
        if existing is not None:
            conv, created = existing, False
            db.commit()
        else:
            conv, created = start_conversation(
                db, ndr, settings=settings, now=now, tms_api_key=api_key
            )
            db.commit()

        first = db.scalar(
            select(Message)
            .where(Message.conversation_id == conv.id, Message.role == "agent")
            .order_by(Message.id.asc())
            .limit(1)
        )
        if created and app.state.worker is not None:
            app.state.worker.wake()
        return {
            "conversation_id": conv.id,
            "messages": [{"text": first.body if first is not None else ""}],
            "ndr_id": conv.ndr_id,
            "awb": conv.awb,
            "status": conv.status,
            "language": conv.language,
            "created": created,
            "agent_message": first.body if first is not None else None,
            "template": first.template_id if first is not None else None,
            "chat_url": chat_page_url(conv.id, settings),
        }

    @app.post("/api/eval/conversations/{conversation_id}/messages", dependencies=[Depends(require_eval_hooks)])
    def post_eval_message(
        conversation_id: int, payload: EvalMessageIn, db: Session = Depends(get_session)
    ) -> dict[str, Any]:
        conv = db.get(Conversation, conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return _handle_message_route(db, conv, payload.text)

    # -------------------------------------------------------------- chat pages
    @app.get("/chat", response_class=HTMLResponse)
    def chat_home() -> HTMLResponse:
        return _page("chat.html")

    @app.get("/chat/{conversation_id}", response_class=HTMLResponse)
    def chat_page(conversation_id: int) -> HTMLResponse:
        _ = conversation_id
        # The shell is public and contains no data; the token stays in the #fragment
        # and the API validates it via the X-Chat-Token header.
        return _page("chat.html")

    @app.get("/api/chat/conversations/{conversation_id}")
    def chat_get(
        conversation_id: int, request: Request, db: Session = Depends(get_session)
    ) -> dict[str, Any]:
        _require_chat_token(request, conversation_id)
        conv = db.get(Conversation, conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return chat_state(db, conv)

    @app.post("/api/chat/conversations/{conversation_id}/messages")
    def chat_post(
        conversation_id: int,
        payload: EvalMessageIn,
        request: Request,
        db: Session = Depends(get_session),
    ) -> dict[str, Any]:
        _require_chat_token(request, conversation_id)
        conv = db.get(Conversation, conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return _handle_message_route(db, conv, payload.text)

    # -------------------------------------------------------------- ops pages
    @app.get("/ops/login", response_class=HTMLResponse)
    def ops_login_page(request: Request, error: str | None = None) -> Any:
        if _ops_user(request) is not None:
            return RedirectResponse(url="/ops", status_code=303)
        html = (STATIC_DIR / "ops_login.html").read_text(encoding="utf-8")
        marker = "<!--LOGIN_ERROR-->"
        if error:
            html = html.replace(
                marker, '<p class="form-error" role="alert">Invalid username or password.</p>'
            )
        else:
            html = html.replace(marker, "")
        return HTMLResponse(html)

    @app.post("/ops/login")
    async def ops_login(request: Request) -> RedirectResponse:
        raw = await request.body()
        if len(raw) > 8192:
            return RedirectResponse(url="/ops/login?error=1", status_code=303)
        form = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True, max_num_fields=10)
        username = (form.get("username") or [""])[0].strip()
        password = (form.get("password") or [""])[0]
        if not check_ops_credentials(username, password, settings):
            log.warning("Ops login failed")
            return RedirectResponse(url="/ops/login?error=1", status_code=303)
        token = make_session_token(username, settings, now=now_fn())
        response = RedirectResponse(url="/ops", status_code=303)
        response.set_cookie(
            OPS_COOKIE_NAME,
            token,
            max_age=int(settings.ops_session_ttl_hours) * 3600,
            httponly=True,
            samesite="lax",
            secure=str(settings.app_env).strip().lower() in ("production", "prod"),
            path="/",
        )
        return response

    @app.post("/ops/logout")
    def ops_logout() -> RedirectResponse:
        response = RedirectResponse(url="/ops/login", status_code=303)
        response.delete_cookie(OPS_COOKIE_NAME, path="/")
        return response

    @app.get("/ops", response_class=HTMLResponse)
    def ops_home(request: Request) -> Any:
        if _ops_user(request) is None:
            return RedirectResponse(url="/ops/login", status_code=303)
        return _page("ops.html")

    # --------------------------------------------------------------- ops API
    @app.get("/api/ops/me")
    def ops_me(user: str = Depends(require_ops_user)) -> dict[str, Any]:
        return {"username": user}

    @app.get("/api/ops/brands")
    def ops_brands(_user: str = Depends(require_ops_user)) -> dict[str, Any]:
        configs = load_brand_configs(settings)
        return {"brands": [configs[key].to_dict() for key in sorted(configs)]}

    @app.get("/api/ops/conversations")
    def ops_list(
        view: str = "all",
        q: str = "",
        status: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        _user: str = Depends(require_ops_user),
        db: Session = Depends(get_session),
    ) -> dict[str, Any]:
        try:
            return list_conversations(
                db, view=view, q=q, status=status, limit=limit, offset=offset
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    @app.post("/api/ops/conversations")
    def ops_start_conversation(
        payload: OpsConversationIn,
        _user: str = Depends(require_ops_user),
        db: Session = Depends(get_session),
    ) -> dict[str, Any]:
        awb = payload.awb.strip()
        if not awb:
            raise HTTPException(status_code=422, detail="awb is required")
        client = pool.for_conversation(None)
        if client is None:
            raise HTTPException(
                status_code=503, detail="TMS_API_KEY is not configured on the server"
            )
        try:
            conv, created = start_conversation_from_tms(
                db, client, awb, settings=settings, now=now_fn()
            )
        except OpsError as exc:
            db.rollback()
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)
        except TmsAuthError:
            db.rollback()
            raise HTTPException(status_code=502, detail="TMS rejected the server API key")
        except TmsNotFoundError:
            db.rollback()
            raise HTTPException(status_code=404, detail="AWB not found")
        except TmsError:
            db.rollback()
            raise HTTPException(
                status_code=502, detail="TMS unavailable while looking up the AWB"
            )
        db.commit()
        if created and app.state.worker is not None:
            app.state.worker.wake()
        detail = conversation_detail(db, conv.id, settings=settings)
        return {"created": created, **detail}

    @app.get("/api/ops/conversations/{conversation_id}")
    def ops_detail(
        conversation_id: int,
        _user: str = Depends(require_ops_user),
        db: Session = Depends(get_session),
    ) -> dict[str, Any]:
        try:
            return conversation_detail(db, conversation_id, settings=settings)
        except OpsError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    @app.post("/api/ops/conversations/{conversation_id}/takeover")
    def ops_takeover(
        conversation_id: int,
        user: str = Depends(require_ops_user),
        db: Session = Depends(get_session),
    ) -> dict[str, Any]:
        try:
            conv, changed = takeover_conversation(
                db, conversation_id, operator=user, now=now_fn()
            )
        except OpsError as exc:
            db.rollback()
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)
        db.commit()
        detail = conversation_detail(db, conv.id, settings=settings)
        return {"changed": changed, **detail}

    @app.post("/api/ops/conversations/{conversation_id}/reply")
    def ops_reply(
        conversation_id: int,
        payload: OpsReplyIn,
        user: str = Depends(require_ops_user),
        db: Session = Depends(get_session),
    ) -> dict[str, Any]:
        try:
            message = send_operator_message(
                db, conversation_id, payload.text, operator=user, now=now_fn()
            )
        except ValueError as exc:
            db.rollback()
            raise HTTPException(status_code=422, detail=str(exc))
        except OpsError as exc:
            db.rollback()
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)
        db.commit()
        return {"ok": True, "message": serialize_message(message, include_template=True)}

    @app.get("/api/ops/timeline")
    def ops_timeline(
        awb: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        _user: str = Depends(require_ops_user),
        db: Session = Depends(get_session),
    ) -> dict[str, Any]:
        wanted = (awb or "").strip() or None
        try:
            events = list_timeline(db, awb=wanted, limit=limit)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        return {"awb": wanted, "events": [serialize_timeline(e) for e in events]}

    @app.get("/api/ops/metrics")
    def ops_metrics(
        _user: str = Depends(require_ops_user),
        db: Session = Depends(get_session),
    ) -> dict[str, Any]:
        return compute_metrics(db, settings, now=now_fn())

    return app


app = create_app()
