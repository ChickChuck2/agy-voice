"""
service/windows_session.py - Gerenciamento de Sessão Windows (Auto-Login Status & Auto-Lock Pós-Boot).

Responsabilidades:
1. Consultar (somente leitura) o status do Auto-Login no Registro do Windows (`Winlogon\\AutoAdminLogon`),
   sem NUNCA ler ou expor `DefaultPassword`.
2. Detectar boot recente do sistema (`GetTickCount64`) e tempo de inatividade do usuário (`GetLastInputInfo`).
3. Executar bloqueio de tela seguro (`LockWorkStation`) automaticamente após boot remoto via Wake-on-LAN,
   com modos configuráveis (`smart` / `always` / `off`) e trava única por boot para não bloquear
   ao apenas reiniciar o serviço no meio do dia.
"""

import ctypes
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

try:
    import winreg
    HAS_WINREG = True
except ImportError:
    winreg = None  # type: ignore
    HAS_WINREG = False

try:
    from service.logger import dbg
except ImportError:
    from logger import dbg

ROOT_DIR = Path(__file__).resolve().parent.parent
AUTOLOCK_CONFIG_FILE = ROOT_DIR / "data" / "autolock_config.json"
VALID_AUTOLOCK_MODES = ("smart", "always", "off")

DEFAULT_AUTOLOCK_CONFIG: Dict[str, Any] = {
    "mode": "smart",
    "delay_sec": 8,
    "idle_threshold_sec": 5.0,
    "max_boot_uptime_sec": 240,
}

WINLOGON_REG_PATH = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("dwTime", ctypes.c_uint),
    ]


def get_system_uptime_sec() -> float:
    """Retorna o tempo de atividade do Windows em segundos via `GetTickCount64`."""
    if sys.platform != "win32":
        return 999999.0
    try:
        ms = ctypes.windll.kernel32.GetTickCount64()
        return max(0.0, float(ms) / 1000.0)
    except Exception:
        return 999999.0


def get_user_idle_sec() -> float:
    """Retorna há quantos segundos não há entrada física (mouse/teclado) no Windows."""
    if sys.platform != "win32":
        return 0.0
    try:
        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        now_ms = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        idle_ms = (now_ms - int(lii.dwTime)) & 0xFFFFFFFF
        return max(0.0, float(idle_ms) / 1000.0)
    except Exception:
        return 0.0


def lock_workstation() -> bool:
    """Bloqueia a estação de trabalho Windows (`Win + L`), mantendo a sessão viva em segundo plano."""
    if sys.platform != "win32":
        return False
    try:
        ok = bool(ctypes.windll.user32.LockWorkStation())
        dbg.info("SESSION", f"LockWorkStation() executado -> ok={ok}")
        return ok
    except Exception as exc:
        dbg.error("SESSION", f"Falha ao executar LockWorkStation(): {exc}")
        return False


def get_autologin_status() -> Dict[str, Any]:
    """
    Consulta somente-leitura do status do Auto-Login do Windows (`AutoAdminLogon`).
    NUNCA lê `DefaultPassword` ou secrets LSA.
    """
    current_user = os.environ.get("USERNAME", "")
    current_domain = os.environ.get("USERDOMAIN", "")
    result: Dict[str, Any] = {
        "enabled": False,
        "username": "",
        "domain": "",
        "current_user": current_user,
        "current_domain": current_domain,
    }
    if not HAS_WINREG or sys.platform != "win32":
        return result

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WINLOGON_REG_PATH, 0, winreg.KEY_READ) as key:
            def _read_str(name: str) -> str:
                try:
                    val, _ = winreg.QueryValueEx(key, name)
                    return str(val or "").strip()
                except FileNotFoundError:
                    return ""
                except Exception:
                    return ""

            auto_val = _read_str("AutoAdminLogon")
            default_user = _read_str("DefaultUserName")
            default_domain = _read_str("DefaultDomainName")

            result["enabled"] = auto_val == "1" and bool(default_user)
            result["username"] = default_user
            result["domain"] = default_domain
    except Exception as exc:
        dbg.debug("SESSION", f"Aviso ao ler Winlogon AutoAdminLogon: {exc}")

    return result


def get_auto_lock_config(config_file: Optional[Path] = None) -> Dict[str, Any]:
    """Lê a configuração persistida de Auto-Lock pós-boot (`smart` | `always` | `off`)."""
    target = config_file or AUTOLOCK_CONFIG_FILE
    cfg = dict(DEFAULT_AUTOLOCK_CONFIG)
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                mode = str(loaded.get("mode", cfg["mode"])).strip().lower()
                if mode in VALID_AUTOLOCK_MODES:
                    cfg["mode"] = mode
                if "delay_sec" in loaded:
                    cfg["delay_sec"] = max(1, min(60, int(loaded["delay_sec"])))
                if "idle_threshold_sec" in loaded:
                    cfg["idle_threshold_sec"] = max(1.0, float(loaded["idle_threshold_sec"]))
                if "max_boot_uptime_sec" in loaded:
                    cfg["max_boot_uptime_sec"] = max(30, int(loaded["max_boot_uptime_sec"]))
        except Exception as exc:
            dbg.warn("SESSION", f"Falha ao ler {target.name}; usando padrão: {exc}")
    return cfg


