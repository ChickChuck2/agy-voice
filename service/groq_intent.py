"""
service/groq_intent.py - Classificador Semântico de Intenções de Voz via Groq API.

Permite identificar com alta precisão quando o usuário está dando um comando de controle
local para o AGY-Voice ("cala a boca", "para", "repete", "fala de novo", "desliga",
"fecha o programa", etc.) — sem depender apenas de palavras-chave rígidas, mantendo
proteção contra eco das caixas de som e falsos positivos em prompts de programação.
"""

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    from service.logger import dbg
except ImportError:
    from logger import dbg

ROOT_DIR = Path(__file__).resolve().parent.parent
GROQ_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
DEFAULT_GROQ_MODEL = os.getenv("GROQ_INTENT_MODEL", "openai/gpt-oss-20b")

VALID_INTENTS = {"stop", "repeat", "shutdown", "none"}

# Limiares mínimos de confiança por contexto e intenção
CONFIDENCE_THRESHOLDS: Dict[str, Dict[str, float]] = {
    "barge_in": {
        "stop": 0.72,
        "repeat": 0.72,
        "shutdown": 0.85,
    },
    "command": {
        "stop": 0.75,
        "repeat": 0.75,
        "shutdown": 0.85,
    },
    "post_tts_idle": {
        "repeat": 0.80,
    },
}


def _parse_env_file_for_key(env_path: Path, key_name: str = "GROQ_API_KEY") -> str:
    """Lê uma variável de um arquivo `.env` sem expor ou modificar o arquivo."""
    if not env_path.exists() or not env_path.is_file():
        return ""
    try:
        for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key_name:
                val = v.strip().strip('"').strip("'").strip()
                if val:
                    return val
    except Exception:
        pass
    return ""


def discover_groq_api_key(extra_env_paths: Optional[List[Path]] = None) -> Tuple[str, str]:
    """
    Descobre `GROQ_API_KEY` com segurança (NUNCA retorna ou loga em logs externos).
    Ordem: variável de ambiente -> `.env` do agy-voice -> `.env` local de repos irmãos.
    Retorna `(api_key, source_label)`.
    """
    env_val = os.getenv("GROQ_API_KEY", "").strip()
    if env_val:
        return env_val, "env:GROQ_API_KEY"

    candidates: List[Tuple[Path, str]] = [
        (ROOT_DIR / ".env", "file:agy-voice/.env"),
        (ROOT_DIR.parent / "Assistant" / ".env", "file:Assistant/.env"),
        (ROOT_DIR.parent / "CarlosAPI" / ".env", "file:CarlosAPI/.env"),
    ]
    if extra_env_paths:
        candidates = [(p, f"file:{p.name}") for p in extra_env_paths] + candidates

    for path, label in candidates:
        found = _parse_env_file_for_key(path, "GROQ_API_KEY")
        if found:
            return found, label

    return "", "none"


