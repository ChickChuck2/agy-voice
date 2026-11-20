"""
service/workspace_manager.py - Gerenciador em Tempo Real de Projetos (`B:\\Repos`) e Conversas do Antigravity.

Responsabilidades:
1. Escanear `B:\\Repos` em tempo real, identificando categorias (`Pessoal`, `Trabalho`, `Estudos`, `Lazer`, `Raiz`)
   e todos os repositórios/projetos dentro delas.
2. Consultar o banco SQLite local do Antigravity (`~/.gemini/antigravity/conversation_summaries.db`) em modo
   somente-leitura (`mode=ro`) para listar todos os chats existentes e vinculá-los aos projetos de `B:\\Repos`
   (tanto pelo caminho completo quanto pelo nome da pasta, preservando o vínculo mesmo após reorganização de pastas).
3. Ler o artefato `implementation_plan.md` da conversa ativa quando o modo `/plan` estiver em uso, permitindo
   visualizar e aprovar planos diretamente pela GUI Web (`agy-voice.vercel.app` ou CasaOS).
4. Gerar hashes SHA-1 compactos do catálogo para que o `remote_sync.py` só envie dados ao Firebase Firestore
   quando houver alteração real (protegendo rigorosamente a cota de leituras/escritas da API).
"""

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse

# Garante importação tanto quando chamado como service.workspace_manager quanto internamente
SERVICE_DIR = Path(__file__).resolve().parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

try:
    from service.logger import dbg
except ImportError:
    from logger import dbg

# Categorias conhecidas em B:\Repos que agrupam sub-repositórios
KNOWN_CATEGORY_DIRS = {"pessoal", "trabalho", "estudos", "lazer"}