def set_auto_lock_mode(mode: str, config_file: Optional[Path] = None) -> Dict[str, Any]:
    """Atualiza e persiste o modo de Auto-Lock pós-boot (`smart` | `always` | `off`)."""
    clean_mode = (mode or "smart").strip().lower()
    if clean_mode not in VALID_AUTOLOCK_MODES:
        raise ValueError(f"Modo inválido '{mode}'. Use um de: {VALID_AUTOLOCK_MODES}")

    target = config_file or AUTOLOCK_CONFIG_FILE
    cfg = get_auto_lock_config(config_file=target)
    cfg["mode"] = clean_mode

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        dbg.info("SESSION", f"Modo Auto-Lock pós-boot alterado para: {clean_mode}")
    except Exception as exc:
        dbg.error("SESSION", f"Erro ao salvar {target}: {exc}")

    return cfg


def get_boot_marker_path(
    now_ts: Optional[float] = None,
    uptime_sec: Optional[float] = None,
    temp_dir: Optional[Path] = None,
) -> Path:
    """Retorna caminho determinístico único por boot (bucket de 120s para absorver jitter)."""
    now = time.time() if now_ts is None else float(now_ts)
    up = get_system_uptime_sec() if uptime_sec is None else float(uptime_sec)
    boot_epoch = max(0.0, now - up)
    boot_bucket = int(boot_epoch // 120)
    base_dir = temp_dir or Path(tempfile.gettempdir())
    return base_dir / f"agy_voice_boot_lock_{boot_bucket}.flag"


def run_boot_auto_lock_if_needed(
    sleep_fn: Callable[[float], None] = time.sleep,
    uptime_fn: Optional[Callable[[], float]] = None,
    idle_fn: Optional[Callable[[], float]] = None,
    lock_fn: Optional[Callable[[], bool]] = None,
    config_override: Optional[Dict[str, Any]] = None,
    marker_path_override: Optional[Path] = None,
) -> str:
    """
    Executa o bloqueio automático da tela após boot recente do Windows (ex: Wake-on-LAN + Auto-Login).
    Garante execução única por boot via marcador em %TEMP%.
    Retorna código de resultado:
      'disabled' | 'not_fresh_boot' | 'already_handled' | 'skipped_active_user' | 'locked' | 'lock_failed'
    """
    cfg = dict(config_override) if config_override is not None else get_auto_lock_config()
    mode = str(cfg.get("mode", "smart")).strip().lower()
    if mode == "off" or mode not in VALID_AUTOLOCK_MODES:
        return "disabled"

    get_up = uptime_fn or get_system_uptime_sec
    get_idle = idle_fn or get_user_idle_sec
    do_lock = lock_fn or lock_workstation

    uptime = float(get_up())
    max_uptime = float(cfg.get("max_boot_uptime_sec", 240))
    if uptime > max_uptime:
        dbg.debug("SESSION", f"Boot antigo (uptime={uptime:.0f}s > {max_uptime:.0f}s); Auto-Lock ignorado.")
        return "not_fresh_boot"

    marker_path = marker_path_override or get_boot_marker_path(uptime_sec=uptime)
    if marker_path.exists():
        dbg.debug("SESSION", f"Boot já tratado anteriormente ({marker_path.name}); Auto-Lock não repetido.")
        return "already_handled"

    delay_sec = float(cfg.get("delay_sec", 8))
    dbg.info(
        "SESSION",
        f"Boot recente detectado (uptime={uptime:.1f}s, modo={mode}). Aguardando {delay_sec:.0f}s antes de verificar Auto-Lock...",
    )
    if delay_sec > 0:
        sleep_fn(delay_sec)

    try:
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text(f"handled_at={int(time.time())};mode={mode}\n", encoding="utf-8")
    except Exception as exc:
        dbg.warn("SESSION", f"Não foi possível gravar marcador de boot ({marker_path}): {exc}")

    if mode == "smart":
        idle = float(get_idle())
        idle_thresh = float(cfg.get("idle_threshold_sec", 5.0))
        if idle < idle_thresh:
            dbg.info(
                "SESSION",
                f"Atividade física detectada no PC (idle={idle:.1f}s < {idle_thresh:.1f}s); mantendo tela desbloqueada.",
            )
            return "skipped_active_user"

    ok = bool(do_lock())
    if ok:
        dbg.info("SESSION", "Tela do Windows bloqueada com segurança após Auto-Login no boot!")
        return "locked"

    dbg.warn("SESSION", "LockWorkStation retornou False ao tentar bloquear após o boot.")
    return "lock_failed"
