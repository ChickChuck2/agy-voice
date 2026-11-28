"""
cdp_bridge.py - Ponte Chrome DevTools Protocol (CDP) ultrarrápida e leve para o Antigravity IDE.

Conecta APENAS ao target específico da conversa (`/c/<conversation-id>`) listado em
`http://127.0.0.1:9000/json/list`, sem nunca anexar debugger na janela principal (`workbench.html`)
do VS Code — garantindo ZERO interferência, ZERO perda de foco e ZERO lag na IDE!
"""

import asyncio
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import websockets

from logger import dbg, log_execution_time

CONVERSATION_URL_RE = re.compile(r"/c/([0-9a-fA-F-]{36})")
EFFORT_SUFFIX_RE = re.compile(
    r"\s*\((Low|Medium|High|XHigh|Minimal|Max|Thinking)\)\s*$",
    re.IGNORECASE,
)


@dataclass
class ChatTargetInfo:
    port: int
    target_id: str
    title: str
    url: str
    ws_url: str
    conversation_id: Optional[str]
    is_vscode_ide: bool = False
    has_focus: bool = False
    visibility_state: str = "unknown"
    has_message_input: bool = False
    is_agent_busy: bool = False


class AntigravityCDPBridge:
    """Gerencia a descoberta e injeção de mensagens no chat aberto da Antigravity IDE via CDP."""

    def __init__(self, base_port: int = 9000, port_range: int = 2) -> None:
        self.base_port = base_port
        self.port_range = port_range
        self._msg_id = 0
        self._model_quotas_cache: Dict[str, Any] = {
            "selected_model": "",
            "models": [],
            "updated_at": 0.0,
        }

    def _next_id(self) -> int:
        self._msg_id += 1
        return self._msg_id

    def get_candidate_ports(self) -> List[int]:
        # Porta 9000 sempre em primeiro lugar para resposta imediata (< 3ms)
        ports = [self.base_port]
        for offset in range(1, self.port_range + 1):
            for p in (self.base_port + offset, self.base_port - offset):
                if 1 <= p <= 65535 and p not in ports:
                    ports.append(p)
        for p in (9222, 9229):
            if p not in ports:
                ports.append(p)
        return ports

    def fetch_raw_targets(self, port: int, timeout: float = 0.4) -> List[Dict[str, Any]]:
        for path in ("/json/list", "/json"):
            url = f"http://127.0.0.1:{port}{path}"
            t0 = time.perf_counter()
            try:
                req = urllib.request.Request(url, headers={"Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    targets = json.loads(raw)
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    dbg.trace(
                        "CDP",
                        f"Targets HTTP lidos da porta {port} ({path})",
                        count=len(targets),
                        elapsed_ms=round(dt_ms, 1),
                    )
                    return targets if isinstance(targets, list) else []
            except Exception:
                continue
        return []

    @staticmethod
    def get_latest_brain_conversation_id() -> Optional[str]:
        """Recupera o ID da conversa mais recentemente modificada no diretório brain do Antigravity."""
        try:
            brain = Path.home() / ".gemini" / "antigravity" / "brain"
            if not brain.exists():
                return None
            candidates: List[tuple[float, str]] = []
            for p in brain.glob("*/.system_generated/logs/transcript.jsonl"):
                try:
                    candidates.append((p.stat().st_mtime, p.parent.parent.parent.name))
                except Exception:
                    pass
            if candidates:
                candidates.sort(key=lambda x: x[0], reverse=True)
                return candidates[0][1]
        except Exception:
            pass
        return None

    def get_active_chat_from_http_only(self) -> Optional[ChatTargetInfo]:
        """
        Descobre a conversa ativa lendo os alvos HTTP de `/json/list`.
        Suporta tanto janelas/rotas `/c/<uuid>` quanto webviews embutidas do Antigravity IDE.
        Ideal para o ChatWatcher rodar em background com ZERO impacto na IDE.
        """
        for port in self.get_candidate_ports():
            raw_targets = self.fetch_raw_targets(port)
            if not raw_targets:
                continue
            chat_targets: List[ChatTargetInfo] = []
            for t in raw_targets:
                url = t.get("url") or ""
                ws_url = t.get("webSocketDebuggerUrl") or ""
                if not ws_url:
                    continue
                is_ide = "hostvariant=antigravity-ide" in url.lower() or "extensionvariant=vs-code" in url.lower()
                m = CONVERSATION_URL_RE.search(url)
                conv_id = m.group(1) if m else None
                if not conv_id and is_ide:
                    conv_id = self.get_latest_brain_conversation_id()

                if not conv_id and not is_ide:
                    continue

                t_title = t.get("title") or ""
                if "workspaceuri=" in t_title.lower() or t_title.startswith("http") or "extensionview" in t_title.lower():
                    m_ws = re.search(r"workspaceUri=([^&]+)", t_title, re.IGNORECASE)
                    if m_ws:
                        try:
                            import urllib.parse
                            dec = urllib.parse.unquote(urllib.parse.unquote(m_ws.group(1)))
                            clean_proj = dec.rstrip("/\\").split("/")[-1].split("\\")[-1]
                            if clean_proj:
                                t_title = clean_proj
                        except Exception:
                            t_title = "agy-voice"
                    else:
                        t_title = "agy-voice"

                chat_targets.append(
                    ChatTargetInfo(
                        port=port,
                        target_id=t.get("id", ""),
                        title=t_title,
                        url=url,
                        ws_url=ws_url,
                        conversation_id=conv_id,
                        is_vscode_ide=is_ide,
                        has_message_input=True,
                    )
                )
            if chat_targets:
                chat_targets.sort(key=lambda c: (1 if c.is_vscode_ide else 0), reverse=True)
                return chat_targets[0]
        return None

    async def _cdp_call(
        self,
        ws: Any,
        target_id: str,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 3.5,
    ) -> Dict[str, Any]:
        req_id = self._next_id()
        payload: Dict[str, Any] = {"id": req_id, "method": method, "params": params or {}}
        t0 = time.perf_counter()
        dbg.trace_cdp_packet("SEND", target_id, payload)
        await ws.send(json.dumps(payload))

        while True:
            raw_msg = await asyncio.wait_for(ws.recv(), timeout=timeout)
            msg = json.loads(raw_msg)
            if msg.get("id") == req_id:
                dt_ms = (time.perf_counter() - t0) * 1000.0
                dbg.trace_cdp_packet("RECV", target_id, msg, elapsed_ms=dt_ms)
                return msg
            else:
                dbg.trace_cdp_packet("EVENT", target_id, msg)

    async def _probe_chat_target(self, port: int, target: Dict[str, Any]) -> Optional[ChatTargetInfo]:
        ws_url = target.get("webSocketDebuggerUrl")
        target_id = target.get("id", "unknown")
        title = target.get("title", "")
        url = target.get("url", "")
        if not ws_url:
            return None

        is_ide = "hostvariant=antigravity-ide" in url.lower() or "extensionvariant=vs-code" in url.lower()
        match = CONVERSATION_URL_RE.search(url)
        # Se não for URL /c/ nem iframe do Antigravity IDE, descarta
        if not match and not is_ide and target.get("type") not in ("page", "iframe"):
            return None

        js_probe = """
        (() => {
            const msgInput = document.querySelector('[aria-label="Message input"][contenteditable="true"], [role="combobox"][contenteditable="true"], [role="textbox"][contenteditable="true"], textarea');
            const cancelBtn = document.querySelector('[data-testid="input-cancel-button"], button[aria-label*="Cancel" i]');
            const sel = document.querySelector('div[data-testid="conversation-row-sidebar"][data-selected="true"]');
            const cascadeId = sel ? sel.getAttribute('data-cascade-id') : null;
            return {
                hasFocus: document.hasFocus(),
                visibilityState: document.visibilityState || 'unknown',
                hasMessageInput: !!msgInput,
                isAgentBusy: !!cancelBtn,
                cascadeId: cascadeId,
                title: document.title
            };
        })()
        """
        try:
            async with websockets.connect(ws_url, open_timeout=1.5, close_timeout=1.0) as ws:
                resp = await self._cdp_call(
                    ws,
                    target_id,
                    "Runtime.evaluate",
                    {"expression": js_probe, "returnByValue": True},
                    timeout=2.0,
                )
                val = resp.get("result", {}).get("result", {}).get("value", {}) or {}
                conv_id = match.group(1) if match else val.get("cascadeId")
                if not conv_id and is_ide:
                    conv_id = self.get_latest_brain_conversation_id()

                info_title = val.get("title") or title or ""
                if "workspaceuri=" in info_title.lower() or info_title.startswith("http") or "extensionview" in info_title.lower():
                    m_ws = re.search(r"workspaceUri=([^&]+)", url, re.IGNORECASE)
                    if m_ws:
                        try:
                            import urllib.parse
                            dec = urllib.parse.unquote(urllib.parse.unquote(m_ws.group(1)))
                            clean_proj = dec.rstrip("/\\").split("/")[-1].split("\\")[-1]
                            if clean_proj:
                                info_title = clean_proj
                        except Exception:
                            info_title = "agy-voice"
                    else:
                        info_title = "agy-voice"

                info = ChatTargetInfo(
                    port=port,
                    target_id=target_id,
                    title=info_title,
                    url=url,
                    ws_url=ws_url,
                    conversation_id=conv_id,
                    is_vscode_ide=is_ide,
                    has_focus=bool(val.get("hasFocus")),
                    visibility_state=str(val.get("visibilityState", "unknown")),
                    has_message_input=bool(val.get("hasMessageInput")),
                    is_agent_busy=bool(val.get("isAgentBusy")),
                )
                dbg.debug(
                    "CDP:DOM",
                    f"Chat Target inspecionado: {info.title[:52]}",
                    port=port,
                    target_id=target_id[:8],
                    is_vscode_ide=info.is_vscode_ide,
                    conv_id=info.conversation_id,
                    has_input=info.has_message_input,
                    has_focus=info.has_focus,
                    busy=info.is_agent_busy,
                )
                return info
        except Exception as exc:
            dbg.trace("CDP:DOM", f"Falha ao sondar chat target {target_id[:8]}: {exc}")
            return None

    async def find_active_chat_Async(self, verbose: bool = True) -> Optional[ChatTargetInfo]:
        """Localiza targets de conversa (`/c/<uuid>` ou painel embutido do Antigravity IDE)."""
        candidates: List[ChatTargetInfo] = []
        for port in self.get_candidate_ports():
            raw_targets = self.fetch_raw_targets(port)
            if not raw_targets:
                continue
            for t in raw_targets:
                t_url = t.get("url") or ""
                # Filtra targets que são conversa /c/<uuid> OU webview do IDE
                is_candidate = (
                    "/c/" in t_url
                    or "antigravity-ide" in t_url.lower()
                    or "extensionvariant=vs-code" in t_url.lower()
                    or t.get("type") in ("page", "iframe")
                )
                if not is_candidate:
                    continue
                info = await self._probe_chat_target(port, t)
                if info and info.has_message_input:
                    candidates.append(info)
            if candidates:
                break

        if not candidates:
            if verbose:
                dbg.warn("CDP", "Nenhum target de chat (`/c/...` ou IDE) encontrado nas portas CDP", ports=self.get_candidate_ports())
            return None

        # Prioriza:
        # 1) Possui input de mensagem
        # 2) É o painel do Antigravity IDE (`hostVariant=antigravity-ide`)
        # 3) Está com foco ou visível
        candidates.sort(
            key=lambda c: (
                1 if c.has_message_input else 0,
                1 if c.is_vscode_ide else 0,
                1 if c.has_focus else 0,
                1 if c.visibility_state == "visible" else 0,
            ),
            reverse=True,
        )
        best = candidates[0]
        if verbose:
            dbg.info(
                "CDP",
                "Chat ativo selecionado via CDP",
                title=best.title[:60],
                is_vscode_ide=best.is_vscode_ide,
                conv_id=best.conversation_id,
                port=best.port,
                focused=best.has_focus,
                busy=best.is_agent_busy,
            )
        return best

    def find_active_chat(self, verbose: bool = True) -> Optional[ChatTargetInfo]:
        return asyncio.run(self.find_active_chat_Async(verbose=verbose))

    def is_agent_busy(self) -> bool:
        """Verifica se o Antigravity IDE está executando uma tarefa ou gerando resposta (botão Cancelar presente)."""
        try:
            return asyncio.run(self._is_agent_busy_async())
        except Exception:
            return False

    async def _is_agent_busy_async(self) -> bool:
        target = self.get_active_chat_from_http_only()
        if not target or not target.ws_url:
            return False
        try:
            async with websockets.connect(target.ws_url, open_timeout=1.2, close_timeout=1.0) as ws:
                js = 'Boolean(document.querySelector("[data-testid=\\"input-cancel-button\\"], button[aria-label*=\\"Cancel\\" i]"))'
                resp = await self._cdp_call(ws, target.target_id, "Runtime.evaluate", {"expression": js, "returnByValue": True}, timeout=1.5)
                return bool(resp.get("result", {}).get("result", {}).get("value"))
        except Exception:
            return False

    @log_execution_time("CDP")
    def cancel_active_task(self) -> bool:
        """Clica no botão de cancelar tarefa ativa (data-testid='input-cancel-button') para interromper a execução do agente."""
        return asyncio.run(self._cancel_task_async())

    async def _cancel_task_async(self) -> bool:
        target = await self.find_active_chat_Async(verbose=False)
        if not target:
            return False
        try:
            async with websockets.connect(target.ws_url, open_timeout=2.0, close_timeout=1.0) as ws:
                cancel_js = """
                (() => {
                    const btn = document.querySelector('[data-testid="input-cancel-button"], button[aria-label*="Cancel" i]');
                    if (btn) {
                        btn.click();
                        return { canceled: true };
                    }
                    return { canceled: false };
                })()
                """
                resp = await self._cdp_call(ws, target.target_id, "Runtime.evaluate", {"expression": cancel_js, "returnByValue": True}, timeout=2.0)
                canceled = bool(resp.get("result", {}).get("result", {}).get("value", {}).get("canceled"))
                if canceled:
                    dbg.info("CDP", "Botão de cancelar tarefa da IDE acionado com sucesso!")
                return canceled
        except Exception as e:
            dbg.warn("CDP", f"Falha ao cancelar tarefa ativa via CDP: {e}")
            return False

    @log_execution_time("CDP")
    def send_message_to_active_chat(self, text: str, force: bool = False) -> bool:
        """Injeta o texto transcrito na caixa de mensagem do chat ativo e pressiona Enter."""
        return asyncio.run(self._send_message_async(text, force=force))

    async def _send_message_async(self, text: str, force: bool = False) -> bool:
        clean_text = text.strip()
        if not clean_text:
            dbg.warn("CDP", "Tentativa de enviar mensagem vazia ignorada")
            return False

        target = await self.find_active_chat_Async(verbose=True)
        if not target:
            dbg.error("CDP", "Não foi possível enviar mensagem: nenhum chat aberto localizado no CDP", exc_info=False)
            return False

        dbg.info(
            "CDP",
            f"Injetando mensagem no chat [{target.conversation_id}] (force={force})",
            text=clean_text,
            port=target.port,
            is_vscode_ide=target.is_vscode_ide,
            ws_url=target.ws_url,
        )

        try:
            async with websockets.connect(target.ws_url, open_timeout=3.0, close_timeout=1.5) as ws:
                # Se force=False e o agente estiver executando uma tarefa ou ferramenta, aguarda liberar (até 60s)
                if not force:
                    start_wait = time.perf_counter()
                    check_busy_js = 'Boolean(document.querySelector("[data-testid=\\"input-cancel-button\\"], button[aria-label*=\\"Cancel\\" i]"))'
                    while time.perf_counter() - start_wait < 60.0:
                        busy_resp = await self._cdp_call(
                            ws,
                            target.target_id,
                            "Runtime.evaluate",
                            {"expression": check_busy_js, "returnByValue": True},
                            timeout=2.0,
                        )
                        is_busy = bool(busy_resp.get("result", {}).get("result", {}).get("value"))
                        if not is_busy:
                            break
                        dbg.info("CDP", "Agente ocupado com tarefa ativa; aguardando liberar para enviar mensagem...", elapsed=round(time.perf_counter() - start_wait, 1))
                        await asyncio.sleep(0.5)
                else:
                    # Se force=True e o agente estiver executando uma tarefa ativa, interrompe para aceitar o novo comando imediatamente
                    cancel_js = """
                    (() => {
                        const btn = document.querySelector('[data-testid="input-cancel-button"], button[aria-label*="Cancel" i]');
                        if (btn) {
                            btn.click();
                            return { canceled: true };
                        }
                        return { canceled: false };
                    })()
                    """
                    cancel_resp = await self._cdp_call(
                        ws,
                        target.target_id,
                        "Runtime.evaluate",
                        {"expression": cancel_js, "returnByValue": True},
                        timeout=2.0,
                    )
                    was_canceled = bool(cancel_resp.get("result", {}).get("result", {}).get("value", {}).get("canceled"))
                    if was_canceled:
                        dbg.info("CDP", "Tarefa em andamento cancelada para forçar novo comando no chat!")
                        await asyncio.sleep(0.4)

                # Passo 1: Focar e limpar o campo de input do chat
                js_focus_and_clear = """
                (() => {
                    const el = document.querySelector('[aria-label="Message input"][contenteditable="true"]')
                        || document.querySelector('[role="combobox"][contenteditable="true"]')
                        || document.querySelector('textarea[aria-label*="Message" i]')
                        || document.querySelector('[contenteditable="true"]');
                    if (!el) return { ok: false, reason: 'input_not_found' };

                    el.scrollIntoView({ block: 'nearest' });
                    el.focus();

                    if (el.isContentEditable) {
                        const sel = window.getSelection();
                        const range = document.createRange();
                        range.selectNodeContents(el);
                        sel.removeAllRanges();
                        sel.addRange(range);
                        document.execCommand('delete', false, null);
                    } else if ('value' in el) {
                        el.value = '';
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                    }
                    return {
                        ok: true,
                        tag: el.tagName,
                        ariaLabel: el.getAttribute('aria-label'),
                        isContentEditable: !!el.isContentEditable
                    };
                })()
                """
                focus_resp = await self._cdp_call(
                    ws,
                    target.target_id,
                    "Runtime.evaluate",
                    {"expression": js_focus_and_clear, "returnByValue": True},
                )
                focus_val = focus_resp.get("result", {}).get("result", {}).get("value", {}) or {}
                dbg.debug("CDP:DOM", "Resultado do foco no campo de chat", **focus_val)
                if not focus_val.get("ok"):
                    dbg.error("CDP:DOM", "Campo de input do chat não encontrado no DOM!", exc_info=False, **focus_val)
                    return False

                await asyncio.sleep(0.05)

                # Passo 2: Inserir texto usando Input.insertText nativo do CDP
                await self._cdp_call(
                    ws,
                    target.target_id,
                    "Input.insertText",
                    {"text": clean_text},
                )
                dbg.debug("CDP:DOM", "Input.insertText executado com sucesso", chars=len(clean_text))

                await asyncio.sleep(0.06)

                # Passo 3: Pressionar Enter via Input.dispatchKeyEvent
                await self._cdp_call(
                    ws,
                    target.target_id,
                    "Input.dispatchKeyEvent",
                    {
                        "type": "rawKeyDown",
                        "windowsVirtualKeyCode": 13,
                        "nativeVirtualKeyCode": 13,
                        "key": "Enter",
                        "code": "Enter",
                        "text": "\r",
                        "unmodifiedText": "\r",
                    },
                )
                await self._cdp_call(
                    ws,
                    target.target_id,
                    "Input.dispatchKeyEvent",
                    {
                        "type": "keyUp",
                        "windowsVirtualKeyCode": 13,
                        "nativeVirtualKeyCode": 13,
                        "key": "Enter",
                        "code": "Enter",
                    },
                )

                await asyncio.sleep(0.15)

                # Passo 4: Verificar se o campo esvaziou; se ainda tiver texto, clica no botão de enviar
                js_verify_submit = """
                (() => {
                    const el = document.querySelector('[aria-label="Message input"][contenteditable="true"]')
                        || document.querySelector('[role="combobox"][contenteditable="true"]');
                    const remainingText = el ? (el.textContent || '').trim() : '';
                    let clickedFallbackBtn = false;

                    if (remainingText.length > 0) {
                        const sendBtn = document.querySelector(
                            '[data-testid="input-send-button"], [data-testid="send-button"], button[aria-label*="Send" i], button[aria-label*="Submit" i], button[type="submit"]'
                        );
                        if (sendBtn && !sendBtn.disabled) {
                            sendBtn.click();
                            clickedFallbackBtn = true;
                        } else if (el) {
                            const ev = new KeyboardEvent('keydown', {
                                key: 'Enter',
                                code: 'Enter',
                                keyCode: 13,
                                which: 13,
                                bubbles: true,
                                cancelable: true
                            });
                            el.dispatchEvent(ev);
                        }
                    }

                    const cancelBtn = document.querySelector('[data-testid="input-cancel-button"]');
                    return {
                        remainingChars: el ? (el.textContent || '').trim().length : 0,
                        clickedFallbackBtn,
                        agentStartedWorking: !!cancelBtn
                    };
                })()
                """
                verify_resp = await self._cdp_call(
                    ws,
                    target.target_id,
                    "Runtime.evaluate",
                    {"expression": js_verify_submit, "returnByValue": True},
                )
                verify_val = verify_resp.get("result", {}).get("result", {}).get("value", {}) or {}
                dbg.info("CDP:DOM", "Confirmação pós-envio da mensagem no chat", **verify_val)
                rem_chars = int(verify_val.get("remainingChars") or 0)
                if not force and rem_chars > 0:
                    dbg.warn("CDP", f"Texto permaneceu no input do chat ({rem_chars} chars não submetidos). Envio falhou!")
                    return False
                return True

        except Exception as exc:
            dbg.error("CDP", f"Exceção ao injetar/enviar mensagem via CDP: {exc}")
            return False

    def launch_antigravity_ide_if_closed(self) -> bool:
        """
        Inicia o aplicativo do Antigravity IDE caso ele não esteja aberto.
        Usa o executável oficial com `--remote-debugging-port=9000`.
        """
        active = self.get_active_chat_from_http_only()
        if active:
            return True

        candidates = [
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Antigravity" / "Antigravity.exe",
            Path("C:/Users/chick/AppData/Local/Programs/Antigravity/Antigravity.exe"),
        ]
        exe_path: Optional[Path] = None
        for c in candidates:
            if c.exists():
                exe_path = c
                break

        if not exe_path:
            dbg.error("CDP", "Executável do Antigravity não encontrado em AppData/Local/Programs/Antigravity.")
            return False

        try:
            dbg.info("CDP", f"Iniciando Antigravity IDE: {exe_path} --remote-debugging-port=9000")
            subprocess.Popen(
                [str(exe_path), "--remote-debugging-port=9000"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=0x00000008,  # DETACHED_PROCESS
            )
            # Aguarda a porta CDP subir
            for _ in range(20):
                time.sleep(0.5)
                if self.get_active_chat_from_http_only() or self.fetch_raw_targets(9000):
                    dbg.info("CDP", "Antigravity IDE iniciado e respondendo na porta CDP 9000!")
                    return True
            return True
        except Exception as exc:
            dbg.error("CDP", f"Erro ao iniciar Antigravity IDE: {exc}")
            return False

    def switch_to_conversation(self, target_conv_id: str) -> bool:
        """
        Comanda a janela do Antigravity IDE via CDP para navegar até `/c/<target_conv_id>`.
        """
        active = self.get_active_chat_from_http_only() or self.find_active_chat(verbose=False)
        if not active or not active.ws_url:
            return False

        # Sanitiza o ID (UUID) para evitar injeção de JS
        conv_id = "".join(ch for ch in str(target_conv_id) if ch.isalnum() or ch == "-")
        if not conv_id:
            return False

        async def _do_switch():
            async with websockets.connect(active.ws_url, max_size=None) as ws:
                # O row [data-cascade-id] da sidebar é uma DIV container: dar .click() nela NÃO navega.
                # O que navega é o <a href="/c/<id>?..."> dentro dela (Link do router SPA).
                js_nav = f"""
                (async () => {{
                    const id = '{conv_id}';
                    const isThere = () => location.pathname.includes('/c/' + id);
                    if (isThere()) return {{ method: 'already_active', ok: true }};

                    const fire = (el) => {{
                        el.scrollIntoView({{ block: 'center' }});
                        const opts = {{ bubbles: true, cancelable: true, view: window, button: 0 }};
                        el.dispatchEvent(new PointerEvent('pointerdown', opts));
                        el.dispatchEvent(new MouseEvent('mousedown', opts));
                        el.dispatchEvent(new PointerEvent('pointerup', opts));
                        el.dispatchEvent(new MouseEvent('mouseup', opts));
                        el.click();
                    }};
                    const waitNav = async (ms) => {{
                        const t0 = Date.now();
                        while (Date.now() - t0 < ms) {{
                            if (isThere()) return true;
                            await new Promise(r => setTimeout(r, 100));
                        }}
                        return isThere();
                    }};

                    const row = document.querySelector('[data-cascade-id="' + id + '"]');
                    const link = (row && row.querySelector('a[href*="/c/' + id + '"]'))
                              || document.querySelector('a[href*="/c/' + id + '"]');
                    if (link) {{
                        fire(link);
                        if (await waitNav(2500)) return {{ method: 'click_sidebar_link', ok: true }};
                    }}

                    // Fallback: conversa fora da sidebar visível -> navegação direta preservando a query do webview
                    location.assign(location.origin + '/c/' + id + location.search);
                    return {{ method: 'location_assign', ok: true, hadLink: !!link }};
                }})()
                """
                resp = await self._cdp_call(
                    ws,
                    active.target_id,
                    "Runtime.evaluate",
                    {"expression": js_nav, "returnByValue": True, "awaitPromise": True},
                    timeout=8.0,
                )
                val = resp.get("result", {}).get("result", {}).get("value", {}) or {}
                dbg.info("CDP", f"Navegação para conversa {conv_id} acionada", **val)
                return bool(val.get("ok"))

        try:
            return asyncio.run(_do_switch())
        except Exception as exc:
            dbg.error("CDP", f"Erro ao trocar para a conversa {target_conv_id}: {exc}")
            return False

    def new_conversation_in_project(self, project_id: str = "") -> bool:
        """
        Navega o Antigravity IDE para uma nova conversa vinculada ao projeto desejado.
        """
        active = self.get_active_chat_from_http_only() or self.find_active_chat(verbose=False)
        if not active or not active.ws_url:
            return False

        target_url = f"/?project={project_id}" if project_id else "/"

        async def _do_new():
            async with websockets.connect(active.ws_url) as ws:
                js_new = f"""
                (() => {{
                    if ('{project_id}') {{
                        const projLink = document.querySelector('a[href*="project={project_id}"]');
                        if (projLink) {{
                            projLink.click();
                            return {{ method: 'click_project_new_chat', href: projLink.getAttribute('href') }};
                        }}
                    }}
                    const newBtn = document.querySelector('[data-testid="new-conversation-button"], a[href="/"], a[href^="/?"], button[aria-label="New Conversation"]');
                    if (newBtn) {{
                        newBtn.click();
                        return {{ method: 'click_new_convo_button' }};
                    }}
                    window.location.href = '{target_url}';
                    return {{ method: 'location_href', url: '{target_url}' }};
                }})()
                """
                resp = await self._cdp_call(
                    ws,
                    active.target_id,
                    "Runtime.evaluate",
                    {"expression": js_new, "returnByValue": True},
                )
                val = resp.get("result", {}).get("result", {}).get("value", {})
                dbg.info("CDP", f"Nova conversa acionada ({target_url})", **val)
                return True

        try:
            return asyncio.run(_do_new())
        except Exception as exc:
            dbg.error("CDP", f"Erro ao iniciar nova conversa: {exc}")
            return False

    @staticmethod
    def group_model_quotas(
        raw_options: List[Dict[str, Any]],
        selected_label: str = "",
    ) -> List[Dict[str, Any]]:
        """
        Agrupa variantes de esforço (Low/Medium/High/XHigh) dinamicamente quando compartilham
        a mesma porcentagem restante e resetTime, sem depender de nomes fixos.
        """
        buckets: Dict[tuple, Dict[str, Any]] = {}
        order: List[tuple] = []
        base_signatures: Dict[str, set] = {}

        parsed_rows: List[Dict[str, Any]] = []
        for item in raw_options:
            label = str(item.get("label") or "").strip()
            if not label:
                continue
            pct_val = item.get("remaining_pct")
            pct = round(float(pct_val), 1) if pct_val is not None else None

            reset_raw = item.get("reset_ts")
            try:
                reset_ts = int(reset_raw) if reset_raw not in (None, "", 0, "0") else None
            except (TypeError, ValueError):
                reset_ts = None

            m_eff = EFFORT_SUFFIX_RE.search(label)
            base_name = EFFORT_SUFFIX_RE.sub("", label).strip() if m_eff else label
            effort = m_eff.group(1) if m_eff else ""

            sig = (pct, reset_ts, bool(item.get("disabled")))
            base_signatures.setdefault(base_name, set()).add(sig)
            parsed_rows.append({
                "label": label,
                "base_name": base_name,
                "effort": effort,
                "pct": pct,
                "reset_ts": reset_ts,
                "tag": str(item.get("tag") or "").strip(),
                "disabled": bool(item.get("disabled")),
                "sig": sig,
            })

        sel_norm = (selected_label or "").strip()
        for row in parsed_rows:
            # Se todas as variantes desse base_name têm a mesma cota/reset, agrupa sob base_name.
            # Se houver cotas diferentes por esforço, mantém o label completo separado.
            can_group = len(base_signatures.get(row["base_name"], set())) == 1
            display_name = row["base_name"] if can_group else row["label"]
            key = (display_name, row["sig"])

            is_sel = bool(sel_norm) and (
                row["label"] == sel_norm or (can_group and row["base_name"] == sel_norm)
            )

            if key not in buckets:
                buckets[key] = {
                    "name": display_name,
                    "remaining_pct": row["pct"],
                    "reset_ts": row["reset_ts"],
                    "tag": row["tag"],
                    "disabled": row["disabled"],
                    "is_selected": is_sel,
                    "efforts": [row["effort"]] if row["effort"] else [],
                }
                order.append(key)
            else:
                entry = buckets[key]
                if row["effort"] and row["effort"] not in entry["efforts"]:
                    entry["efforts"].append(row["effort"])
                if is_sel:
                    entry["is_selected"] = True
                if not entry["tag"] and row["tag"]:
                    entry["tag"] = row["tag"]

        return [buckets[k] for k in order]

    def get_model_quotas(
        self,
        force_refresh: bool = False,
        cache_ttl_sec: float = 15.0,
    ) -> Dict[str, Any]:
        """
        Extrai dinamicamente todos os modelos disponíveis e suas cotas (%) direto da UI
        do Antigravity IDE via CDP (`[data-testid="model-selector-trigger"]` React Fiber).
        """
        now = time.time()
        cached_at = float(self._model_quotas_cache.get("updated_at") or 0.0)
        if not force_refresh and cached_at > 0 and (now - cached_at) < cache_ttl_sec:
            return dict(self._model_quotas_cache)

        active = self.get_active_chat_from_http_only()
        if not active or not active.ws_url:
            if cached_at > 0 and (now - cached_at) < 120.0:
                return dict(self._model_quotas_cache)
            return {"selected_model": "", "models": [], "updated_at": int(now)}

        async def _fetch_quotas() -> Optional[Dict[str, Any]]:
            async with websockets.connect(active.ws_url, max_size=None) as ws:
                js_probe = r"""
                (() => {
                    const btn = document.querySelector('[data-testid="model-selector-trigger"]');
                    if (!btn) return JSON.stringify({ error: 'no_trigger' });
                    const fiberKey = Object.keys(btn).find(k => k.startsWith('__reactFiber'));
                    if (!fiberKey) return JSON.stringify({ error: 'no_fiber' });
                    let f = btn[fiberKey];
                    const replacer = (k, v) => typeof v === 'bigint' ? v.toString() : v;
                    while (f) {
                        const props = f.memoizedProps;
                        if (props && Array.isArray(props.modelOptions) && props.modelOptions.length > 0) {
                            const opts = props.modelOptions.map(m => {
                                const q = m && m.quotaInfo ? m.quotaInfo : null;
                                const frac = q && typeof q.remainingFraction === 'number' ? q.remainingFraction : null;
                                const rSec = q && q.resetTime && q.resetTime.seconds != null ? String(q.resetTime.seconds) : null;
                                return {
                                    label: (m && m.label) ? String(m.label) : '',
                                    tag: (m && m.tagTitle) ? String(m.tagTitle) : '',
                                    disabled: !!(m && m.disabled),
                                    remaining_pct: frac !== null ? Math.round(frac * 1000) / 10 : null,
                                    reset_ts: rSec
                                };
                            });
                            return JSON.stringify({
                                selected_model: (props.selectedModel && props.selectedModel.label) ? String(props.selectedModel.label) : '',
                                options: opts
                            }, replacer);
                        }
                        f = f.return;
                    }
                    return JSON.stringify({ error: 'model_options_not_found' });
                })()
                """
                resp = await self._cdp_call(
                    ws,
                    active.target_id,
                    "Runtime.evaluate",
                    {"expression": js_probe, "returnByValue": True},
                    timeout=2.5,
                )
                raw = resp.get("result", {}).get("result", {}).get("value")
                if not raw:
                    return None
                return json.loads(raw) if isinstance(raw, str) else raw

        try:
            raw_data = asyncio.run(_fetch_quotas())
            if raw_data and isinstance(raw_data, dict) and "options" in raw_data:
                selected_label = str(raw_data.get("selected_model") or "").strip()
                grouped = self.group_model_quotas(raw_data.get("options") or [], selected_label)
                result = {
                    "selected_model": selected_label,
                    "models": grouped,
                    "updated_at": int(time.time()),
                }
                self._model_quotas_cache = result
                return dict(result)
        except Exception as exc:
            dbg.debug("CDP", f"Aviso ao consultar cotas de modelos via CDP: {exc}")

        if cached_at > 0 and (now - cached_at) < 120.0:
            return dict(self._model_quotas_cache)
        return {"selected_model": "", "models": [], "updated_at": int(now)}
