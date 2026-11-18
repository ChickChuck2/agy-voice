"""
backend/firebase_service.py - Ponte em Tempo Real via Google Cloud Firestore REST API.

Segue exatamente o padrão arquitetural do WakeOnCasa (zero dependências externas,
usando `urllib.request` nativo do Python para funcionar em < 50ms tanto na Vercel
Serverless quanto no container Docker do CasaOS e no Serviço Local do Windows).

Coleções utilizadas no projeto Firestore (`testproject-49566`):
- `agyvoice_state/pc_main`: Estado ao vivo do PC Windows + Antigravity IDE + Histórico recente do chat.
- `agyvoice_commands/{cmd_id}`: Fila de comandos remotos enviados pela GUI Web (Vercel ou CasaOS)
  para o Serviço Local executar no PC (`send_prompt`, `read_latest_pc`, `confirm_read_yes`,
  `confirm_read_no`, `stop_speaking_pc`, `toggle_pc_mic`, `toggle_auto_read_pc`).
"""

from datetime import datetime, timezone
import json
import logging
import os
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, List, Optional

logger = logging.getLogger("agyvoice.firebase")

PROJECT_ID = os.getenv("FIREBASE_PROJECT_ID", "testproject-49566")
FIRESTORE_BASE = f"https://firestore.googleapis.com/v1/projects/{PROJECT_ID}/databases/(default)/documents"

# Se o último heartbeat do serviço no PC tiver mais de 40 segundos, consideramos o serviço offline
PC_ONLINE_TTL_SEC = 40.0

_woc_status_cache: Dict[str, Any] = {"ts": 0.0, "pc_online": False, "hostname": ""}


def check_pc_online_via_wakeoncasa() -> tuple[bool, str]:
    """
    Verifica se a máquina física (PC Quarto / 192.168.1.2) está online na rede local
    consultando o status em tempo real publicado pelo WakeOnCasa no Firestore.
    Possui cache em memória de 5 segundos para não consumir quota desnecessária.
    """
    now = time.time()
    if now - float(_woc_status_cache["ts"]) < 5.0:
        return bool(_woc_status_cache["pc_online"]), str(_woc_status_cache["hostname"])

    try:
        doc = _firestore_request("GET", "wakeoncasa_statuses/config", timeout=2.5)
        if doc and "fields" in doc:
            stat_str = doc["fields"].get("statuses_json", {}).get("stringValue", "{}")
            statuses = json.loads(stat_str)
            for dev_id, st in statuses.items():
                if isinstance(st, dict) and st.get("online"):
                    ip = st.get("resolved_ip", "")
                    if ip == "192.168.1.2" or dev_id == "dev-af1f46e3":
                        _woc_status_cache["ts"] = now
                        _woc_status_cache["pc_online"] = True
                        _woc_status_cache["hostname"] = "PC Quarto"
                        return True, "PC Quarto"
    except Exception:
        pass

    _woc_status_cache["ts"] = now
    _woc_status_cache["pc_online"] = False
    return False, ""


def is_firebase_enabled() -> bool:
    return bool(PROJECT_ID)


def _to_firestore_val(val: Any) -> Dict[str, Any]:
    """Converte um valor Python nativo para o formato tipado da REST API do Firestore."""
    if val is None:
        return {"nullValue": None}
    if isinstance(val, bool):
        return {"booleanValue": val}
    if isinstance(val, int):
        return {"integerValue": str(val)}
    if isinstance(val, float):
        return {"doubleValue": val}
    if isinstance(val, str):
        return {"stringValue": val}
    if isinstance(val, dict):
        return {"mapValue": {"fields": {str(k): _to_firestore_val(v) for k, v in val.items()}}}
    if isinstance(val, list):
        return {"arrayValue": {"values": [_to_firestore_val(x) for x in val]}}
    return {"stringValue": str(val)}


