"""
logger.py - Sistema de Debug Logging e Telemetria 100% Detalhado para o AGY-Voice.

Fornece:
1. Console colorido ANSI com timestamps em milissegundos, thread/task atual,
   categoria semântica ([CDP], [MIC], [STT], [TTS], [CHAT], [STATE], [HOTKEY]) e dados estruturados.
2. Arquivo de log rotativo detalhado em `logs/agy_voice_debug.log`.
3. Arquivo de rastreamento wire-level do protocolo CDP em `logs/cdp_wire_trace.jsonl`.
4. Decoradores de medição de tempo de execução em milissegundos.
"""

import asyncio
import functools
import inspect
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional

try:
    import colorama
    colorama.init(autoreset=True)
except ImportError:
    pass

# Diretório base do projeto (raiz) e pasta de logs
BASE_DIR = Path(__file__).resolve().parent.parent
LOGS_DIR = BASE_DIR / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)

DEBUG_LOG_FILE = LOGS_DIR / "agy_voice_debug.log"
CDP_TRACE_FILE = LOGS_DIR / "cdp_wire_trace.jsonl"

# Códigos ANSI para o terminal
class AnsiColors:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    GRAY = "\033[90m"
    RED = "\033[91m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    BLUE = "\033[94m"
    MAGENTA = "\033[95m"
    CYAN = "\033[96m"
    WHITE = "\033[97m"
    BG_RED = "\033[41m"
    BG_GREEN = "\033[42m"
    BG_BLUE = "\033[44m"
    BG_MAGENTA = "\033[45m"

CATEGORY_COLORS = {
    "INIT": AnsiColors.CYAN + AnsiColors.BOLD,
    "STATE": AnsiColors.MAGENTA + AnsiColors.BOLD,
    "CDP": AnsiColors.BLUE + AnsiColors.BOLD,
    "CDP:WS": AnsiColors.BLUE,
    "CDP:DOM": AnsiColors.CYAN,
    "MIC": AnsiColors.GREEN,
    "MIC:RMS": AnsiColors.GRAY,
    "STT": AnsiColors.GREEN + AnsiColors.BOLD,
    "TTS": AnsiColors.YELLOW + AnsiColors.BOLD,
    "SFX": AnsiColors.YELLOW,
    "CHAT": AnsiColors.CYAN + AnsiColors.BOLD,
    "CLOUD": AnsiColors.BLUE + AnsiColors.BOLD,
    "SYNC": AnsiColors.CYAN,
    "HOTKEY": AnsiColors.MAGENTA,
    "PERF": AnsiColors.GRAY,
    "WARN": AnsiColors.YELLOW + AnsiColors.BOLD,
    "ERROR": AnsiColors.RED + AnsiColors.BOLD,
}


class AgyDebugLogger:
    """Logger centralizado com suporte a 100% de visibilidade de eventos internos."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._file_logger = logging.getLogger("agy_voice_file")
        self._file_logger.setLevel(logging.DEBUG)
        self._file_logger.propagate = False

        if not self._file_logger.handlers:
            file_handler = RotatingFileHandler(
                DEBUG_LOG_FILE,
                maxBytes=10 * 1024 * 1024,  # 10 MB por arquivo
                backupCount=5,
                encoding="utf-8",
            )
            file_handler.setLevel(logging.DEBUG)
            formatter = logging.Formatter("%(message)s")
            file_handler.setFormatter(formatter)
            self._file_logger.addHandler(file_handler)

        self._session_start = time.perf_counter()
        self._event_seq = 0

    def _format_timestamp(self) -> str:
        now = datetime.now()
        return now.strftime("%Y-%m-%d %H:%M:%S.") + f"{now.microsecond // 1000:03d}"

    def _format_extra(self, data: Optional[Dict[str, Any]]) -> str:
        if not data:
            return ""
        try:
            parts = []
            for k, v in data.items():
                if isinstance(v, (dict, list)):
                    val_str = json.dumps(v, ensure_ascii=False)
                elif isinstance(v, float):
                    val_str = f"{v:.3f}"
                else:
                    val_str = str(v)
                if len(val_str) > 500:
                    val_str = val_str[:497] + "..."
                parts.append(f"{k}={val_str}")
            return " | " + " | ".join(parts)
        except Exception as exc:
            return f" | <format_err: {exc}>"

    def log(
        self,
        category: str,
        message: str,
        level: str = "DEBUG",
        data: Optional[Dict[str, Any]] = None,
        exc_info: bool = False,
    ) -> None:
        with self._lock:
            self._event_seq += 1
            seq = self._event_seq
            ts = self._format_timestamp()
            elapsed = time.perf_counter() - self._session_start
            thread_name = threading.current_thread().name
            extra_str = self._format_extra(data)

            # Linha pura para o arquivo de log
            raw_line = (
                f"[{ts}] [+{elapsed:08.3f}s] [#{seq:05d}] "
                f"[{thread_name:<14}] [{level:<5}] [{category:<8}] "
                f"{message}{extra_str}"
            )
            if exc_info:
                tb = traceback.format_exc()
                if tb and tb.strip() != "NoneType: None":
                    raw_line += f"\n{tb}"

            self._file_logger.debug(raw_line)

            # Linha colorida para o console
            cat_color = CATEGORY_COLORS.get(category, AnsiColors.WHITE)
            if level == "ERROR":
                cat_color = CATEGORY_COLORS["ERROR"]
            elif level == "WARN":
                cat_color = CATEGORY_COLORS["WARN"]

            lvl_color = (
                AnsiColors.RED + AnsiColors.BOLD
                if level == "ERROR"
                else AnsiColors.YELLOW + AnsiColors.BOLD
                if level == "WARN"
                else AnsiColors.GREEN
                if level == "INFO"
                else AnsiColors.GRAY
            )

            console_line = (
                f"{AnsiColors.GRAY}[{ts.split(' ')[1]}] "
                f"[#{seq:04d}] [{thread_name[:12]:<12}]{AnsiColors.RESET} "
                f"{lvl_color}[{level:<5}]{AnsiColors.RESET} "
                f"{cat_color}[{category:<8}]{AnsiColors.RESET} "
                f"{message}"
                f"{AnsiColors.DIM}{extra_str}{AnsiColors.RESET}"
            )
            try:
                if sys.stdout is not None:
                    print(console_line, flush=True)
                    if exc_info:
                        tb = traceback.format_exc()
                        if tb and tb.strip() != "NoneType: None":
                            print(f"{AnsiColors.RED}{tb}{AnsiColors.RESET}", flush=True)
            except Exception:
                pass

    def info(self, category: str, message: str, **kwargs: Any) -> None:
        self.log(category, message, level="INFO", data=kwargs if kwargs else None)

    def debug(self, category: str, message: str, **kwargs: Any) -> None:
        self.log(category, message, level="DEBUG", data=kwargs if kwargs else None)

    def trace(self, category: str, message: str, **kwargs: Any) -> None:
        self.log(category, message, level="TRACE", data=kwargs if kwargs else None)

    def warn(self, category: str, message: str, **kwargs: Any) -> None:
        self.log(category, message, level="WARN", data=kwargs if kwargs else None)

    def error(self, category: str, message: str, exc_info: bool = True, **kwargs: Any) -> None:
        self.log(category, message, level="ERROR", data=kwargs if kwargs else None, exc_info=exc_info)

    def state_change(self, old_state: str, new_state: str, reason: str = "", **kwargs: Any) -> None:
        payload = {"from": old_state, "to": new_state}
        if reason:
            payload["reason"] = reason
        payload.update(kwargs)
        self.log(
            "STATE",
            f"Transição de Estado: {old_state} -> {new_state}",
            level="INFO",
            data=payload,
        )

    def trace_cdp_packet(
        self,
        direction: str,
        target_id: str,
        payload: Any,
        elapsed_ms: Optional[float] = None,
    ) -> None:
        """Salva pacotes brutos JSON-RPC do CDP em `logs/cdp_wire_trace.jsonl` e loga resumo."""
        with self._lock:
            entry = {
                "timestamp": self._format_timestamp(),
                "direction": direction,  # "SEND" ou "RECV"
                "target_id": target_id,
                "elapsed_ms": round(elapsed_ms, 2) if elapsed_ms is not None else None,
                "payload": payload,
            }
            try:
                with open(CDP_TRACE_FILE, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except Exception as exc:
                self.warn("CDP:WS", f"Falha ao gravar cdp_wire_trace.jsonl: {exc}")

            if isinstance(payload, dict):
                method = payload.get("method") or f"id={payload.get('id')}"
                has_err = "error" in payload
                summary = f"{direction} [{target_id[:8]}] {method}"
                if elapsed_ms is not None:
                    summary += f" ({elapsed_ms:.1f}ms)"
                if has_err:
                    self.warn("CDP:WS", summary, error=payload.get("error"))
                else:
                    self.trace("CDP:WS", summary)


# Instância global única
dbg = AgyDebugLogger()


def log_execution_time(category: str = "PERF"):
    """Decorador que loga entrada, saída, tempo em ms e exceções de qualquer função síncrona ou assíncrona."""

    def decorator(func: Callable):
        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args, **kwargs):
                t0 = time.perf_counter()
                dbg.trace(category, f"-> ENTER async {func.__qualname__}()")
                try:
                    result = await func(*args, **kwargs)
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    dbg.debug(category, f"<- EXIT  async {func.__qualname__}()", duration_ms=round(dt_ms, 2))
                    return result
                except Exception as exc:
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    dbg.error(
                        category,
                        f"!! EXCEP async {func.__qualname__}(): {exc}",
                        duration_ms=round(dt_ms, 2),
                    )
                    raise

            return async_wrapper
        else:

            @functools.wraps(func)
            def sync_wrapper(*args, **kwargs):
                t0 = time.perf_counter()
                dbg.trace(category, f"-> ENTER {func.__qualname__}()")
                try:
                    result = func(*args, **kwargs)
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    dbg.debug(category, f"<- EXIT  {func.__qualname__}()", duration_ms=round(dt_ms, 2))
                    return result
                except Exception as exc:
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    dbg.error(
                        category,
                        f"!! EXCEP {func.__qualname__}(): {exc}",
                        duration_ms=round(dt_ms, 2),
                    )
                    raise

            return sync_wrapper

    return decorator
