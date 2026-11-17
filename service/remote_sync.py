"""
service/remote_sync.py - Ponte de Sincronização Nuvem (Firestore) + Servidor HTTP LAN (:8092)
para o Serviço Local do Windows (`service/main.py`).

Permite que o seu painel em `agy-voice.vercel.app` (ou no CasaOS) controle o Antigravity IDE
deste computador à distância:
1. Publica a cada ~2s (ou instantaneamente em mudanças de estado) o status do PC,
   qual projeto está aberto no Antigravity IDE e as últimas mensagens da conversa.
2. Escuta comandos remotos vindos do Firebase Firestore (`agyvoice_commands`) e também
   expõe um mini-servidor HTTP local na porta `8092` para entrega instantânea (< 10ms) na LAN pelo CasaOS.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

# Garante que o pacote raiz (onde está `backend/firebase_service.py`) esteja no sys.path
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend import firebase_service
from logger import dbg


def get_local_lan_ip() -> str:
    """Descobre o IP da placa de rede local (ex: 192.168.x.x) deste PC Windows."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


class RemoteSyncBridge:
    """Sincroniza o `AntigravityVoiceOrchestrator` com o Firebase Firestore e a rede local (CasaOS)."""

    def __init__(
        self,
        get_state_fn: Callable[[], Dict[str, Any]],
        on_remote_command_fn: Callable[[Dict[str, Any]], Dict[str, Any]],
        lan_port: int = 8092,
        poll_interval_sec: float = 1.6,
    ) -> None:
        self.get_state_fn = get_state_fn
        self.on_remote_command_fn = on_remote_command_fn
        self.lan_port = lan_port
        self.poll_interval_sec = poll_interval_sec

        self.hostname = socket.gethostname()
        self.local_ip = get_local_lan_ip()

        self._stop_event = threading.Event()
        self._ForcePushEvent = threading.Event()
        self._cloud_thread: Optional[threading.Thread] = None
        self._http_thread: Optional[threading.Thread] = None
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._processed_cmd_ids: set[str] = set()

    def trigger_immediate_push(self) -> None:
        """Acorda a thread de nuvem imediatamente quando uma nova mensagem chega ou o estado muda."""
        self._ForcePushEvent.set()

    def start(self) -> None:
        self._stop_event.clear()
        self._start_lan_http_server()

        if firebase_service.is_firebase_enabled():
            self._cloud_thread = threading.Thread(
                target=self._cloud_sync_loop,
                name="CloudSyncLoop",
                daemon=True,
            )
            self._cloud_thread.start()
            dbg.info(
                "CLOUD",
                "Sincronização em tempo real com Firebase Firestore iniciada!",
                project_id=firebase_service.PROJECT_ID,
                local_ip=f"{self.local_ip}:{self.lan_port}",
            )
        else:
            dbg.warn("CLOUD", "Firebase Firestore não configurado; apenas controle LAN local ativo.")

    def stop(self) -> None:
        self._stop_event.set()
        self._ForcePushEvent.set()
        if self._httpd:
            try:
                self._httpd.shutdown()
            except Exception:
                pass
        # Publica estado offline ao encerrar graciosamente
        if firebase_service.is_firebase_enabled():
            try:
                state = self.get_state_fn()
                state["pc_online"] = False
                state["assistant_state"] = "OFFLINE"
                firebase_service.publish_pc_state(state)
            except Exception:
                pass
        dbg.info("CLOUD", "Ponte de sincronização remota encerrada.")

    def _start_lan_http_server(self) -> None:
        bridge = self

        class LanHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass  # Silencia log padrão do BaseHTTPRequestHandler

            def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path.startswith("/status"):
                    state = bridge.get_state_fn()
                    self._send_json(200, state)
                else:
                    self._send_json(404, {"ok": False, "error": "Not found"})

            def do_POST(self) -> None:
                if self.path.startswith("/command"):
                    try:
                        length = int(self.headers.get("Content-Length", "0"))
                        raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                        cmd = json.loads(raw)
                        dbg.info("SYNC", f"Comando direto recebido via LAN (:8092): {cmd.get('action')}", cmd=cmd)
                        result = bridge.on_remote_command_fn(cmd)
                        bridge.trigger_immediate_push()
                        self._send_json(200, {"ok": True, **result})
                    except Exception as exc:
                        dbg.error("SYNC", f"Erro ao processar comando LAN: {exc}")
                        self._send_json(500, {"ok": False, "error": str(exc)})
                else:
                    self._send_json(404, {"ok": False, "error": "Not found"})

        try:
            self._httpd = ThreadingHTTPServer(("0.0.0.0", self.lan_port), LanHandler)
            self._http_thread = threading.Thread(
                target=self._httpd.serve_forever,
                name="LanHttpBridge",
                daemon=True,
            )
            self._http_thread.start()
            dbg.info("SYNC", f"Mini-servidor HTTP LAN escutando em http://{self.local_ip}:{self.lan_port}")
        except Exception as exc:
            dbg.warn("SYNC", f"Porta LAN {self.lan_port} ocupada ou indisponível ({exc}); operando via Firestore.")

    def _cloud_sync_loop(self) -> None:
        last_push_ts = 0.0
        while not self._stop_event.is_set():
            try:
                # 1. Verifica comandos pendentes enviados pela Vercel (`agy-voice.vercel.app`) ou CasaOS
                pending_cmds = firebase_service.poll_pending_commands(max_age_sec=90)
                for cmd in pending_cmds:
                    doc_id = cmd.get("_doc_id") or cmd.get("id") or ""
                    if doc_id and doc_id in self._processed_cmd_ids:
                        firebase_service.delete_command(doc_id)
                        continue

                    if doc_id:
                        self._processed_cmd_ids.add(doc_id)
                        # Deleta do Firestore antes/logo ao iniciar para evitar reexecução
                        firebase_service.delete_command(doc_id)

                    dbg.info(
                        "CLOUD",
                        f"Comando remoto recebido da Nuvem! action={cmd.get('action')}",
                        source=cmd.get("source"),
                        text_preview=str(cmd.get("text") or "")[:80],
                    )
                    try:
                        self.on_remote_command_fn(cmd)
                        self._ForcePushEvent.set()
                    except Exception as cmd_exc:
                        dbg.error("CLOUD", f"Erro ao executar comando remoto ({cmd.get('action')}): {cmd_exc}")

                # 2. Publica estado atualizado do PC + IDE no Firestore a cada ~2.5s ou quando houver mudança imediata
                now = time.perf_counter()
                if self._ForcePushEvent.is_set() or (now - last_push_ts) >= 2.5:
                    self._ForcePushEvent.clear()
                    state_payload = self.get_state_fn()
                    firebase_service.publish_pc_state(state_payload)
                    last_push_ts = time.perf_counter()

            except Exception as loop_exc:
                dbg.warn("CLOUD", f"Aviso no loop de sincronização Firestore: {loop_exc}")

            self._ForcePushEvent.wait(timeout=self.poll_interval_sec)
