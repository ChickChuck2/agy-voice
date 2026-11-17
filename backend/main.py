"""
backend/main.py - Servidor FastAPI do AGY-Voice (CasaOS Docker & Vercel Serverless).

Conecta a GUI Web (`agy-voice.vercel.app` ou painel CasaOS `:8091`) ao Serviço Local
que roda no PC Windows onde o Antigravity IDE está aberto.
"""

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import logging
import os
import urllib.request
from typing import Any, Dict, List, Optional, Set

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend import firebase_service, storage

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("agyvoice.backend")

IS_VERCEL = bool(os.getenv("VERCEL"))

# Cache em memória do último estado conhecido do PC (usado pelo SSE no CasaOS)
pc_state_cache: Dict[str, Any] = {}
sse_subscribers: Set[asyncio.Queue] = set()


async def notify_sse_subscribers(event_data: Dict[str, Any]) -> None:
    if not sse_subscribers:
        return
    formatted = f"data: {json.dumps(event_data, ensure_ascii=False)}\n\n"
    for q in list(sse_subscribers):
        try:
            await q.put(formatted)
        except Exception:
            sse_subscribers.discard(q)


def _try_direct_lan_request(pc_ip: str, port: int, path: str, payload: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """
    Quando o backend está rodando no CasaOS (mesma rede LAN do PC Windows),
    tenta falar direto via HTTP com o mini-servidor local do PC (:8092) em < 15ms!
    Se falhar ou se estiver na Vercel, usa o Firebase Firestore transparente.
    """
    if IS_VERCEL or not pc_ip:
        return None
    url = f"http://{pc_ip}:{port}/{path.lstrip('/')}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    method = "POST" if payload is not None else "GET"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=1.2) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


async def fetch_live_pc_state() -> Dict[str, Any]:
    """Obtém o estado do PC preferindo LAN direta (no CasaOS) com fallback imediato para Firestore."""
    global pc_state_cache
    cfg = storage.get_settings()
    lan_ip = cfg.get("target_pc_ip") or pc_state_cache.get("local_ip") or ""
    lan_port = int(cfg.get("target_pc_port") or 8092)

    if not IS_VERCEL and lan_ip:
        direct_state = await asyncio.to_thread(_try_direct_lan_request, lan_ip, lan_port, "/status", None)
        if direct_state and direct_state.get("pc_online"):
            direct_state["connection_mode"] = "lan_direct"
            pc_state_cache = direct_state
            return direct_state

    if firebase_service.is_firebase_enabled():
        cloud_state = await asyncio.to_thread(firebase_service.fetch_pc_state)
        cloud_state["connection_mode"] = "cloud_firestore"
        pc_state_cache = cloud_state
        return cloud_state

    return pc_state_cache or {"pc_online": False, "ide_connected": False, "assistant_state": "OFFLINE", "recent_messages": []}


async def background_state_sync_loop() -> None:
    """Loop contínuo no CasaOS para atualizar os clientes SSE em tempo real."""
    last_signature = ""
    while True:
        try:
            state = await fetch_live_pc_state()
            sig_obj = {
                "online": state.get("pc_online"),
                "ide": state.get("ide_connected"),
                "state": state.get("assistant_state"),
                "busy": state.get("agent_busy"),
                "muted": state.get("mic_muted"),
                "auto_read": state.get("auto_read_pc"),
                "msg_count": len(state.get("recent_messages") or []),
                "last_step": (state.get("recent_messages") or [{}])[-1].get("step_index") if state.get("recent_messages") else -1,
            }
            sig = json.dumps(sig_obj, sort_keys=True)
            if sig != last_signature:
                last_signature = sig
                await notify_sse_subscribers({"type": "state_update", "state": state})
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning(f"Erro no loop de sincronização de estado: {e}")
        await asyncio.sleep(1.5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Iniciando servidor AGY-Voice Backend...")
    storage.ensure_settings_file()
    sync_task = None
    if not IS_VERCEL:
        sync_task = asyncio.create_task(background_state_sync_loop())
    yield
    if sync_task:
        sync_task.cancel()
        try:
            await sync_task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title="AGY-Voice Remote Control",
    description="Controle Remoto por Voz e Chat para o Antigravity IDE (CasaOS & Vercel)",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Autenticação por Senha (atualizada conforme solicitado pelo usuário)
APP_PASSWORD = os.getenv("APP_PASSWORD", "112003")
VALID_TOKEN = hashlib.sha256(f"agyvoice:{APP_PASSWORD}".encode()).hexdigest()


class LoginSchema(BaseModel):
    password: str


class SendPromptSchema(BaseModel):
    text: str = Field(..., min_length=1, description="Comando de voz transcrito ou texto digitado para o Antigravity IDE")
    source: str = Field("web_gui", description="Origem: web_voice | web_text | quick_prompt")


class RemoteActionSchema(BaseModel):
    action: str = Field(
        ...,
        description="Ação remota: read_latest_pc | confirm_read_yes | confirm_read_no | stop_speaking_pc | toggle_pc_mic | toggle_auto_read_pc | launch_antigravity | switch_conversation | open_project | new_chat_in_project",
    )
    text: Optional[str] = Field("", description="Texto opcional para leitura ou parâmetro extra")
    conversation_id: Optional[str] = Field(None, description="ID da conversa para switch_conversation")
    project_id: Optional[str] = Field(None, description="ID do projeto para new_chat_in_project")
    project_path: Optional[str] = Field(None, description="Caminho do repositório em B:\\Repos")


class SettingsUpdateSchema(BaseModel):
    target_pc_ip: Optional[str] = None
    target_pc_port: Optional[int] = None
    wakeoncasa_url: Optional[str] = None
    browser_auto_tts: Optional[bool] = None
    quick_prompts: Optional[List[Dict[str, str]]] = None


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and path not in ("/api/auth/login", "/api/auth/verify", "/api/health"):
        token = request.headers.get("X-Auth-Token") or request.query_params.get("token")
        if token != VALID_TOKEN:
            return JSONResponse(status_code=401, content={"detail": "Não autorizado. Faça login."})
    return await call_next(request)


@app.post("/api/auth/login")
def login(creds: LoginSchema):
    if creds.password == APP_PASSWORD:
        return {"token": VALID_TOKEN}
    raise HTTPException(status_code=401, detail="Senha incorreta")


@app.get("/api/auth/verify")
def verify_token(request: Request):
    token = request.headers.get("X-Auth-Token") or request.query_params.get("token")
    return {"valid": token == VALID_TOKEN}


@app.get("/api/health")
def health_check():
    return {
        "status": "ok",
        "service": "AGY-Voice Remote Controller",
        "cloud_sync_enabled": firebase_service.is_firebase_enabled(),
        "is_vercel": IS_VERCEL,
    }


@app.get("/api/status")
async def get_full_status():
    state = await fetch_live_pc_state()
    cfg = storage.get_settings()
    return {
        "state": state,
        "settings": cfg,
        "cloud_sync_enabled": firebase_service.is_firebase_enabled(),
        "is_vercel": IS_VERCEL,
    }


@app.post("/api/chat/send")
async def send_chat_prompt(body: SendPromptSchema):
    clean_text = body.text.strip()
    if not clean_text:
        raise HTTPException(status_code=400, detail="O comando não pode estar vazio.")

    cfg = storage.get_settings()
    lan_ip = cfg.get("target_pc_ip") or pc_state_cache.get("local_ip") or ""
    lan_port = int(cfg.get("target_pc_port") or 8092)

    # 1. Se estiver no CasaOS (mesma LAN), tenta entrega direta instantânea (< 10ms)
    if not IS_VERCEL and lan_ip:
        direct_res = await asyncio.to_thread(
            _try_direct_lan_request,
            lan_ip,
            lan_port,
            "/command",
            {"action": "send_prompt", "text": clean_text, "source": body.source},
        )
        if direct_res and direct_res.get("ok"):
            return {
                "ok": True,
                "delivery": "lan_direct",
                "message": f"Comando injetado diretamente no Antigravity IDE ({lan_ip})!",
                "result": direct_res,
            }

    # 2. Entrega via nuvem (Firebase Firestore) — funciona da Vercel (celular/4G) e como fallback da LAN
    if firebase_service.is_firebase_enabled():
        cmd_doc = await asyncio.to_thread(
            firebase_service.push_remote_command,
            action="send_prompt",
            text=clean_text,
            source=body.source,
        )
        if not cmd_doc:
            raise HTTPException(status_code=502, detail="Falha ao enfileirar comando no Firebase Firestore.")
        return {
            "ok": True,
            "delivery": "cloud_firestore",
            "message": "Comando enviado via nuvem para o PC! O Antigravity IDE receberá em ~1s.",
            "command": cmd_doc,
        }

    raise HTTPException(status_code=503, detail="PC indisponível na LAN e sincronização em nuvem desativada.")


@app.get("/api/projects")
async def get_projects_catalog():
    """
    Retorna o catálogo completo de repositórios em B:\Repos agrupados por categoria
    e com histórico de conversas do Antigravity IDE (com cache em memória).
    """
    cfg = storage.get_settings()
    lan_ip = cfg.get("target_pc_ip") or pc_state_cache.get("local_ip") or ""
    lan_port = int(cfg.get("target_pc_port") or 8092)

    if not IS_VERCEL and lan_ip:
        direct_cat = await asyncio.to_thread(_try_direct_lan_request, lan_ip, lan_port, "/projects", None)
        if direct_cat and direct_cat.get("projects"):
            return direct_cat

    if firebase_service.is_firebase_enabled():
        cloud_cat = await asyncio.to_thread(firebase_service.fetch_projects_catalog)
        if cloud_cat:
            return cloud_cat

    # Fallback caso esteja rodando localmente no PC onde existe B:\Repos
    try:
        from service.workspace_manager import AntigravityWorkspaceManager
        wm = AntigravityWorkspaceManager()
        cat, _, _ = wm.build_projects_and_chats_catalog(force_refresh=False)
        return cat
    except Exception:
        return {"repos_root": "B:\\Repos", "total_projects": 0, "projects": [], "general_conversations": []}


@app.post("/api/chat/action")
async def trigger_remote_action(body: RemoteActionSchema):
    cfg = storage.get_settings()
    lan_ip = cfg.get("target_pc_ip") or pc_state_cache.get("local_ip") or ""
    lan_port = int(cfg.get("target_pc_port") or 8092)
    payload_dict = {
        "action": body.action,
        "text": body.text or "",
        "conversation_id": body.conversation_id,
        "project_id": body.project_id,
        "project_path": body.project_path,
        "source": "web_action",
    }

    # 1. Tentativa direta via LAN (quando rodando no CasaOS)
    if not IS_VERCEL and lan_ip:
        direct_res = await asyncio.to_thread(
            _try_direct_lan_request,
            lan_ip,
            lan_port,
            "/command",
            payload_dict,
        )
        if direct_res and direct_res.get("ok"):
            return {"ok": True, "delivery": "lan_direct", "result": direct_res}

    # 2. Envio via Firebase Firestore
    if firebase_service.is_firebase_enabled():
        cmd_doc = await asyncio.to_thread(
            firebase_service.push_remote_command,
            action=body.action,
            text=body.text or "",
            source="web_action",
            extra={k: v for k, v in payload_dict.items() if v and k not in ("action", "text", "source")},
        )
        if not cmd_doc:
            raise HTTPException(status_code=502, detail="Falha ao enviar ação para o Firebase Firestore.")
        return {"ok": True, "delivery": "cloud_firestore", "command": cmd_doc}

    raise HTTPException(status_code=503, detail="Não foi possível entregar a ação ao PC.")


@app.get("/api/settings")
def read_settings():
    return storage.get_settings()


@app.put("/api/settings")
def save_settings(body: SettingsUpdateSchema):
    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    updated = storage.update_settings(payload)
    return {"ok": True, "settings": updated}


@app.get("/api/stream-status")
async def stream_status():
    if IS_VERCEL:
        async def vercel_generator():
            state = await fetch_live_pc_state()
            yield f"data: {json.dumps({'type': 'state_update', 'state': state}, ensure_ascii=False)}\n\n"
        return StreamingResponse(vercel_generator(), media_type="text/event-stream")

    queue: asyncio.Queue = asyncio.Queue()
    sse_subscribers.add(queue)

    async def event_generator():
        initial_state = await fetch_live_pc_state()
        yield f"data: {json.dumps({'type': 'state_update', 'state': initial_state}, ensure_ascii=False)}\n\n"
        try:
            while True:
                data = await queue.get()
                yield data
        except asyncio.CancelledError:
            pass
        finally:
            sse_subscribers.discard(queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")
if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/")
    def serve_index():
        return FileResponse(os.path.join(STATIC_DIR, "index.html"))