class GroqVoiceIntentClassifier:
    """Classifica intenções de voz pt-BR em < 300ms usando Groq Chat Completions (JSON mode)."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: str = DEFAULT_GROQ_MODEL,
        timeout_sec: float = 3.5,
    ) -> None:
        if api_key is not None:
            self._api_key = api_key.strip()
            self._key_source = "explicit" if self._api_key else "none"
        else:
            self._api_key, self._key_source = discover_groq_api_key()

        self.model = model
        self.timeout_sec = timeout_sec
        self._tried_model_autodiscovery = False

        if self._api_key:
            dbg.info(
                "GROQ",
                "Classificador semântico Groq inicializado",
                model=self.model,
                key_source=self._key_source,
            )
        else:
            dbg.warn(
                "GROQ",
                "GROQ_API_KEY não encontrada; operando apenas com fallback regex local.",
            )

    @property
    def enabled(self) -> bool:
        return bool(self._api_key)

    @staticmethod
    def _build_messages(
        transcripts: List[str],
        context: str,
        currently_speaking: str = "",
    ) -> List[Dict[str, str]]:
        clean_alts = [t.strip() for t in transcripts if t and t.strip()][:5]
        alts_json = json.dumps(clean_alts, ensure_ascii=False)

        if context == "barge_in":
            speaking_excerpt = (currently_speaking or "").strip()[:450]
            system_prompt = (
                "Você é o classificador de interrupção (barge-in) de um assistente de voz em Português (PT-BR).\n"
                "O assistente ESTÁ FALANDO em voz alta neste exato momento e o microfone captou áudio.\n"
                "Analise as transcrições candidatas e decida se o usuário deu um comando DIRETO ao assistente:\n"
                "- \"stop\": mandar calar a boca, parar de falar, ficar quieto, silêncio, cancelar leitura, dizer chega / tá bom / já entendi / pode parar.\n"
                "- \"repeat\": pedir para repetir, falar de novo, ler de novo, começar de novo, dizer que não ouviu ou não entendeu.\n"
                "- \"shutdown\": mandar explicitamente desligar o assistente ou fechar/encerrar o programa.\n"
                "- \"none\": eco ou fragmento do que o próprio assistente está falando, ruído, conversa paralela, ou frase que não é nenhum dos 3 comandos.\n"
                "Responda APENAS JSON válido: {\"intent\": \"stop\"|\"repeat\"|\"shutdown\"|\"none\", \"confidence\": 0.0..1.0, \"reason\": \"curta\"}."
            )
            user_prompt = (
                f"Texto que o assistente está falando agora:\n\"\"\"{speaking_excerpt}\"\"\"\n\n"
                f"Transcrições captadas pelo microfone: {alts_json}"
            )
        elif context == "post_tts_idle":
            system_prompt = (
                "Você analisa uma fala curta captada logo após um assistente de voz terminar de ler uma resposta em PT-BR.\n"
                "Decida se o usuário pediu claramente para REPETIR o que acabou de ser falado:\n"
                "- \"repeat\": quer ouvir de novo (ex: 'repete', 'como?', 'não entendi o final', 'fala novamente', 'pode repetir').\n"
                "- \"none\": qualquer outra coisa (comentário, pergunta, conversa com outra pessoa, elogio, ou comando de outro assunto).\n"
                "Responda APENAS JSON válido: {\"intent\": \"repeat\"|\"none\", \"confidence\": 0.0..1.0, \"reason\": \"curta\"}."
            )
            user_prompt = f"Transcrições captadas logo após a leitura: {alts_json}"
        else:
            # context == "command" (usuário acabou de chamar a wake-word "Antigravity, <cmd>" ou respondeu "Ler resposta?")
            system_prompt = (
                "Você classifica o comando dito ao assistente de voz AGY-Voice (em PT-BR) após o usuário chamá-lo.\n"
                "Classifique em uma das 4 intenções:\n"
                "- \"stop\": mandar o assistente parar de falar / calar a boca / cancelar leitura.\n"
                "- \"repeat\": mandar o assistente repetir ou ler novamente a última resposta.\n"
                "- \"shutdown\": mandar desligar, encerrar ou fechar o programa assistente (quando o usuário diz 'desliga', 'se desliga', 'pode desligar o programa', 'fecha o programa', 'encerra', 'tchau pode fechar').\n"
                "- \"none\": qualquer tarefa, pergunta ou pedido de programação destinado à IDE.\n\n"
                "Exemplos:\n"
                "- 'pode desligar o programa' -> {\"intent\":\"shutdown\",\"confidence\":0.98,\"reason\":\"pedido direto de desligar\"}\n"
                "- 'se desliga aí' -> {\"intent\":\"shutdown\",\"confidence\":0.98,\"reason\":\"pedido direto de desligar\"}\n"
                "- 'fecha o programa' -> {\"intent\":\"shutdown\",\"confidence\":0.98,\"reason\":\"pedido direto de fechar\"}\n"
                "- 'repete o que você disse' -> {\"intent\":\"repeat\",\"confidence\":0.98,\"reason\":\"pedido de repetir\"}\n"
                "- 'cala a boca' -> {\"intent\":\"stop\",\"confidence\":0.98,\"reason\":\"pedido de parar fala\"}\n"
                "- 'cria um botão para fechar o programa' -> {\"intent\":\"none\",\"confidence\":0.99,\"reason\":\"tarefa de codigo\"}\n"
                "- 'como desligar o servidor em python' -> {\"intent\":\"none\",\"confidence\":0.99,\"reason\":\"pergunta de codigo\"}\n"
                "- 'repete esse loop 5 vezes' -> {\"intent\":\"none\",\"confidence\":0.99,\"reason\":\"tarefa de codigo\"}\n\n"
                "Responda APENAS JSON válido: {\"intent\": \"stop\"|\"repeat\"|\"shutdown\"|\"none\", \"confidence\": 0.0..1.0, \"reason\": \"curta\"}."
            )
            user_prompt = f"Comando após wake-word (ou escolha de leitura): {alts_json}"

        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

    def _autodiscover_chat_model(self) -> Optional[str]:
        """Consulta /v1/models e seleciona automaticamente um modelo de chat disponível."""
        if self._tried_model_autodiscovery or not self._api_key:
            return None
        self._tried_model_autodiscovery = True
        try:
            req = urllib.request.Request(
                GROQ_MODELS_URL,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "User-Agent": "AGY-Voice/2.0",
                },
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))

            excluded = ("whisper", "tts", "orpheus", "guard", "safeguard")
            candidates = [
                str(m.get("id") or "").strip()
                for m in (data.get("data") or [])
                if m.get("id") and not any(x in str(m.get("id")).lower() for x in excluded)
            ]
            if not candidates:
                return None

            preferences = ("gpt-oss-20b", "qwen", "llama", "gpt-oss-120b")
            for pref in preferences:
                for cid in candidates:
                    if pref in cid.lower() and cid != self.model:
                        return cid
            return candidates[0]
        except Exception as exc:
            dbg.warn("GROQ", f"Falha na auto-descoberta de modelos Groq: {exc}")
            return None

    def classify(
        self,
        transcripts: List[str],
        context: str = "command",
        currently_speaking: str = "",
        _retried_404: bool = False,
    ) -> Optional[Tuple[str, float, str]]:
        """
        Retorna `(intent, confidence, reason)` validado pelo limiar do contexto,
        ou `None` se a API não estiver configurada ou falhar (permitindo fallback regex).
        """
        if not self._api_key or not transcripts:
            return None

        clean_alts = [t.strip() for t in transcripts if t and t.strip()]
        if not clean_alts:
            return None

        payload: Dict[str, object] = {
            "model": self.model,
            "temperature": 0.0,
            "max_tokens": 180,
            "response_format": {"type": "json_object"},
            "messages": self._build_messages(clean_alts, context, currently_speaking),
        }
        model_lower = self.model.lower()
        if "gpt-oss" in model_lower:
            payload["reasoning_effort"] = "low"
        elif "qwen" in model_lower:
            payload["reasoning_effort"] = "none"

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "User-Agent": "AGY-Voice/2.0",
        }

        t0 = time.perf_counter()
        try:
            req = urllib.request.Request(
                GROQ_CHAT_COMPLETIONS_URL,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                raw_body = resp.read().decode("utf-8", errors="replace")

            dt_ms = (time.perf_counter() - t0) * 1000.0
            parsed_resp = json.loads(raw_body)
            content_str = (
                parsed_resp.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "{}")
            )
            result = json.loads(content_str)
            intent = str(result.get("intent") or "none").strip().lower()
            if intent not in VALID_INTENTS:
                intent = "none"

            try:
                confidence = float(result.get("confidence", 0.0))
            except (TypeError, ValueError):
                confidence = 0.0
            reason = str(result.get("reason") or "")[:100]

            # Valida contra limiar do contexto
            ctx_thresholds = CONFIDENCE_THRESHOLDS.get(context, CONFIDENCE_THRESHOLDS["command"])
            if intent != "none":
                min_conf = ctx_thresholds.get(intent, 1.0)
                if confidence < min_conf:
                    dbg.info(
                        "GROQ",
                        f"[{context}] Intenção '{intent}' descartada por baixa confiança ({confidence:.2f} < {min_conf:.2f})",
                        groq_ms=round(dt_ms, 1),
                        reason=reason,
                    )
                    return ("none", confidence, f"below_threshold:{intent}")

            dbg.info(
                "GROQ",
                f"[{context}] Classificação Groq -> {intent.upper()} ({confidence:.2f})",
                groq_ms=round(dt_ms, 1),
                reason=reason,
                top_transcript=clean_alts[0][:60],
            )
            return (intent, confidence, reason)

        except urllib.error.HTTPError as http_err:
            dt_ms = (time.perf_counter() - t0) * 1000.0
            err_body = ""
            try:
                err_body = http_err.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                pass
            if http_err.code == 404 and not _retried_404:
                new_model = self._autodiscover_chat_model()
                if new_model and new_model != self.model:
                    dbg.warn("GROQ", f"Modelo '{self.model}' indisponível (404). Trocando dinamicamente para '{new_model}'.")
                    self.model = new_model
                    return self.classify(
                        transcripts,
                        context=context,
                        currently_speaking=currently_speaking,
                        _retried_404=True,
                    )
            dbg.warn(
                "GROQ",
                f"[{context}] HTTP {http_err.code} na Groq API (usando fallback regex)",
                groq_ms=round(dt_ms, 1),
                detail=err_body,
            )
            return None
        except Exception as exc:
            dt_ms = (time.perf_counter() - t0) * 1000.0
            dbg.warn(
                "GROQ",
                f"[{context}] Falha ao consultar Groq API (usando fallback regex): {type(exc).__name__}: {exc}",
                groq_ms=round(dt_ms, 1),
            )
            return None
