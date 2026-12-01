"""
service/main.py - Orquestrador Principal do Serviço Local do PC (`agy-voice`).

Combina:
1. Controle de Voz Local Hands-Free (Microfone do PC + Efeitos Sonoros + Edge-TTS).
2. Ponte CDP Ultrarrápida (< 5ms na porta 9000) com a IDE Antigravity aberta.
3. Monitor O(1) em tempo real (`transcript.jsonl`) das respostas do agente.
4. Sincronização Nuvem (Firebase Firestore) + Servidor LAN (`:8092`) para controle remoto
   total via `agy-voice.vercel.app` e servidor CasaOS.
"""

import argparse
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# Garante que tanto `service/` quanto a raiz do repositório estejam no sys.path
SERVICE_DIR = Path(__file__).resolve().parent
ROOT_DIR = SERVICE_DIR.parent
for p in (str(SERVICE_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

try:
    import keyboard
    HAS_KEYBOARD = True
except ImportError:
    HAS_KEYBOARD = False

import speech_recognition as sr
from audio_feedback import SoundEffectsAndTTS
from cdp_bridge import AntigravityCDPBridge
from chat_watcher import AgentChatMessage, AntigravityChatWatcher
from logger import CDP_TRACE_FILE, DEBUG_LOG_FILE, dbg
from remote_sync import RemoteSyncBridge, get_local_lan_ip
from voice_listener import VoiceCommandListener
try:
    from service import windows_session
except ImportError:
    import windows_session
from workspace_manager import AntigravityWorkspaceManager


class AntigravityVoiceOrchestrator:
    """Máquina de estados central do serviço local da IDE Antigravity (Voz Local + Controle Remoto Web)."""

    def __init__(
        self,
        cdp_port: int = 9000,
        mic_index: Optional[int] = None,
        voice: str = "pt-BR-AntonioNeural",
        ptt_hotkey: str = "ctrl+shift+space",
        stop_hotkey: str = "ctrl+shift+x",
    ) -> None:
        self.state = "INIT"
        self.cdp = AntigravityCDPBridge(base_port=cdp_port)
        self.audio = SoundEffectsAndTTS(voice=voice)
        # Sem bip a cada ruído — só apita após reconhecer a wake-word "Antigravity" ou em eventos reais
        self.listener = VoiceCommandListener(
            mic_index=mic_index,
            on_speech_captured_sfx=None,
        )

        self.ptt_hotkey = ptt_hotkey
        self.stop_hotkey = stop_hotkey

        # Flags controláveis remotamente pela GUI Web (Vercel / CasaOS)
        self.mic_muted: bool = False
        self.auto_read_pc: bool = False
        self._remote_read_decision: Optional[bool] = None

        self._incoming_messages: "queue.Queue[AgentChatMessage]" = queue.Queue()
        self._remote_prompt_queue: "queue.Queue[str]" = queue.Queue()
        self._pending_prompts_lock = threading.Lock()
        self._pending_prompts: List[Dict[str, Any]] = []
        self._ptt_triggered = threading.Event()
        self._running = threading.Event()
        self._shutdown_requested = threading.Event()
        self._remote_read_latest_requested = threading.Event()
        self._last_sent_command_at = 0.0
        self._last_active_project = ""
        self._last_conv_id = ""
        self._last_spoken_text = ""
        self._last_spoken_clean_markdown = True
        self._last_tts_finished_at = 0.0

        self.watcher = AntigravityChatWatcher(
            cdp_bridge=self.cdp,
            on_new_message=self._on_agent_message_received,
            poll_interval_sec=0.9,
        )

        self.workspace_mgr = AntigravityWorkspaceManager(repos_root=r"B:\Repos")

        self.remote_sync = RemoteSyncBridge(
            get_state_fn=self.build_remote_state_snapshot,
            get_catalog_fn=self.workspace_mgr.build_projects_and_chats_catalog,
            on_remote_command_fn=self.handle_remote_command,
            lan_port=8092,
            poll_interval_sec=1.5,
        )

    def _set_state(self, new_state: str, reason: str = "", **kwargs: Any) -> None:
        old = self.state
        self.state = new_state
        dbg.state_change(old, new_state, reason=reason, **kwargs)
        self.remote_sync.trigger_immediate_push()

    def _extract_clean_project_name(self, raw_title: str) -> str:
        if not raw_title:
            return "agy-voice"
        # Se for uma URL crua do iframe (com workspaceUri ou extensionView), extrai o nome da pasta do projeto
        if "workspaceuri=" in raw_title.lower() or raw_title.startswith("http") or "extensionview" in raw_title.lower():
            m = re.search(r"workspaceUri=([^&]+)", raw_title, re.IGNORECASE)
            if m:
                try:
                    import urllib.parse
                    decoded = urllib.parse.unquote(urllib.parse.unquote(m.group(1)))
                    clean = decoded.rstrip("/\\").split("/")[-1].split("\\")[-1]
                    if clean:
                        return clean
                except Exception:
                    pass
            return "agy-voice"

        # Ex: "PuzzleBox - Antigravity - main.py" -> "PuzzleBox"
        parts = [p.strip() for p in raw_title.split(" - ") if p.strip()]
        for p in parts:
            if p.lower() not in ("antigravity", "visual studio code", "insiders", "outside of project"):
                if not p.startswith("http://") and not p.startswith("https://") and len(p) < 40:
                    return p
        first = parts[0] if parts else ""
        if first and not first.startswith("http") and len(first) < 40:
            return first
        return "agy-voice"

    def build_remote_state_snapshot(self) -> Dict[str, Any]:
        """Monta o snapshot completo do PC e do Antigravity IDE para a Vercel e o CasaOS."""
        target = self.cdp.get_active_chat_from_http_only()
        ide_connected = target is not None
        if target:
            self._last_active_project = self._extract_clean_project_name(target.title)
            self._last_conv_id = target.conversation_id

        recent_msgs = self.watcher.get_recent_conversation_messages(limit=16)
        agent_busy = self.cdp.is_agent_busy() or (self.state == "WAITING_AGENT_RESPONSE")
        active_plan = self.workspace_mgr.get_active_plan_artifact(self._last_conv_id)
        quotas_info = (
            self.cdp.get_model_quotas()
            if ide_connected
            else {"selected_model": "", "models": []}
        )
        al_status = windows_session.get_autologin_status()
        alock_cfg = windows_session.get_auto_lock_config()
        with self._pending_prompts_lock:
            pending_prompts_copy = [dict(p) for p in self._pending_prompts]

        return {
            "pc_online": True,
            "service_online": True,
            "hostname": socket.gethostname(),
            "local_ip": get_local_lan_ip(),
            "ide_connected": ide_connected,
            "active_project": self._last_active_project or ("Antigravity IDE" if ide_connected else "Nenhum chat aberto"),
            "window_title": target.title if target else "",
            "conversation_id": self._last_conv_id,
            "assistant_state": "MIC_MUTED" if (self.mic_muted and self.state == "IDLE_LISTENING") else self.state,
            "agent_busy": agent_busy,
            "is_speaking_pc": self.audio.is_speaking,
            "mic_muted": self.mic_muted,
            "auto_read_pc": self.auto_read_pc,
            "groq_enabled": self.listener.intent_classifier.enabled,
            "autologin_enabled": bool(al_status.get("enabled")),
            "autolock_mode": str(alock_cfg.get("mode", "smart")),
            "selected_model": quotas_info.get("selected_model", ""),
            "model_quotas": quotas_info.get("models", []),
            "recent_messages": recent_msgs,
            "active_plan": active_plan,
            "pending_prompts": pending_prompts_copy,
            "pending_prompts_count": len(pending_prompts_copy),
        }

    def handle_remote_command(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        """Executa comandos enviados remotamente pelo painel Web (Vercel ou CasaOS)."""
        action = str(cmd.get("action") or "").strip()
        text = str(cmd.get("text") or "").strip()
        source = str(cmd.get("source") or "web_gui")

        if action == "send_prompt":
            if not text:
                return {"executed": False, "reason": "empty_text"}
            dbg.info("CLOUD", f"Enfileirando prompt remoto ({source}) para injeção no Antigravity IDE", prompt=text)
            p_obj = {
                "id": f"p_{int(time.time()*1000)}",
                "text": text,
                "source": source,
                "created_at": time.time(),
            }
            with self._pending_prompts_lock:
                self._pending_prompts.append(p_obj)
            # Se estiver lendo algo no PC, interrompe para dar atenção ao novo comando
            if self.audio.is_speaking:
                self.audio.stop_speaking(reason="remote_send_prompt")
            self.remote_sync.trigger_immediate_push()
            return {"executed": True, "action": action, "prompt_id": p_obj["id"], "text": text}

        if action in ("force_send_prompt", "force_send"):
            dbg.info("CLOUD", "Comando recebido: FORÇAR ENVIO IMEDIATO DO PROMPT!")
            if text:
                ok = self._inject_and_send_voice_command(text, from_remote=True, force=True)
            else:
                ok = self._drain_remote_prompts(force=True)
            self.remote_sync.trigger_immediate_push()
            return {"executed": ok, "action": action}

        if action in ("cancel_task", "cancel_agent_task", "stop_task"):
            dbg.info("CLOUD", "Comando recebido: CANCELAR TAREFA ATIVA DO AGENTE (Ctrl+D)!")
            ok = self.cdp.cancel_active_task()
            self.remote_sync.trigger_immediate_push()
            return {"executed": ok, "action": action}

        if action == "cancel_queued_prompt":
            p_id = str(cmd.get("prompt_id") or text or "").strip()
            with self._pending_prompts_lock:
                if p_id:
                    self._pending_prompts = [p for p in self._pending_prompts if p.get("id") != p_id]
                elif self._pending_prompts:
                    self._pending_prompts.pop(0)
            dbg.info("CLOUD", f"Comando na fila cancelado pelo usuário (prompt_id={p_id})")
            self.remote_sync.trigger_immediate_push()
            return {"executed": True, "action": action}

        if action == "read_latest_pc":
            if self.audio.is_speaking:
                self.audio.stop_speaking(reason="remote_read_latest")
            self._remote_read_latest_requested.set()
            return {"executed": True, "action": action}

        if action == "confirm_read_yes":
            self._remote_read_decision = True
            if self.state != "PROMPT_READ_CHOICE":
                # Se não estava na janela de pergunta, lê a última mensagem imediatamente
                return self.handle_remote_command({"action": "read_latest_pc"})
            return {"executed": True, "action": action}

        if action in ("confirm_read_no", "stop_speaking_pc"):
            self._remote_read_decision = False
            self.audio.stop_speaking(reason=f"remote_{action}")
            return {"executed": True, "action": action}

        if action == "toggle_pc_mic":
            self.mic_muted = not self.mic_muted
            state_str = "MUTADO" if self.mic_muted else "ATIVO"
            dbg.info("CLOUD", f"Microfone físico do PC alterado remotamente para: {state_str}")
            self.audio.play_sfx("skip" if self.mic_muted else "listening_start", blocking=False)
            self.remote_sync.trigger_immediate_push()
            return {"executed": True, "action": action, "mic_muted": self.mic_muted}

        if action == "toggle_auto_read_pc":
            self.auto_read_pc = not self.auto_read_pc
            dbg.info("CLOUD", f"Auto-leitura no PC alterada remotamente para: {self.auto_read_pc}")
            self.remote_sync.trigger_immediate_push()
            return {"executed": True, "action": action, "auto_read_pc": self.auto_read_pc}

        if action == "launch_antigravity":
            dbg.info("CLOUD", "Comando recebido: Iniciar aplicativo Antigravity IDE no PC")
            started = self.cdp.launch_antigravity_ide_if_closed()
            self.remote_sync.trigger_immediate_push()
            return {"executed": True, "action": action, "started": started}

        if action == "switch_conversation":
            conv_id = str(cmd.get("conversation_id") or text).strip()
            if not conv_id:
                return {"executed": False, "reason": "missing_conversation_id"}
            dbg.info("CLOUD", f"Comando recebido: Trocar para a conversa {conv_id}")
            ok = self.cdp.switch_to_conversation(conv_id)
            if ok:
                self.watcher._current_conv_id = conv_id
                self._last_conv_id = conv_id
                self.remote_sync.trigger_immediate_push()
            return {"executed": ok, "action": action, "conversation_id": conv_id}

        if action == "open_project" or action == "new_chat_in_project":
            project_id = str(cmd.get("project_id") or "").strip()
            project_path = str(cmd.get("project_path") or text).strip()
            dbg.info("CLOUD", f"Comando recebido: Abrir novo chat no projeto {project_id or project_path}")
            # Se a IDE estiver fechada, tenta abrir
            self.cdp.launch_antigravity_ide_if_closed()
            ok = self.cdp.new_conversation_in_project(project_id)
            if ok:
                if project_path:
                    clean_name = project_path.split("\\")[-1]
                    self._last_active_project = clean_name
                self.remote_sync.trigger_immediate_push()
            return {"executed": ok, "action": action, "project_id": project_id, "project_path": project_path}

        if action in ("restart_service", "restart_agyvoice"):
            dbg.info("CLOUD", "Comando recebido: REINICIAR SERVIÇO AGY-VOICE")
            self.audio.play_sfx("ready", blocking=False)
            def _do_restart():
                time.sleep(1.0)
                vbs = Path(r"B:\Repos\Pessoal\agy-voice\run_voice_startup.vbs")
                if vbs.exists():
                    subprocess.Popen(["wscript.exe", str(vbs)], shell=False)
                else:
                    subprocess.Popen([sys.executable, str(Path(r"B:\Repos\Pessoal\agy-voice\service\main.py"))], shell=False)
                os._exit(0)
            threading.Thread(target=_do_restart, daemon=True).start()
            return {"executed": True, "action": action}

        if action in ("shutdown_service", "stop_service", "shutdown_agyvoice"):
            dbg.info("CLOUD", "Comando recebido: DESLIGAR SERVIÇO AGY-VOICE")
            def _do_shutdown() -> None:
                time.sleep(0.3)
                self._initiate_shutdown(reason=f"remote_{action}", speak_farewell=True)
            threading.Thread(target=_do_shutdown, daemon=True).start()
            return {"executed": True, "action": action}

        if action == "refresh_quotas":
            quotas_info = self.cdp.get_model_quotas(force_refresh=True)
            self.remote_sync.trigger_immediate_push()
            return {
                "executed": True,
                "action": action,
                "count": len(quotas_info.get("models") or []),
            }

        if action == "lock_pc":
            ok = windows_session.lock_workstation()
            dbg.info("CLOUD", "Tela do PC bloqueada remotamente (LockWorkStation)", ok=ok)
            return {"executed": ok, "action": action}

        if action == "set_autolock_mode":
            mode = str(cmd.get("mode") or text or "smart").strip().lower()
            try:
                updated = windows_session.set_auto_lock_mode(mode)
                self.remote_sync.trigger_immediate_push()
                return {"executed": True, "action": action, "autolock_mode": updated["mode"]}
            except ValueError as err:
                return {"executed": False, "action": action, "reason": str(err)}

        return {"executed": False, "reason": f"unknown_action:{action}"}

    def _on_agent_message_received(self, msg: AgentChatMessage) -> None:
        # Esvazia eventual mensagem antiga pendente na fila para anunciar apenas a mais recente
        while not self._incoming_messages.empty():
            try:
                self._incoming_messages.get_nowait()
            except queue.Empty:
                break
        dbg.info(
            "CHAT",
            "Mensagem enfileirada para decisão de leitura em voz alta",
            step_index=msg.step_index,
            chars=len(msg.text),
        )
        self._incoming_messages.put(msg)
        self.remote_sync.trigger_immediate_push()

    def _register_hotkeys(self) -> None:
        if not HAS_KEYBOARD:
            dbg.warn("HOTKEY", "Biblioteca 'keyboard' não disponível; atalhos globais desativados")
            return
        try:
            keyboard.add_hotkey(self.ptt_hotkey, self._on_ptt_pressed)
            keyboard.add_hotkey(self.stop_hotkey, self._on_stop_pressed)
            dbg.info(
                "HOTKEY",
                "Atalhos globais registrados com sucesso",
                push_to_talk=self.ptt_hotkey,
                stop_tts=self.stop_hotkey,
            )
        except Exception as exc:
            dbg.warn("HOTKEY", f"Não foi possível registrar atalhos globais ({exc})")

    def _on_ptt_pressed(self) -> None:
        dbg.info("HOTKEY", f"Atalho Push-to-Talk pressionado ({self.ptt_hotkey})!")
        if self.audio.is_speaking:
            self.audio.stop_speaking(reason="ptt_hotkey")
        self._ptt_triggered.set()

    def _on_stop_pressed(self) -> None:
        dbg.info("HOTKEY", f"Atalho Parar Leitura pressionado ({self.stop_hotkey})!")
        self.audio.stop_speaking(reason="stop_hotkey")

    def run_self_diagnostics(self) -> bool:
        """Executa diagnóstico 100% detalhado de Microfone, CDP, DOM do Chat e Áudio."""
        self._set_state("INIT_DIAGNOSTICS", "Executando auto-diagnóstico inicial")
        dbg.info(
            "INIT",
            "Arquivos de Log ativos",
            debug_log=str(DEBUG_LOG_FILE),
            cdp_wire_trace=str(CDP_TRACE_FILE),
        )

        # 1. Microfones
        mics = self.listener.list_microphones()
        if not mics:
            dbg.warn("INIT", "Nenhum microfone listado pelo PyAudio! Verifique as permissões de microfone do Windows.")

        # 2. Porta CDP 9000 e Chat Aberto
        active_chat = self.cdp.find_active_chat(verbose=True)
        if active_chat:
            self._last_active_project = self._extract_clean_project_name(active_chat.title)
            self._last_conv_id = active_chat.conversation_id
            dbg.info(
                "INIT",
                "Conexão CDP com a IDE Antigravity verificada com sucesso!",
                window_title=active_chat.title,
                conversation_id=active_chat.conversation_id,
                has_message_input=active_chat.has_message_input,
                agent_busy=active_chat.is_agent_busy,
            )
        else:
            dbg.warn(
                "INIT",
                "Nenhum chat ativo encontrado na porta CDP 9000 no momento. Certifique-se de que a IDE está aberta.",
            )

        return active_chat is not None

    def _speak_with_barge_in(
        self,
        text: str,
        clean_markdown: bool = True,
        remember_for_repeat: bool = True,
        allow_barge_in: bool = True,
    ) -> str:
        """
        Reproduz TTS com escuta paralela de barge-in ('cala a boca', 'repete', 'desliga').
        Retorna: 'completed' | 'stopped' | 'shutdown' | 'interrupted'.
        """
        clean_input = (text or "").strip()
        if not clean_input:
            return "interrupted"

        if remember_for_repeat:
            self._last_spoken_text = clean_input
            self._last_spoken_clean_markdown = clean_markdown

        repeat_count = 0
        while not self._shutdown_requested.is_set():
            barge_state: Dict[str, Optional[str]] = {"action": None, "transcript": None}
            stop_barge = threading.Event()
            barge_holder: Dict[str, Optional[threading.Thread]] = {"thread": None}

            use_barge = allow_barge_in and (not self.mic_muted) and len(clean_input) > 25

            def _on_barge_action(act: str, transcript: str) -> None:
                barge_state["action"] = act
                barge_state["transcript"] = transcript
                self.audio.stop_speaking(reason=f"barge_in_{act}")

            def _on_playback_start(spoken: str) -> None:
                if not use_barge:
                    return
                t = threading.Thread(
                    target=self.listener.run_barge_in_monitor,
                    args=(stop_barge, spoken, _on_barge_action),
                    name="BargeInMonitor",
                    daemon=True,
                )
                barge_holder["thread"] = t
                t.start()

            def _on_playback_end() -> None:
                stop_barge.set()

            completed = self.audio.speak(
                clean_input,
                clean_markdown=clean_markdown,
                on_playback_start=_on_playback_start if use_barge else None,
                on_playback_end=_on_playback_end if use_barge else None,
            )

            # Garante encerramento determinístico da thread de barge-in para liberar o microfone
            stop_barge.set()
            b_thread = barge_holder.get("thread")
            if b_thread is not None and b_thread.is_alive():
                b_thread.join(timeout=3.0)

            self._last_tts_finished_at = time.perf_counter()
            act = barge_state["action"]

            if act == "stop":
                dbg.info("TTS", "Leitura cancelada pelo usuário via voz (barge-in STOP)", transcript=barge_state["transcript"])
                self.audio.play_sfx("skip", blocking=True)
                return "stopped"

            if act == "repeat":
                repeat_count += 1
                dbg.info("TTS", f"Repetindo leitura do início a pedido do usuário (#{repeat_count})", transcript=barge_state["transcript"])
                self.audio.play_sfx("command_accepted", blocking=True)
                if repeat_count >= 5:
                    return "stopped"
                continue

            if act == "shutdown":
                dbg.info("TTS", "Desligamento solicitado pelo usuário durante TTS (barge-in SHUTDOWN)", transcript=barge_state["transcript"])
                self._initiate_shutdown(reason="voice_barge_in", speak_farewell=True)
                return "shutdown"

            return "completed" if completed else "interrupted"

        return "shutdown"

    def _repeat_last_spoken(self, prefer_latest: bool = False) -> bool:
        """Relê em voz alta a última fala/resposta com suporte completo a barge-in."""
        text_to_read = ""
        use_clean_md = True

        if prefer_latest:
            latest = self.watcher.get_latest_message_for_active_chat()
            if latest and latest.text:
                text_to_read = latest.text
                use_clean_md = True

        if not text_to_read and self._last_spoken_text:
            text_to_read = self._last_spoken_text
            use_clean_md = self._last_spoken_clean_markdown

        if not text_to_read:
            latest = self.watcher.get_latest_message_for_active_chat()
            if latest and latest.text:
                text_to_read = latest.text
                use_clean_md = True

        if not text_to_read:
            self.audio.speak("Ainda não há nenhuma resposta para repetir.", clean_markdown=False)
            return False

        self._set_state("READING_TTS", "Repetindo última resposta em voz alta")
        self.audio.play_sfx("command_accepted", blocking=True)
        self._speak_with_barge_in(
            text_to_read,
            clean_markdown=use_clean_md,
            remember_for_repeat=True,
            allow_barge_in=True,
        )
        return True

    def _initiate_shutdown(self, reason: str = "voice_command", speak_farewell: bool = True) -> None:
        """Encerra o programa AGY-Voice de forma limpa e segura (libera porta 48092 e marca OFFLINE)."""
        if self._shutdown_requested.is_set():
            return
        self._shutdown_requested.set()
        dbg.info("INIT", f"Iniciando encerramento limpo do AGY-Voice ({reason})...")
        try:
            self.audio.stop_speaking(reason=reason)
        except Exception:
            pass

        self._set_state("SHUTTING_DOWN", f"Encerrando AGY-Voice ({reason})")
        if speak_farewell:
            try:
                self.audio.speak("Desligando o Antigravity Voice.", clean_markdown=False)
            except Exception:
                pass
        try:
            self.audio.play_sfx("shutdown", blocking=True)
        except Exception:
            pass
        self._running.clear()

    def _handle_incoming_agent_message(self, msg: AgentChatMessage) -> None:
        """
        Trata a chegada de uma nova resposta do Antigravity IDE:
        - Se `auto_read_pc` estiver ativo, lê direto em voz alta no PC.
        - Se `mic_muted` estiver ativo (modo silencioso/remoto), toca apenas `new_message` sutil e sincroniza na Web.
        - Caso contrário, pergunta "Ler resposta?" e aguarda 3.2s por "Sim"/"Não" (por voz ou via botão na Web).
        """
        self.audio.play_sfx("new_message", blocking=True)

        if self.auto_read_pc:
            self._set_state("READING_TTS", "Auto-leitura ativada; lendo resposta em voz alta", step_index=msg.step_index)
            self._speak_with_barge_in(msg.text, clean_markdown=True, remember_for_repeat=True, allow_barge_in=True)
            return

        if self.mic_muted:
            dbg.info("CHAT", "Microfone do PC está mutado; nova resposta sincronizada apenas com o painel Web.")
            return

        self._remote_read_decision = None
        self._set_state(
            "PROMPT_READ_CHOICE",
            "Perguntando ao usuário se deve ler a nova resposta",
            step_index=msg.step_index,
            chars=len(msg.text),
        )

        prompt_phrase = "Ler pergunta?" if msg.is_question else "Ler resposta?"
        self.audio.speak(prompt_phrase, clean_markdown=False)

        # Se o usuário já clicou em Sim/Não pela GUI Web enquanto falava "Ler resposta?"
        if self._remote_read_decision is not None:
            decision = self._remote_read_decision
        else:
            decision = None
            try:
                with sr.Microphone(device_index=self.listener.mic_index) as source:
                    self.audio.play_sfx("listening_start", blocking=True)
                    alts = self.listener.record_fixed_window_and_transcribe(
                        source,
                        duration=3.2,
                        context_tag="READ_CHOICE#1",
                    )
                    if self._remote_read_decision is not None:
                        decision = self._remote_read_decision
                    elif not alts:
                        dbg.info("CHAT", "Nenhuma fala detectada nos 3.2s após o bip; pulando leitura automática")
                        decision = False
                    else:
                        # Verifica primeiro se o usuário deu um comando de controle (ex: "desliga", "cala a boca", "repete")
                        ctrl_intent = self.listener.detect_local_control_command(alts[0])
                        if ctrl_intent == "shutdown":
                            self._initiate_shutdown(reason="voice_read_choice")
                            return
                        if ctrl_intent == "stop":
                            decision = False
                        elif ctrl_intent == "repeat":
                            decision = True

                        if decision is None:
                            for alt in alts:
                                d = self.listener.parse_yes_no_read_choice(alt)
                                if d is not None:
                                    decision = d
                                    break

                        if decision is None:
                            is_wake, cmd, _ = self.listener.match_wake_word_across_alternatives(alts)
                            if is_wake and cmd:
                                dbg.info("CHAT", "Usuário respondeu diretamente com um novo comando para o Antigravity!")
                                self._inject_and_send_voice_command(cmd)
                                return
                            dbg.info("CHAT", f"Fala detectada após 'Ler resposta?' ({alts[0]}); assumindo SIM para leitura!")
                            decision = True
            except Exception as exc:
                dbg.error("CHAT", f"Erro ao capturar decisão de leitura: {exc}")
                decision = False

        if decision is True:
            self._set_state("READING_TTS", "Lendo resposta do agente em voz alta", step_index=msg.step_index)
            self.audio.play_sfx("command_accepted", blocking=True)
            self._speak_with_barge_in(msg.text, clean_markdown=True, remember_for_repeat=True, allow_barge_in=True)
        else:
            self.audio.play_sfx("skip", blocking=True)
            dbg.info("CHAT", f"Leitura da resposta (step #{msg.step_index}) ignorada a pedido do usuário")

    def _inject_and_send_voice_command(
        self,
        command_text: str,
        from_remote: bool = False,
        force: bool = False,
        prompt_id: str = "",
        retry_count: int = 0,
    ) -> bool:
        """Envia o comando (de voz local ou vindo da Web/Vercel/CasaOS) para o chat aberto da IDE via CDP."""
        clean_cmd = command_text.strip()
        if not clean_cmd:
            if retry_count == 0:
                self.audio.play_sfx("skip", blocking=True)
            return False

        if not from_remote:
            ctrl_intent = self.listener.detect_local_control_command(clean_cmd)
            if ctrl_intent == "shutdown":
                self._initiate_shutdown(reason="voice_command")
                return True
            if ctrl_intent == "stop":
                self.audio.stop_speaking(reason="voice_command")
                self.audio.play_sfx("skip", blocking=True)
                return True
            if ctrl_intent == "repeat":
                prefer_latest = bool(re.search(r"\b(ultima|mensagem|resposta)\b", clean_cmd.lower()))
                return self._repeat_last_spoken(prefer_latest=prefer_latest)

        origin_label = "FORÇADO" if force else ("REMOTO (Web/Vercel)" if from_remote else "VOZ LOCAL")
        self._set_state("INJECTING_CDP", f"Enviando comando [{origin_label}] para o chat da IDE", command=clean_cmd)
        if retry_count == 0:
            self.audio.play_sfx("command_accepted", blocking=True)

        ok = self.cdp.send_message_to_active_chat(clean_cmd, force=force)
        if ok:
            self._last_sent_command_at = time.perf_counter()
            self.audio.play_sfx("message_sent", blocking=True)
            self._set_state(
                "WAITING_AGENT_RESPONSE",
                f"Comando [{origin_label}] enviado ao chat! Aguardando resposta do Antigravity...",
                command=clean_cmd,
            )
            self.remote_sync.trigger_immediate_push()
            return True
        else:
            if from_remote:
                if retry_count >= 2:
                    dbg.warn("CHAT", f"Descartando comando remoto [{clean_cmd}] após 3 tentativas sem sucesso.")
                    self.audio.play_sfx("error", blocking=True)
                else:
                    dbg.warn("CHAT", f"Reenfileirando comando remoto [{clean_cmd}] com backoff (tentativa {retry_count + 1}/3).")
                    with self._pending_prompts_lock:
                        self._pending_prompts.append({
                            "id": prompt_id or f"p_{int(time.time()*1000)}",
                            "text": clean_cmd,
                            "source": "retry",
                            "created_at": time.time(),
                            "retry_count": retry_count + 1,
                            "not_before": time.time() + 4.0,
                        })
                self.remote_sync.trigger_immediate_push()
            else:
                self.audio.play_sfx("error", blocking=True)
                self.audio.speak(
                    "Erro ao enviar mensagem para a IDE. Verifique se a janela do chat está aberta.",
                    clean_markdown=False,
                )
            self._set_state("IDLE_LISTENING", "Envio pendente; aguardando liberação da IDE")
            return False

    def _drain_remote_prompts(self, force: bool = False) -> bool:
        """Processa comandos da fila enviando-os quando o Antigravity IDE estiver livre (ou forçado pelo usuário)."""
        prompt_obj = None
        now = time.time()
        with self._pending_prompts_lock:
            if not self._pending_prompts:
                return False

            first = self._pending_prompts[0]
            # Se ainda estiver dentro do tempo de backoff e não for forçado, aguarda
            if not force and first.get("not_before", 0) > now:
                return False

            # Se o agente estiver ocupado com tarefa ativa na IDE e NÃO for envio forçado, aguarda a conclusão
            if not force and self.cdp.is_agent_busy():
                dbg.debug("QUEUE", "Agente ocupado com tarefa ativa na IDE; mantendo comandos na fila...")
                return False

            prompt_obj = self._pending_prompts.pop(0)

        if prompt_obj:
            return self._inject_and_send_voice_command(
                prompt_obj.get("text", ""),
                from_remote=True,
                force=force,
                prompt_id=prompt_obj.get("id", ""),
                retry_count=prompt_obj.get("retry_count", 0),
            )
        return False

    def start_loop(self) -> None:
        """Inicia o loop principal de escuta contínua, monitoramento de respostas e sincronização em nuvem."""
        self.run_self_diagnostics()
        self.listener.calibrate_ambient_noise(duration=1.2)
        self._register_hotkeys()
        self.watcher.start()
        self.remote_sync.start()

        threading.Thread(
            target=windows_session.run_boot_auto_lock_if_needed,
            name="BootAutoLock",
            daemon=True,
        ).start()

        self._running.set()
        self.audio.play_sfx("ready", blocking=True)
        self.audio.speak("Antigravity Voice conectado e escutando.", clean_markdown=False)
        self.audio.play_sfx("listening_start", blocking=True)

        self._set_state(
            "IDLE_LISTENING",
            "Aguardando comando local ('Antigravity, faça X') ou comando remoto via Web (Vercel / CasaOS)",
            ptt_hotkey=self.ptt_hotkey,
        )

        try:
            while self._running.is_set():
                # 1. Processa comandos remotos vindos da GUI Web (Vercel / CasaOS)
                if self._drain_remote_prompts():
                    continue

                # Se há prompt na fila aguardando o agente terminar a tarefa atual, aguarda sem abrir microfone
                with self._pending_prompts_lock:
                    has_pending = bool(self._pending_prompts)
                if has_pending:
                    time.sleep(0.4)
                    continue

                # 2. Verifica se chegou alguma resposta nova do agente na fila
                try:
                    msg = self._incoming_messages.get_nowait()
                    self._handle_incoming_agent_message(msg)
                    if self._running.is_set() and not self._shutdown_requested.is_set():
                        self._set_state("IDLE_LISTENING", "Retornando à escuta após tratar resposta do agente")
                    continue
                except queue.Empty:
                    pass

                # 2.5 Verifica pedido remoto "Ler Última (PC)" para executar na MainThread com barge-in
                if self._remote_read_latest_requested.is_set():
                    self._remote_read_latest_requested.clear()
                    self._repeat_last_spoken(prefer_latest=True)
                    if self._running.is_set() and not self._shutdown_requested.is_set():
                        self._set_state("IDLE_LISTENING", "Leitura remota concluída")
                    continue

                # 3. Se o microfone físico do PC estiver mutado remotamente, aguarda sem abrir o PyAudio
                if self.mic_muted:
                    time.sleep(0.35)
                    continue

                # 4. Mantém o stream do microfone ABERTO continuamente enquanto estiver em IDLE_LISTENING
                try:
                    with sr.Microphone(device_index=self.listener.mic_index) as source:
                        dbg.debug(
                            "MIC",
                            "Stream de microfone aberto em modo contínuo (zero gaps)",
                            energy_threshold=round(self.listener.recognizer.energy_threshold, 1),
                        )
                        while (
                            self._running.is_set()
                            and not self._shutdown_requested.is_set()
                            and not self._remote_read_latest_requested.is_set()
                            and self._incoming_messages.empty()
                            and not bool(self._pending_prompts)
                            and not self.mic_muted
                        ):
                            if self._ptt_triggered.is_set():
                                self._ptt_triggered.clear()
                                self._set_state("CAPTURING_COMMAND", "Push-to-Talk ativado; ouvindo comando direto")
                                self.audio.play_sfx("listening_start", blocking=True)
                                alts = self.listener.listen_from_open_source(
                                    source,
                                    timeout=6.0,
                                    phrase_time_limit=15.0,
                                    context_tag="PTT_DIRECT",
                                )
                                if alts:
                                    is_wake, extracted, best_alt = self.listener.match_wake_word_across_alternatives(alts)
                                    final_cmd = extracted if (is_wake and extracted) else best_alt
                                    self._inject_and_send_voice_command(final_cmd)
                                else:
                                    self.audio.play_sfx("skip", blocking=True)
                                    self._set_state("IDLE_LISTENING", "PTT sem fala detectada")
                                break

                            alternatives = self.listener.listen_from_open_source(
                                source,
                                timeout=1.5,
                                phrase_time_limit=14.0,
                                context_tag=self.state,
                            )
                            if not alternatives:
                                continue

                            is_wake, cmd_text, matched_alt = self.listener.match_wake_word_across_alternatives(alternatives)
                            if not is_wake:
                                # Janela de 15s após o fim da leitura: aceita "repete / fala de novo" sem precisar dizer "Antigravity"
                                if (
                                    self._last_tts_finished_at > 0
                                    and (time.perf_counter() - self._last_tts_finished_at) <= 15.0
                                    and self.listener.detect_post_tts_repeat(alternatives)
                                ):
                                    dbg.info("CHAT", "Pedido de repetição reconhecido na janela pós-TTS!")
                                    self._repeat_last_spoken()
                                    if self._running.is_set() and not self._shutdown_requested.is_set():
                                        self._set_state("IDLE_LISTENING", "Repetição concluída")
                                    break
                                continue

                            INCOMPLETE_SINGLE_WORDS = {
                                "faz", "faca", "faça", "fazer", "cria", "crie", "criar",
                                "ve", "vê", "ver", "olha", "olhe", "quero", "preciso",
                                "pode", "me", "um", "uma", "o", "a", "de", "do", "da",
                                "no", "na", "para", "pra", "por", "se", "que", "como",
                            }
                            words_so_far = cmd_text.strip().split()
                            while not cmd_text.strip() or (
                                len(words_so_far) == 1 and words_so_far[0].lower().strip(".,!?") in INCOMPLETE_SINGLE_WORDS
                            ):
                                dbg.info(
                                    "STT",
                                    f"Frase ainda incompleta ('{cmd_text}'); escutando continuação para juntar tudo...",
                                )
                                self._set_state("CAPTURING_COMMAND", "Aguardando continuação da frase...")
                                self.audio.play_sfx("listening_start", blocking=True)
                                follow_alts = self.listener.listen_from_open_source(
                                    source,
                                    timeout=6.0,
                                    phrase_time_limit=30.0,
                                    context_tag="FOLLOW_UP_CMD",
                                )
                                if not follow_alts:
                                    break
                                is_w2, extracted_follow, best_follow = self.listener.match_wake_word_across_alternatives(follow_alts)
                                piece = extracted_follow if (is_w2 and extracted_follow) else best_follow
                                cmd_text = (f"{cmd_text.strip()} {piece.strip()}").strip()
                                words_so_far = cmd_text.split()
                                dbg.info("STT", f"Frase combinada até agora: '{cmd_text}'")

                            if not cmd_text:
                                self._set_state("CAPTURING_COMMAND", "Wake-word isolada detectada; aguardando comando após o bip")
                                self.audio.play_sfx("listening_start", blocking=True)
                                follow_alts = self.listener.listen_from_open_source(
                                    source,
                                    timeout=6.0,
                                    phrase_time_limit=15.0,
                                    context_tag="FOLLOW_UP_CMD",
                                )
                                if follow_alts:
                                    _, extracted_follow, best_follow = self.listener.match_wake_word_across_alternatives(follow_alts)
                                    cmd_text = extracted_follow if extracted_follow else best_follow

                            if cmd_text and not (
                                len(cmd_text.split()) == 1 and cmd_text.lower().strip(".,!?") in INCOMPLETE_SINGLE_WORDS
                            ):
                                self._inject_and_send_voice_command(cmd_text)
                                break
                            else:
                                self._set_state("IDLE_LISTENING", "Comando incompleto cancelado")
                except Exception as mic_loop_exc:
                    dbg.error("MIC", f"Erro no stream contínuo do microfone: {mic_loop_exc}")
                    time.sleep(0.5)

        except KeyboardInterrupt:
            dbg.info("INIT", "Interrupção por teclado (Ctrl+C) recebida; encerrando...")
        finally:
            self._running.clear()
            self.watcher.stop()
            self.remote_sync.stop()
            if HAS_KEYBOARD:
                try:
                    keyboard.unhook_all_hotkeys()
                except Exception:
                    pass
            if not self._shutdown_requested.is_set():
                self.audio.play_sfx("skip", blocking=True)
            global SINGLE_INSTANCE_SOCKET
            if SINGLE_INSTANCE_SOCKET is not None:
                try:
                    SINGLE_INSTANCE_SOCKET.close()
                except Exception:
                    pass
                SINGLE_INSTANCE_SOCKET = None
            try:
                pid_file = ROOT_DIR / "logs" / "agy_voice.pid"
                if pid_file.exists():
                    pid_file.unlink()
            except Exception:
                pass
            dbg.info("INIT", "AGY-Voice finalizado com segurança.")
            if self._shutdown_requested.is_set():
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(0)


SINGLE_INSTANCE_SOCKET: Optional[socket.socket] = None
SINGLE_INSTANCE_PORT = 48092


def ensure_single_instance() -> None:
    """Garante que apenas UMA instância do AGY-Voice rode por vez via Socket Lock OS-level (porta 48092)."""
    global SINGLE_INSTANCE_SOCKET
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
        s.listen(1)
        SINGLE_INSTANCE_SOCKET = s
    except OSError:
        # Já existe uma instância rodando neste PC
        try:
            dbg.info("INIT", f"Instância duplicada detectada (porta {SINGLE_INSTANCE_PORT} ocupada). Encerrando processo duplicado (PID={os.getpid()})...")
        except Exception:
            pass
        sys.exit(0)

    # Atualiza o arquivo de PID para diagnóstico
    pid_file = ROOT_DIR / "logs" / "agy_voice.pid"
    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(
        description="AGY-Voice Service: Controle de Voz Local + Ponte Remota (Vercel & CasaOS) para Antigravity IDE"
    )
    parser.add_argument("--cdp-port", type=int, default=9000, help="Porta base do CDP da IDE (padrão: 9000)")
    parser.add_argument("--mic-index", type=int, default=None, help="Índice do microfone (use --list-mics para ver)")
    parser.add_argument(
        "--voice",
        type=str,
        default="pt-BR-AntonioNeural",
        help="Voz neural Edge-TTS (ex: pt-BR-AntonioNeural ou pt-BR-FranciscaNeural)",
    )
    parser.add_argument("--self-test", action="store_true", help="Executa auto-diagnóstico completo (CDP + Mic + Cloud Sync) e sai")
    parser.add_argument("--test-audio", action="store_true", help="Testa todos os efeitos sonoros e a síntese de voz TTS")
    parser.add_argument("--test-inject", type=str, default=None, help="Injeta e envia uma mensagem de teste no chat aberto")
    parser.add_argument("--list-mics", action="store_true", help="Lista todos os microfones disponíveis e sai")

    args = parser.parse_args()

    if args.list_mics:
        VoiceCommandListener.list_microphones()
        return 0

    if not (args.self_test or args.test_audio or args.test_inject):
        ensure_single_instance()

    orchestrator = AntigravityVoiceOrchestrator(
        cdp_port=args.cdp_port,
        mic_index=args.mic_index,
        voice=args.voice,
    )

    if args.self_test:
        ok = orchestrator.run_self_diagnostics()
        snapshot = orchestrator.build_remote_state_snapshot()
        from backend import firebase_service
        fb_ok = firebase_service.publish_pc_state(snapshot)
        dbg.info(
            "CLOUD",
            f"Teste de publicação de estado no Firebase Firestore: {'SUCESSO' if fb_ok else 'FALHOU'}",
            active_project=snapshot.get("active_project"),
            recent_messages_count=len(snapshot.get("recent_messages") or []),
            local_ip=snapshot.get("local_ip"),
        )
        return 0 if ok else 1

    if args.test_audio:
        dbg.info("INIT", "Iniciando teste de todos os efeitos sonoros e voz neural...")
        for sfx_name in ["ready", "listening_start", "command_accepted", "message_sent", "new_message", "skip"]:
            orchestrator.audio.play_sfx(sfx_name, blocking=True)
            time.sleep(0.15)
        orchestrator.audio.speak(
            "Teste de áudio concluído. Efeitos sonoros e voz neural funcionando perfeitamente.",
            clean_markdown=False,
        )
        return 0

    if args.test_inject:
        orchestrator._inject_and_send_voice_command(args.test_inject)
        return 0

    orchestrator.start_loop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