class AntigravityWorkspaceManager:
    """Descobre projetos em `B:\\Repos`, cruza com conversas do Antigravity e lê planos `/plan`."""

    def __init__(
        self,
        repos_root: str = r"B:\Repos",
        antigravity_root: Optional[Path] = None,
    ) -> None:
        self.repos_root = Path(repos_root)
        self.antigravity_root = antigravity_root or (Path.home() / ".gemini" / "antigravity")
        self.db_path = self.antigravity_root / "conversation_summaries.db"
        self.brain_root = self.antigravity_root / "brain"

        self._cached_catalog: Optional[Dict[str, Any]] = None
        self._cached_catalog_hash: str = ""
        self._last_scan_time: float = 0.0

    def _is_Category_folder(self, folder: Path) -> bool:
        """Verifica se uma pasta de 1º nível em B:\\Repos é uma pasta organizadora de categorias."""
        if folder.name.lower() in KNOWN_CATEGORY_DIRS:
            return True
        # Se não tem .git nem arquivos de código na raiz e possui subpastas com .git
        if (folder / ".git").exists():
            return False
        return False

    def scan_repos_directory(self) -> List[Dict[str, Any]]:
        """
        Varre `B:\\Repos` e retorna a lista estruturada de todos os projetos disponíveis.
        """
        if not self.repos_root.exists():
            dbg.warn("CHAT", f"Diretório de repositórios {self.repos_root} não encontrado.")
            return []

        projects: List[Dict[str, Any]] = []
        try:
            for item in sorted(self.repos_root.iterdir(), key=lambda p: p.name.lower()):
                if not item.is_dir() or item.name.startswith("."):
                    continue

                if self._is_Category_folder(item):
                    category_name = item.name
                    try:
                        for sub in sorted(item.iterdir(), key=lambda p: p.name.lower()):
                            if not sub.is_dir() or sub.name.startswith("."):
                                continue
                            projects.append(self._build_project_entry(sub, category=category_name))
                    except Exception as sub_exc:
                        dbg.warn("CHAT", f"Erro ao listar categoria {item}: {sub_exc}")
                else:
                    projects.append(self._build_project_entry(item, category="Raiz (B:\\Repos)"))
        except Exception as exc:
            dbg.error("CHAT", f"Erro ao escanear {self.repos_root}: {exc}")

        return projects

    def _build_project_entry(self, folder: Path, category: str) -> Dict[str, Any]:
        full_path = str(folder.resolve())
        norm_key = full_path.replace("\\", "/").lower().rstrip("/")
        has_git = (folder / ".git").exists()
        try:
            mtime = int(folder.stat().st_mtime)
        except Exception:
            mtime = 0

        slug = hashlib.md5(norm_key.encode("utf-8")).hexdigest()[:10]
        return {
            "id": f"proj_{slug}",
            "name": folder.name,
            "category": category,
            "path": full_path,
            "norm_path": norm_key,
            "has_git": has_git,
            "last_modified": mtime,
            "antigravity_project_id": "",
            "conversations": [],
        }

    def fetch_antigravity_conversations(self, limit: int = 120) -> List[Dict[str, Any]]:
        """
        Lê as conversas principais (`parent_conversation_id = ''`) do banco SQLite
        `conversation_summaries.db` do Antigravity em modo somente-leitura (`mode=ro`).
        """
        if not self.db_path.exists():
            return []

        conversations: List[Dict[str, Any]] = []
        conn: Optional[sqlite3.Connection] = None
        try:
            uri = f"file:{self.db_path.as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            cur = conn.cursor()
            rows = cur.execute(
                """
                SELECT
                    conversation_id,
                    title,
                    preview,
                    step_count,
                    last_modified_time,
                    workspace_uris,
                    project_id,
                    status
                FROM conversation_summaries
                WHERE parent_conversation_id = '' AND killed = 0
                ORDER BY last_modified_time DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

            for row in rows:
                cid, title, preview, steps, last_mod, raw_uris, proj_id, status = row
                clean_title = (title or preview or "Conversa sem título").strip()
                # Decodifica workspace_uris JSON
                decoded_paths: List[str] = []
                if raw_uris:
                    try:
                        uri_list = json.loads(raw_uris)
                        if isinstance(uri_list, list):
                            for u in uri_list:
                                unquoted = urllib.parse.unquote(str(u))
                                if unquoted.startswith("file:///"):
                                    unquoted = unquoted[len("file:///"):]
                                decoded_paths.append(unquoted.replace("\\", "/").rstrip("/"))
                    except Exception:
                        pass

                conversations.append({
                    "conversation_id": str(cid),
                    "title": clean_title[:90],
                    "step_count": int(steps or 0),
                    "last_modified_time": str(last_mod or ""),
                    "workspace_paths": decoded_paths,
                    "project_id": str(proj_id or ""),
                    "is_busy": "IDLE" not in str(status or "IDLE").upper(),
                })
        except Exception as exc:
            dbg.warn("CHAT", f"Aviso ao consultar conversation_summaries.db: {exc}")
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass

        return conversations

    def build_projects_and_chats_catalog(self, force_refresh: bool = False) -> Tuple[Dict[str, Any], str, bool]:
        """
        Monta o catálogo unificado de Projetos (`B:\\Repos`) + Conversas do Antigravity.
        Retorna `(catalog_dict, catalog_hash, changed_since_last_call)`.
        Usa cache de 12s para não tocar no disco desnecessariamente.
        """
        now = time.perf_counter()
        if not force_refresh and self._cached_catalog is not None and (now - self._last_scan_time) < 12.0:
            return self._cached_catalog, self._cached_catalog_hash, False

        self._last_scan_time = now
        projects = self.scan_repos_directory()
        conversations = self.fetch_antigravity_conversations(limit=100)

        # Índices rápidos para cruzar conversas com as pastas de B:\Repos
        by_norm_path: Dict[str, Dict[str, Any]] = {}
        by_folder_name: Dict[str, List[Dict[str, Any]]] = {}

        for p in projects:
            by_norm_path[p["norm_path"]] = p
            fname_lower = p["name"].lower()
            by_folder_name.setdefault(fname_lower, []).append(p)

        unmatched_conversations: List[Dict[str, Any]] = []

        for conv in conversations:
            matched_proj: Optional[Dict[str, Any]] = None
            for wpath in conv.get("workspace_paths", []):
                w_norm = wpath.lower().rstrip("/")
                if w_norm in by_norm_path:
                    matched_proj = by_norm_path[w_norm]
                    break
                # Fallback pelo nome da pasta do repositório (caso a pasta tenha sido movida para Pessoal/Trabalho/etc.)
                w_basename = w_norm.split("/")[-1] if "/" in w_norm else w_norm
                if w_basename in by_folder_name:
                    matched_proj = by_folder_name[w_basename][0]
                    break

            conv_summary = {
                "conversation_id": conv["conversation_id"],
                "title": conv["title"],
                "step_count": conv["step_count"],
                "last_modified_time": conv["last_modified_time"],
                "project_id": conv["project_id"],
                "is_busy": conv["is_busy"],
            }

            if matched_proj is not None:
                if conv["project_id"] and not matched_proj["antigravity_project_id"]:
                    matched_proj["antigravity_project_id"] = conv["project_id"]
                if len(matched_proj["conversations"]) < 12:
                    matched_proj["conversations"].append(conv_summary)
            else:
                if len(unmatched_conversations) < 25:
                    unmatched_conversations.append(conv_summary)

        # Remove campo interno norm_path antes de serializar
        clean_projects = []
        for p in projects:
            clean_projects.append({
                "id": p["id"],
                "name": p["name"],
                "category": p["category"],
                "path": p["path"],
                "has_git": p["has_git"],
                "antigravity_project_id": p["antigravity_project_id"],
                "chat_count": len(p["conversations"]),
                "conversations": p["conversations"],
            })

        # Calcula hash determinístico (sem depender de timestamps voláteis) para economia de API
        hash_basis = json.dumps(
            {
                "projects": [
                    (
                        p["path"],
                        p["antigravity_project_id"],
                        [(c["conversation_id"], c["step_count"], c["title"]) for c in p["conversations"]],
                    )
                    for p in clean_projects
                ],
                "general": [(c["conversation_id"], c["step_count"], c["title"]) for c in unmatched_conversations],
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        new_hash = hashlib.sha1(hash_basis.encode("utf-8")).hexdigest()[:16]
        changed = new_hash != self._cached_catalog_hash

        catalog = {
            "repos_root": str(self.repos_root),
            "total_projects": len(clean_projects),
            "catalog_hash": new_hash,
            "projects": clean_projects,
            "general_conversations": unmatched_conversations,
        }

        self._cached_catalog = catalog
        self._cached_catalog_hash = new_hash
        return catalog, new_hash, changed

    def find_project_by_name_or_path(self, query: str) -> Optional[Dict[str, Any]]:
        """Busca um projeto em `B:\\Repos` pelo nome (voz ou texto) ou pelo caminho exato."""
        if not query:
            return None
        catalog, _, _ = self.build_projects_and_chats_catalog(force_refresh=False)
        q_clean = query.strip().lower()

        # 1. Match exato de caminho ou nome
        for p in catalog.get("projects", []):
            if p["path"].lower() == q_clean or p["name"].lower() == q_clean or p["id"].lower() == q_clean:
                return p

        # 2. Match parcial no nome do projeto
        for p in catalog.get("projects", []):
            if q_clean in p["name"].lower() or p["name"].lower() in q_clean:
                return p

        return None

    def get_active_plan_artifact(self, conv_id: str) -> Optional[Dict[str, Any]]:
        """
        Verifica se a conversa ativa possui um `implementation_plan.md` no diretório `brain/<conv_id>`
        para exibição e aprovação remota do `/plan` na GUI Web!
        """
        if not conv_id:
            return None
        plan_path = self.brain_root / conv_id / "implementation_plan.md"
        if not plan_path.exists():
            return None
        try:
            stat = plan_path.stat()
            # Planos com mais de 2 horas já foram concluídos e não devem poluir a tela
            import time
            if (time.time() - stat.st_mtime) > 7200:
                return None
            content = plan_path.read_text(encoding="utf-8", errors="replace").strip()
            if not content:
                return None
            return {
                "conversation_id": conv_id,
                "updated_at": int(stat.st_mtime),
                "content": content[:6000],
            }
        except Exception as exc:
            dbg.trace("CHAT", f"Aviso ao ler implementation_plan.md de {conv_id}: {exc}")
            return None
