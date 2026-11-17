"""
chat_watcher.py - Monitor Ultrarrápido (O(1) via File Byte-Offset) de Respostas do Chat da IDE Antigravity.

Como funciona:
1. Acompanha as conversas ativas em `C:/Users/chick/.gemini/antigravity/brain/<conversation-id>/.system_generated/logs/transcript.jsonl`.
2. Em vez de reler arquivos grandes (ex: conversas com 20.000+ steps como o PuzzleBox) do início,
   salva o `byte_offset` exato de cada `transcript.jsonl` e lê APENAS as linhas novas adicionadas no final (< 0.5ms)!
3. Quando `truncated_fields` estiver presente na linha nova, busca apenas aquela linha em `transcript_full.jsonl`.
"""

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from cdp_bridge import AntigravityCDPBridge, ChatTargetInfo
from logger import dbg


@dataclass
class AgentChatMessage:
    conversation_id: str
    step_index: int
    created_at: str
    text: str
    is_question: bool = False


class AntigravityChatWatcher:
    """Observa em background o chat aberto na IDE e dispara callback em < 1ms quando uma nova resposta chega."""

    def __init__(
        self,
        cdp_bridge: AntigravityCDPBridge,
        on_new_message: Callable[[AgentChatMessage], None],
        brain_root: Optional[Path] = None,
        poll_interval_sec: float = 0.8,
    ) -> None:
        self.cdp = cdp_bridge
        self.on_new_message = on_new_message
        self.brain_root = brain_root or (Path.home() / ".gemini" / "antigravity" / "brain")
        self.poll_interval_sec = poll_interval_sec

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._current_conv_id: Optional[str] = None
        # Guarda quantas linhas/bytes já foram processados em cada conversa para leitura O(1) instantânea
        self._conv_line_counts: Dict[str, int] = {}
        self._conv_byte_offsets: Dict[str, int] = {}
        self._seen_steps: Set[tuple[str, int]] = set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._watch_loop,
            name="ChatWatcher",
            daemon=True,
        )
        self._thread.start()
        dbg.info("CHAT", "Monitor O(1) de respostas do chat iniciado", brain_root=str(self.brain_root))

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        dbg.info("CHAT", "Monitor de respostas do chat encerrado")

    def _get_transcript_paths(self, conv_id: str) -> tuple[Path, Path]:
        logs_dir = self.brain_root / conv_id / ".system_generated" / "logs"
        return logs_dir / "transcript.jsonl", logs_dir / "transcript_full.jsonl"

    def _read_single_full_line(self, full_path: Path, target_line_idx: int, target_step_index: int) -> Optional[Dict[str, Any]]:
        """Busca apenas o step desejado em transcript_full.jsonl lendo do final do arquivo (rápido mesmo em arquivos grandes)."""
        if not full_path.exists():
            return None
        try:
            # Lê apenas os últimos 256 KB de transcript_full.jsonl (onde sempre estão os steps recentes)
            file_size = full_path.stat().st_size
            read_size = min(file_size, 256 * 1024)
            with open(full_path, "rb") as bf:
                bf.seek(max(0, file_size - read_size))
                tail_text = bf.read().decode("utf-8", errors="replace")
            for raw_line in reversed(tail_text.splitlines()):
                raw_line = raw_line.strip()
                if not raw_line.startswith("{"):
                    continue
                try:
                    obj = json.loads(raw_line)
                    if int(obj.get("step_index", -1)) == target_step_index:
                        return obj
                except Exception:
                    continue
        except Exception as exc:
            dbg.warn("CHAT", f"Aviso ao ler final de transcript_full.jsonl: {exc}")
        return None

    def _extract_agent_message_from_step(
        self,
        step_obj: Dict[str, Any],
        line_idx: int,
        full_path: Path,
    ) -> Optional[tuple[int, str, str, bool]]:
        """
        Analisa uma linha de `transcript.jsonl`.
        Retorna `(step_index, created_at, texto_limpo, is_question)` se for uma resposta visível ao usuário
        (ou chamada de `ask_question`), ou `None` se for apenas chamada de ferramenta intermediária silenciosa.
        """
        if step_obj.get("type") != "PLANNER_RESPONSE":
            return None
        if step_obj.get("status") != "DONE":
            return None

        step_index = int(step_obj.get("step_index", line_idx))
        created_at = str(step_obj.get("created_at", ""))

        truncated = step_obj.get("truncated_fields") or []
        if truncated and full_path.exists():
            full_obj = self._read_single_full_line(full_path, line_idx, step_index)
            if full_obj is not None:
                step_obj = full_obj

        content = (step_obj.get("content") or "").strip()
        if "}}]沉淀" in content:
            content = content.split("}}]沉淀")[-1].strip()
        tool_calls = step_obj.get("tool_calls") or []

        question_texts: List[str] = []
        has_other_blocking_tools = False
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            t_name = str(tc.get("name") or tc.get("tool_name") or "")
            args = tc.get("arguments") or tc.get("args") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    args = {}
            if not isinstance(args, dict):
                args = {}

            if "ask_question" in t_name:
                questions = args.get("questions") or []
                if isinstance(questions, list):
                    for q in questions:
                        if isinstance(q, dict):
                            q_str = str(q.get("question", ""))
                            opts = [str(o) for o in (q.get("options") or []) if o]
                            if q_str:
                                opts_str = ". Opções: " + ", ".join(opts) if opts else ""
                                question_texts.append(f"Pergunta do Antigravity: {q_str}{opts_str}")
                        elif isinstance(q, str) and q.strip():
                            question_texts.append(f"Pergunta do Antigravity: {q.strip()}")
            elif "write_file" in t_name or "edit_file" in t_name:
                meta = args.get("ArtifactMetadata")
                if isinstance(meta, dict) and meta.get("RequestFeedback"):
                    summary = meta.get("Summary") or "Plano ou documento aguardando sua aprovação."
                    question_texts.append(f"O Antigravity enviou um documento para revisão: {summary}")
            else:
                has_other_blocking_tools = True

        if has_other_blocking_tools and not question_texts:
            return None

        combined_parts = []
        if content:
            combined_parts.append(content)
        if question_texts:
            combined_parts.extend(question_texts)

        final_text = "\n\n".join(combined_parts).strip()
        if not final_text:
            return None

        return (step_index, created_at, final_text, bool(question_texts))

    def _fast_init_conversation(self, conv_id: str) -> None:
        """Posiciona o ponteiro no final do arquivo `transcript.jsonl` instantaneamente (sem parsear histórico antigo!)."""
        compact_path, _ = self._get_transcript_paths(conv_id)
        if not compact_path.exists():
            return
        try:
            size = compact_path.stat().st_size
            # Lê apenas os últimos 32 KB para marcar os últimos step_index como já vistos
            read_bytes = min(size, 32 * 1024)
            with open(compact_path, "rb") as bf:
                bf.seek(max(0, size - read_bytes))
                tail = bf.read().decode("utf-8", errors="replace")
            for raw_line in tail.splitlines():
                raw_line = raw_line.strip()
                if not raw_line.startswith("{"):
                    continue
                try:
                    obj = json.loads(raw_line)
                    s_idx = obj.get("step_index")
                    if s_idx is not None:
                        self._seen_steps.add((conv_id, int(s_idx)))
                except Exception:
                    pass
            self._conv_byte_offsets[conv_id] = size
        except Exception as exc:
            dbg.warn("CHAT", f"Erro ao inicializar offset de {conv_id}: {exc}")

    def _scan_new_lines_only(self, conv_id: str) -> List[AgentChatMessage]:
        """Lê APENAS os bytes recém-gravados após `_conv_byte_offsets[conv_id]` (< 0.5ms)."""
        compact_path, full_path = self._get_transcript_paths(conv_id)
        if not compact_path.exists():
            return []

        new_messages: List[AgentChatMessage] = []
        try:
            current_size = compact_path.stat().st_size
            last_offset = self._conv_byte_offsets.get(conv_id, 0)
            if current_size <= last_offset:
                return []

            # Recua 4KB de margem para nunca cortar uma linha no meio se estava sendo escrita
            seek_pos = max(0, last_offset - 4096)
            with open(compact_path, "rb") as bf:
                bf.seek(seek_pos)
                chunk = bf.read().decode("utf-8", errors="replace")

            self._conv_byte_offsets[conv_id] = current_size

            for raw_line in chunk.splitlines():
                raw_line = raw_line.strip()
                if not raw_line.startswith("{"):
                    continue
                try:
                    step_obj = json.loads(raw_line)
                except Exception:
                    continue

                if step_obj.get("status") != "DONE":
                    continue

                step_index = int(step_obj.get("step_index", -1))
                if step_index < 0:
                    continue
                key = (conv_id, step_index)
                if key in self._seen_steps:
                    continue

                self._seen_steps.add(key)
                extracted = self._extract_agent_message_from_step(step_obj, step_index, full_path)
                if extracted is not None:
                    s_idx, created_at, text, is_q = extracted
                    new_messages.append(
                        AgentChatMessage(
                            conversation_id=conv_id,
                            step_index=s_idx,
                            created_at=created_at,
                            text=text,
                            is_question=is_q,
                        )
                    )
        except Exception as exc:
            dbg.error("CHAT", f"Erro na leitura incremental de {conv_id}: {exc}")

        return new_messages

    def get_latest_message_for_active_chat(self) -> Optional[AgentChatMessage]:
        """Lê apenas os últimos 64KB da conversa ativa para encontrar a última resposta em < 5ms!"""
        target = self.cdp.get_active_chat_from_http_only() or self.cdp.find_active_chat(verbose=False)
        conv_id = target.conversation_id if target else self._current_conv_id
        if not conv_id:
            return None

        compact_path, full_path = self._get_transcript_paths(conv_id)
        if not compact_path.exists():
            return None

        try:
            size = compact_path.stat().st_size
            read_bytes = min(size, 64 * 1024)
            with open(compact_path, "rb") as bf:
                bf.seek(max(0, size - read_bytes))
                tail = bf.read().decode("utf-8", errors="replace")

            for raw_line in reversed(tail.splitlines()):
                raw_line = raw_line.strip()
                if not raw_line.startswith("{"):
                    continue
                try:
                    step_obj = json.loads(raw_line)
                except Exception:
                    continue
                s_idx = int(step_obj.get("step_index", 0))
                extracted = self._extract_agent_message_from_step(step_obj, s_idx, full_path)
                if extracted is not None:
                    step_idx, created_at, text, is_q = extracted
                    return AgentChatMessage(
                        conversation_id=conv_id,
                        step_index=step_idx,
                        created_at=created_at,
                        text=text,
                        is_question=is_q,
                    )
        except Exception as exc:
            dbg.error("CHAT", f"Erro ao buscar última mensagem de {conv_id}: {exc}")
        return None

    def get_recent_conversation_messages(self, limit: int = 16) -> List[Dict[str, Any]]:
        """
        Retorna as últimas `limit` mensagens (USER + AGENT) da conversa ativa em < 5ms
        para exibição ao vivo na GUI Web (CasaOS e agy-voice.vercel.app).
        """
        target = self.cdp.get_active_chat_from_http_only() or self.cdp.find_active_chat(verbose=False)
        conv_id = target.conversation_id if target else self._current_conv_id
        if not conv_id:
            return []

        compact_path, full_path = self._get_transcript_paths(conv_id)
        if not compact_path.exists():
            return []

        messages: List[Dict[str, Any]] = []
        try:
            size = compact_path.stat().st_size
            read_bytes = min(size, 512 * 1024)
            with open(compact_path, "rb") as bf:
                bf.seek(max(0, size - read_bytes))
                tail = bf.read().decode("utf-8", errors="replace")

            for raw_line in tail.splitlines():
                raw_line = raw_line.strip()
                if not raw_line.startswith("{"):
                    continue
                try:
                    step_obj = json.loads(raw_line)
                except Exception:
                    continue

                s_type = step_obj.get("type")
                s_idx = int(step_obj.get("step_index", 0))
                created_at = str(step_obj.get("created_at", ""))

                if s_type == "USER_INPUT" and step_obj.get("source") == "USER_EXPLICIT":
                    raw_content = str(step_obj.get("content") or "")
                    m = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", raw_content, re.DOTALL)
                    user_text = m.group(1).strip() if m else raw_content.strip()
                    if user_text and not user_text.startswith("<CONTEXT_SUMMARY>"):
                        messages.append({
                            "role": "user",
                            "step_index": s_idx,
                            "created_at": created_at,
                            "text": user_text[:2500],
                            "is_question": False,
                        })
                elif s_type == "PLANNER_RESPONSE" and step_obj.get("status") == "DONE":
                    extracted = self._extract_agent_message_from_step(step_obj, s_idx, full_path)
                    if extracted is not None:
                        step_idx, c_at, text, is_q = extracted
                        messages.append({
                            "role": "agent",
                            "step_index": step_idx,
                            "created_at": c_at,
                            "text": text[:3500],
                            "is_question": is_q,
                        })
        except Exception as exc:
            dbg.error("CHAT", f"Erro ao ler histórico recente de {conv_id}: {exc}")

        return messages[-limit:]

    def _watch_loop(self) -> None:
        last_cdp_check = 0.0
        cached_target: Optional[ChatTargetInfo] = None

        # Inicializa instantaneamente os offsets de todas as conversas existentes (< 15ms no total!)
        t0 = time.perf_counter()
        try:
            if self.brain_root.exists():
                for conv_dir in self.brain_root.iterdir():
                    if conv_dir.is_dir() and (conv_dir / ".system_generated" / "logs" / "transcript.jsonl").exists():
                        self._fast_init_conversation(conv_dir.name)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                dbg.info(
                    "CHAT",
                    f"Conversas indexadas em {dt_ms:.1f}ms!",
                    conversations=len(self._conv_byte_offsets),
                    seen_steps=len(self._seen_steps),
                )
        except Exception as init_exc:
            dbg.warn("CHAT", f"Erro ao indexar conversas iniciais: {init_exc}")

        while not self._stop_event.is_set():
            try:
                now = time.perf_counter()
                if now - last_cdp_check >= 5.0 or cached_target is None:
                    cached_target = self.cdp.get_active_chat_from_http_only()
                    last_cdp_check = now

                if cached_target and cached_target.conversation_id:
                    conv_id = cached_target.conversation_id
                    if conv_id != self._current_conv_id:
                        dbg.info(
                            "CHAT",
                            f"Conversa aberta detectada na IDE: {conv_id}",
                            title=cached_target.title[:60],
                            is_vscode_ide=cached_target.is_vscode_ide,
                        )
                        self._current_conv_id = conv_id

                # Monitora APENAS a conversa ativa aberta na IDE (evita que duas conversas diferentes se atropelem!)
                if self._current_conv_id:
                    cid = self._current_conv_id
                    if cid not in self._conv_byte_offsets:
                        self._fast_init_conversation(cid)
                    else:
                        new_msgs = self._scan_new_lines_only(cid)
                        for msg in new_msgs:
                            dbg.info(
                                "CHAT",
                                f"NOVA RESPOSTA DO AGENTE DETECTADA! (conv={msg.conversation_id[:8]} step=#{msg.step_index})",
                                chars=len(msg.text),
                                is_question=msg.is_question,
                                preview=msg.text[:140],
                            )
                            try:
                                self.on_new_message(msg)
                            except Exception as cb_exc:
                                dbg.error("CHAT", f"Erro no callback on_new_message: {cb_exc}")

            except Exception as loop_exc:
                dbg.error("CHAT", f"Erro no loop do ChatWatcher: {loop_exc}")

            self._stop_event.wait(self.poll_interval_sec)
