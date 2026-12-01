"""
service/setup_autologin.py - Assistente Seguro de Auto-Login Windows (Sysinternals Autologon) + Auto-Lock.

Por segurança, NUNCA grava a senha do Windows em arquivo texto nem envia pela rede.
Baixa e abre o utilitário oficial Microsoft Sysinternals `Autologon64.exe`, que armazena a senha
criptografada no cofre LSA Secret do próprio Windows (`Winlogon\\AutoAdminLogon`).
"""

import argparse
import ctypes
import io
import os
import sys
import urllib.request
import zipfile
from pathlib import Path
from typing import Optional

SERVICE_DIR = Path(__file__).resolve().parent
ROOT_DIR = SERVICE_DIR.parent
for p in (str(SERVICE_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import windows_session

SYSINTERNALS_AUTOLOGON_URL = "https://download.sysinternals.com/files/AutoLogon.zip"
TOOLS_DIR = ROOT_DIR / "tools" / "autologon"


def ensure_sysinternals_autologon() -> Optional[Path]:
    """Garante que `Autologon64.exe` (ou `Autologon.exe`) oficial esteja baixado em `tools/autologon`."""
    exe64 = TOOLS_DIR / "Autologon64.exe"
    exe32 = TOOLS_DIR / "Autologon.exe"
    if exe64.exists():
        return exe64
    if exe32.exists():
        return exe32

    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    print(f"Baixando Microsoft Sysinternals Autologon oficial de {SYSINTERNALS_AUTOLOGON_URL}...")
    try:
        req = urllib.request.Request(
            SYSINTERNALS_AUTOLOGON_URL,
            headers={"User-Agent": "AGY-Voice/2.0"},
        )
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            zip_bytes = resp.read()

        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            allowed = {"Autologon64.exe", "Autologon.exe", "Eula.txt"}
            for name in zf.namelist():
                base = Path(name).name
                if base in allowed:
                    target = TOOLS_DIR / base
                    with zf.open(name) as src:
                        target.write_bytes(src.read())

        if exe64.exists():
            return exe64
        if exe32.exists():
            return exe32
        print("ERRO: Executável não encontrado dentro do pacote AutoLogon.zip.")
        return None
    except Exception as exc:
        print(f"ERRO ao baixar Microsoft Sysinternals Autologon: {exc}")
        return None


def launch_autologon_elevated(exe_path: Path) -> bool:
    """Abre o utilitário oficial Sysinternals Autologon com elevação UAC para gravar via LSA Secret."""
    if sys.platform != "win32":
        print("Disponível apenas no Windows.")
        return False
    try:
        ret = ctypes.windll.shell32.ShellExecuteW(
            None,
            "runas",
            str(exe_path),
            "",
            str(exe_path.parent),
            1,
        )
        return int(ret) > 32
    except Exception as exc:
        print(f"Erro ao abrir {exe_path.name} como Administrador: {exc}")
        return False


def print_header() -> None:
    al_status = windows_session.get_autologin_status()
    alock_cfg = windows_session.get_auto_lock_config()
    enabled_txt = "ATIVADO" if al_status["enabled"] else "DESATIVADO"
    user_label = f"{al_status['current_domain']}\\{al_status['current_user']}".strip("\\")
    mode = alock_cfg["mode"]
    mode_labels = {
        "smart": "smart (Só trava no boot se ninguém mexer no PC)",
        "always": "always (Sempre trava a tela ao ligar o PC)",
        "off": "off (Desligado - mantém desbloqueado)",
    }

    print("\n============================================================")
    print("  AGY-VOICE • Configurador de Auto-Login + Auto-Lock Seguro")
    print("============================================================")
    print(f"  Conta Windows Atual : {user_label}")
    print(f"  Auto-Login Registro : {enabled_txt}" + (f" ({al_status['domain']}\\{al_status['username']})" if al_status["username"] else ""))
    print(f"  Auto-Lock Pós-Boot  : {mode_labels.get(mode, mode)}")
    print("------------------------------------------------------------")


def main() -> int:
    parser = argparse.ArgumentParser(description="Assistente de Auto-Login Oficial + Auto-Lock AGY-Voice")
    parser.add_argument("--open-gui", action="store_true", help="Abre diretamente o Microsoft Sysinternals Autologon")
    args = parser.parse_args()

    if args.open_gui:
        exe = ensure_sysinternals_autologon()
        if not exe:
            return 1
        ok = launch_autologon_elevated(exe)
        return 0 if ok else 1

    while True:
        print_header()
        print("  [1] Configurar Auto-Login Oficial da Microsoft (Sysinternals Autologon)")
        print("      -> Digite sua SENHA REAL da conta Windows (não o PIN) e clique em Enable.")
        print("      -> A senha fica criptografada no cofre LSA Secret do próprio Windows.")
        print("  [2] Alterar modo do Auto-Lock Pós-Boot (smart / always / off)")
        print("  [3] Testar bloqueio de tela agora (Win + L)")
        print("  [0] Sair")
        print()

        try:
            choice = input("Escolha uma opção: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0

        if choice == "1":
            exe = ensure_sysinternals_autologon()
            if exe:
                print("\nAbrindo janela oficial Microsoft Sysinternals Autologon...")
                print("DICA: Informe o usuário mostrado acima e sua senha real da conta Microsoft/Windows.")
                launch_autologon_elevated(exe)
                input("\nPressione ENTER após concluir no aplicativo da Microsoft para atualizar o status...")
        elif choice == "2":
            print("\nEscolha o comportamento após o PC ligar (Wake-on-LAN / Boot):")
            print("  1) smart  - Trava a tela automaticamente se você não mexer no PC (Recomendado)")
            print("  2) always - Sempre trava a tela logo após o login no boot")
            print("  3) off    - Nunca trava automaticamente")
            sub = input("Opção [1/2/3]: ").strip().lower()
            mapping = {"1": "smart", "smart": "smart", "2": "always", "always": "always", "3": "off", "off": "off"}
            new_mode = mapping.get(sub)
            if new_mode:
                windows_session.set_auto_lock_mode(new_mode)
                print(f"\nModo Auto-Lock atualizado para '{new_mode}'.")
            else:
                print("\nOpção inválida.")
        elif choice == "3":
            print("\nBloqueando a tela agora (sua sessão continuará ativa)...")
            windows_session.lock_workstation()
        elif choice == "0":
            return 0
        else:
            print("\nOpção inválida.")


if __name__ == "__main__":
    sys.exit(main())