def _from_firestore_val(v: Dict[str, Any]) -> Any:
    """Converte um campo tipado da REST API do Firestore de volta para Python nativo."""
    if "stringValue" in v:
        return v["stringValue"]
    if "booleanValue" in v:
        return bool(v["booleanValue"])
    if "integerValue" in v:
        return int(v["integerValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "nullValue" in v:
        return None
    if "mapValue" in v:
        fields = v["mapValue"].get("fields", {})
        return {k: _from_firestore_val(fv) for k, fv in fields.items()}
    if "arrayValue" in v:
        vals = v["arrayValue"].get("values", [])
        return [_from_firestore_val(iv) for iv in vals]
    return None


def _firestore_request(method: str, path: str, data: Optional[Dict[str, Any]] = None, timeout: float = 5.0) -> Any:
    url = f"{FIRESTORE_BASE}/{path.lstrip('/')}"
    body = None
    headers = {"Accept": "application/json"}
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            parsed_json = json.loads(raw) if raw else {}
            if isinstance(parsed_json, dict):
                server_date = resp.headers.get("Date")
                if server_date:
                    parsed_json["_server_date"] = server_date
            return parsed_json
    except urllib.error.HTTPError as e:
        if e.code == 404 and method == "GET":
            return None
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="ignore")[:240]
        except Exception:
            pass
        logger.warning(f"Firestore HTTP {e.code} em {method} {path}: {err_body}")
        return None
    except Exception as e:
        logger.warning(f"Erro na requisição Firestore ({method} {path}): {e}")
        return None


def publish_pc_state(state_payload: Dict[str, Any]) -> bool:
    """
    Chamado pelo Serviço Local do PC (`service/remote_sync.py`) para publicar o estado
    do computador, da IDE Antigravity e as mensagens recentes da conversa ativa.
    """
    payload_copy = dict(state_payload)
    payload_copy["last_heartbeat"] = time.time()
    fields = {str(k): _to_firestore_val(v) for k, v in payload_copy.items()}
    res = _firestore_request("PATCH", "agyvoice_state/pc_main", {"fields": fields}, timeout=4.5)
    return res is not None


def _parse_firestore_iso(iso_str: str) -> Optional[float]:
    """Converte o `updateTime` / `createTime` atômico do Google Firestore para epoch."""
    if not iso_str:
        return None
    try:
        clean = iso_str.replace("Z", "+00:00")
        return datetime.fromisoformat(clean).timestamp()
    except Exception:
        return None


def _parse_http_date(date_str: str) -> Optional[float]:
    if not date_str:
        return None
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(date_str).timestamp()
    except Exception:
        return None


def fetch_pc_state() -> Dict[str, Any]:
    """
    Lê o estado atual do PC e da IDE Antigravity a partir do Firestore (`agyvoice_state/pc_main`).
    Usa o `updateTime` atômico do próprio servidor Google Firestore comparado ao header `Date`
    do Google (zero problemas de fuso horário ou relógio atrasado entre PC Windows e Vercel!).
    """
    doc = _firestore_request("GET", "agyvoice_state/pc_main", timeout=4.5)
    if not doc or "fields" not in doc:
        return {
            "pc_online": False,
            "service_online": False,
            "ide_connected": False,
            "active_project": "",
            "conversation_id": "",
            "assistant_state": "OFFLINE",
            "agent_busy": False,
            "mic_muted": False,
            "auto_read_pc": False,
            "hostname": "Desconhecido",
            "local_ip": "",
            "last_heartbeat": 0,
            "seconds_since_heartbeat": None,
            "recent_messages": [],
        }

    parsed = {k: _from_firestore_val(v) for k, v in doc["fields"].items()}

    # Usa o relógio atômico do Google Firestore (updateTime vs Date header) para eliminar 100% clock skew
    doc_update_ts = _parse_firestore_iso(doc.get("updateTime", ""))
    google_now_ts = _parse_http_date(doc.get("_server_date", "")) or time.time()

    if doc_update_ts is not None:
        age = max(0.0, google_now_ts - doc_update_ts)
    else:
        last_hb = float(parsed.get("last_heartbeat") or 0.0)
        age = max(0.0, abs(time.time() - last_hb)) if last_hb > 0 else 999999.0

    is_service_online = age <= PC_ONLINE_TTL_SEC and bool(parsed.get("service_online", True)) and bool(parsed.get("pc_online", True))
    woc_pc_online, woc_hostname = check_pc_online_via_wakeoncasa()
    is_pc_online = is_service_online or woc_pc_online

    parsed["pc_online"] = is_pc_online
    parsed["service_online"] = is_service_online
    parsed["seconds_since_heartbeat"] = round(age, 1)

    if not is_service_online:
        parsed["assistant_state"] = "OFFLINE"
        parsed["ide_connected"] = False

    if is_pc_online and parsed.get("hostname") in (None, "", "Desconhecido") and woc_hostname:
        parsed["hostname"] = woc_hostname

    return parsed


def push_wakeoncasa_request(
    action: str,
    mac: str = "D8:5E:D3:F5:75:13",
    ip: str = "192.168.1.2",
    device_name: str = "PC Quarto",
) -> bool:
    """
    Envia uma requisição direta para a coleção `wakeoncasa_requests` do Firestore,
    que é monitorada 24/7 pelo container WakeOnCasa no CasaOS.
    """
    url = f"{FIRESTORE_BASE}/wakeoncasa_requests"
    payload = {
        "fields": {
            "action": {"stringValue": action},
            "mac": {"stringValue": mac},
            "ip": {"stringValue": ip},
            "device_name": {"stringValue": device_name},
            "status": {"stringValue": "pending"},
            "timestamp": {"integerValue": str(int(time.time()))},
            "source": {"stringValue": "AGY-Voice Cloud"},
        }
    }
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            return resp.status in (200, 201)
    except Exception as e:
        logger.warning(f"Erro ao enviar requisição para wakeoncasa_requests: {e}")
        return False


def push_remote_command(
    action: str,
    text: str = "",
    source: str = "web_gui",
    extra: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Enfileira um comando remoto no Firestore (`agyvoice_commands/{cmd_id}`) para que
    o Serviço Local do Windows execute imediatamente.
    """
    cmd_id = f"cmd_{ int(time.time() * 1000) }_{uuid.uuid4().hex[:6]}"
    payload: Dict[str, Any] = {
        "id": cmd_id,
        "action": action,
        "text": text,
        "source": source,
        "status": "pending",
        "created_at": int(time.time()),
    }
    if extra:
        payload.update(extra)

    doc_fields = {k: _to_firestore_val(v) for k, v in payload.items()}
    res = _firestore_request("PATCH", f"agyvoice_commands/{cmd_id}", {"fields": doc_fields}, timeout=5.0)
    if res:
        return payload
    return None


def publish_projects_catalog(catalog_payload: Dict[str, Any]) -> bool:
    r"""
    Publica o catálogo completo de B:\Repos + Conversas no documento `agyvoice_state/projects_catalog`.
    Chamado APENAS quando o hash do catálogo muda (economia de cota!).
    """
    payload_copy = dict(catalog_payload)
    payload_copy["last_updated"] = time.time()
    fields = {str(k): _to_firestore_val(v) for k, v in payload_copy.items()}
    res = _firestore_request("PATCH", "agyvoice_state/projects_catalog", {"fields": fields}, timeout=6.0)
    return res is not None


def fetch_projects_catalog() -> Optional[Dict[str, Any]]:
    r"""
    Lê o catálogo de B:\Repos e conversas armazenado no Firestore.
    """
    doc = _firestore_request("GET", "agyvoice_state/projects_catalog", timeout=5.0)
    if not doc or "fields" not in doc:
        return None
    return {k: _from_firestore_val(v) for k, v in doc["fields"].items()}


def poll_pending_commands(max_age_sec: int = 180) -> List[Dict[str, Any]]:
    """
    Chamado pelo Serviço Local do PC para buscar comandos pendentes em `agyvoice_commands`.
    Usa o `createTime` atômico do Firestore para não sofrer com diferença de relógio entre PC e Vercel.
    """
    res = _firestore_request("GET", "agyvoice_commands", timeout=4.5)
    if not res or "documents" not in res:
        return []

    google_now_ts = _parse_http_date(res.get("_server_date", "")) or time.time()
    pending: List[Dict[str, Any]] = []
    for doc in res["documents"]:
        doc_name = doc.get("name", "").split("/")[-1]
        fields = doc.get("fields", {})
        cmd = {k: _from_firestore_val(v) for k, v in fields.items()}
        cmd["_doc_id"] = doc_name

        doc_create_ts = _parse_firestore_iso(doc.get("createTime", "")) or float(cmd.get("created_at") or 0)
        age = max(0.0, google_now_ts - doc_create_ts) if doc_create_ts > 0 else 0.0
        status = cmd.get("status", "pending")
        if status == "pending" and age <= max_age_sec:
            pending.append(cmd)
        elif age > max_age_sec:
            # Limpa comandos antigos expirados automaticamente
            delete_command(doc_name)

    pending.sort(key=lambda x: int(x.get("created_at") or 0))
    return pending


def delete_command(doc_id: str) -> None:
    """Remove um comando já processado da coleção `agyvoice_commands`."""
    _firestore_request("DELETE", f"agyvoice_commands/{doc_id}", timeout=4.0)
