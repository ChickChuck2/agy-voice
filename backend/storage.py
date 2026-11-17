"""
backend/storage.py - Persistência de configurações e atalhos rápidos de voz/prompt.
"""

import json
import os
from threading import Lock
from typing import Any, Dict, List

DATA_DIR = os.getenv(
    "DATA_DIR",
    "/tmp/data" if os.getenv("VERCEL") else os.path.join(os.path.dirname(os.path.dirname(__file__)), "data"),
)
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")

file_lock = Lock()

DEFAULT_SETTINGS: Dict[str, Any] = {
    "target_pc_ip": "",
    "target_pc_port": 8092,
    "wakeoncasa_url": "https://wake-on-casa.vercel.app",
    "browser_auto_tts": False,
    "quick_prompts": [
        {"id": "qp-status", "label": "Resumo do que fez", "prompt": "Me dê um resumo direto do que você acabou de fazer e se ficou alguma pendência."},
        {"id": "qp-test", "label": "Rodar testes", "prompt": "Execute os testes do projeto e verifique se há algum erro."},
        {"id": "qp-git", "label": "Git Status & Diff", "prompt": "Verifique o git status e me diga o que foi modificado até agora."},
        {"id": "qp-fix", "label": "Corrigir último erro", "prompt": "Analise e corrija o último erro apresentado."},
        {"id": "qp-continue", "label": "Pode prosseguir", "prompt": "Perfeito, pode prosseguir com a implementação."},
    ],
}


def ensure_settings_file() -> None:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if not os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_SETTINGS, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def get_settings() -> Dict[str, Any]:
    ensure_settings_file()
    with file_lock:
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {**DEFAULT_SETTINGS, **data}
        except Exception:
            return DEFAULT_SETTINGS.copy()


def update_settings(new_data: Dict[str, Any]) -> Dict[str, Any]:
    current = get_settings()
    updated = {**current, **new_data}
    ensure_settings_file()
    with file_lock:
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(updated, f, indent=2, ensure_ascii=False)
        except Exception:
            pass
    return updated
