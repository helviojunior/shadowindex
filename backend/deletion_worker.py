"""
Deletion Worker — exclusão ASSÍNCRONA de repositórios Git e Servers.

O operador marca o objeto para exclusão (``deletion_state='pending'``) e este
worker executa, em background, a exclusão pesada (pode demorar pelo volume de
dados em disco) na ordem pedida:

    1) Índice OpenSearch do objeto (idx_<guid>_repo / idx_<guid>_server)
    2) Arquivos e dados em disco  -> MOVIDOS para a área *_deleted (backup) + JSON
    3) Hard-delete das linhas no banco

Em falha, marca ``deletion_state='failed'`` com ``deletion_error`` e segue para o
próximo (o operador pode reenfileirar). Cada passo é idempotente, então um retry
após queda no meio do caminho é seguro.
"""
import asyncio
import json
import logging
import os
import re
import shutil
import traceback
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select, delete, update, or_, and_

logger = logging.getLogger(__name__)

_worker: Optional["DeletionWorker"] = None

POLL_INTERVAL = 10  # segundos entre varreduras quando não há nada a excluir


def _json_default(o):
    if isinstance(o, datetime):
        return o.isoformat()
    return str(o)


class DeletionWorker:
    def __init__(self):
        self.running = False
        self._task: Optional[asyncio.Task] = None

    async def start(self):
        if self.running:
            return
        self.running = True
        self._task = asyncio.create_task(self._run_loop())
        logger.info("Deletion worker started")

    async def stop(self):
        self.running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Deletion worker stopped")

    async def _run_loop(self):
        from database import AsyncSessionLocal, GitRepo, Server

        # Reset de estados 'running' órfãos (worker caiu no meio) -> 'pending'.
        try:
            async with AsyncSessionLocal() as db:
                for Model in (GitRepo, Server):
                    r = await db.execute(
                        update(Model).where(Model.deletion_state == "running").values(deletion_state="pending")
                    )
                    if r.rowcount:
                        logger.info(f"[deletion] reset {r.rowcount} stale running {Model.__tablename__}")
                await db.commit()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[deletion] startup reset failed: {e}")

        while self.running:
            did_work = False
            try:
                did_work = await self._process_one_repo()
                did_work = (await self._process_one_server()) or did_work
            except Exception as e:  # noqa: BLE001
                logger.error(f"[deletion] loop error: {e}\n{traceback.format_exc()}")
            # Se fez algo, volta logo (pode haver fila); senão, espera.
            await asyncio.sleep(0.5 if did_work else POLL_INTERVAL)

    # ------------------------------------------------------------------ repos
    async def _process_one_repo(self) -> bool:
        from database import AsyncSessionLocal, GitRepo

        async with AsyncSessionLocal() as db:
            repo = (await db.execute(
                select(GitRepo).where(GitRepo.deletion_state == "pending").limit(1)
            )).scalar_one_or_none()
            if not repo:
                return False
            guid, rid, full_name = repo.guid, repo.id, repo.full_name
            payload = {
                "id": rid, "guid": guid, "full_name": full_name,
                "html_url": repo.html_url, "clone_url": repo.clone_url,
                "language": repo.language, "stars": repo.stars,
                "clone_size_bytes": repo.clone_size_bytes,
                "files_count": repo.files_count, "leaks_count": repo.leaks_count,
                "cloned_at": repo.cloned_at, "created_at": repo.created_at,
                "deleted_at": datetime.now(timezone.utc).isoformat(),
            }
            repo.deletion_state = "running"
            await db.commit()

        logger.info(f"[deletion] repo {full_name} ({guid}) -> excluindo")
        try:
            # 1) Índice OpenSearch do repo.
            await self._delete_repo_index(guid)
            # 2) Clone em disco -> backup.
            await self._backup_repo_disk(guid, full_name, payload)
            # 3) Hard-delete no banco.
            await self._hard_delete_repo(rid, guid)
            logger.info(f"[deletion] repo {full_name} ({guid}) -> concluído")
        except Exception as e:  # noqa: BLE001
            logger.error(f"[deletion] repo {full_name} ({guid}) FALHOU: {e}\n{traceback.format_exc()}")
            await self._mark_failed("GitRepo", rid, str(e))
        return True

    async def _delete_repo_index(self, guid: str):
        try:
            import opensearch_client
            if opensearch_client.is_enabled():
                await asyncio.to_thread(opensearch_client.delete_repo, guid)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[deletion] opensearch delete_repo({guid}) falhou: {e}")

    async def _backup_repo_disk(self, guid: str, full_name: str, payload: dict):
        from git_clone_worker import GITCLONES_BASE
        deleted_base = os.path.join(os.path.dirname(GITCLONES_BASE), "gitclones_deleted")
        await asyncio.to_thread(self._move_and_export, os.path.join(GITCLONES_BASE, guid),
                                deleted_base, _safe_name(full_name), guid, payload, "repo_export.json")

    async def _hard_delete_repo(self, rid: int, guid: str):
        from database import AsyncSessionLocal, GitRepo, GitRepoFile, GitCloneJob, GitProjectSecret, GitleaksFinding
        async with AsyncSessionLocal() as db:
            # Filhos (explícito, independe de ON DELETE do FK).
            await db.execute(delete(GitRepoFile).where(GitRepoFile.repo_id == rid))
            await db.execute(delete(GitProjectSecret).where(GitProjectSecret.repo_id == rid))
            await db.execute(delete(GitCloneJob).where(GitCloneJob.repo_id == rid))
            await db.execute(delete(GitleaksFinding).where(
                or_(GitleaksFinding.git_repo_guid == guid, GitleaksFinding.git_repo_id == rid)
            ))
            await db.execute(delete(GitRepo).where(GitRepo.id == rid))
            await db.commit()

    # ---------------------------------------------------------------- servers
    async def _process_one_server(self) -> bool:
        from database import AsyncSessionLocal, Server

        async with AsyncSessionLocal() as db:
            server = (await db.execute(
                select(Server).where(Server.deletion_state == "pending").limit(1)
            )).scalar_one_or_none()
            if not server:
                return False
            sid, sguid, sname, sip = server.id, server.guid, server.name, server.ip
            payload = {
                "id": sid, "guid": sguid, "name": sname, "ip": sip,
                "shares_count": server.shares_count,
                "downloaded_files_count": server.downloaded_files_count,
                "deleted_at": datetime.now(timezone.utc).isoformat(),
            }
            server.deletion_state = "running"
            await db.commit()

        logger.info(f"[deletion] server {sname} ({sguid}) -> excluindo")
        try:
            # 1) Índice OpenSearch do server (best-effort; reservado p/ uso futuro).
            await self._delete_server_index(sguid)
            # 2) Storage em disco -> backup.
            await self._backup_server_disk(sid, sguid, sname, payload)
            # 3) Hard-delete no banco.
            await self._hard_delete_server(sid, sguid, sname, sip)
            logger.info(f"[deletion] server {sname} ({sguid}) -> concluído")
        except Exception as e:  # noqa: BLE001
            logger.error(f"[deletion] server {sname} ({sguid}) FALHOU: {e}\n{traceback.format_exc()}")
            await self._mark_failed("Server", sid, str(e))
        return True

    async def _delete_server_index(self, guid: str):
        try:
            import opensearch_client
            if opensearch_client.is_enabled():
                await asyncio.to_thread(opensearch_client.delete_index,
                                        opensearch_client.server_index_name(guid))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[deletion] opensearch delete server index ({guid}) falhou: {e}")

    async def _backup_server_disk(self, sid: int, guid: str, name: str, payload: dict):
        from storage_utils import get_server_storage_path, STORAGE_BASE_PATH
        deleted_base = os.path.join(os.path.dirname(STORAGE_BASE_PATH), "storage_deleted")
        # O storage pode estar sob o id OU o guid; tenta ambos.
        src = None
        for cand in (get_server_storage_path(sid), get_server_storage_path(guid)):
            if os.path.exists(cand):
                src = cand
                break
        await asyncio.to_thread(self._move_and_export, src, deleted_base,
                                _safe_name(name), str(sid), payload, "server_export.json")

    async def _hard_delete_server(self, sid: int, guid: str, name: str, ip: str):
        from database import (AsyncSessionLocal, Server, ServerShare, ServerItem,
                              DownloadedFile, FileVersion, DownloadJob, GitleaksFinding)
        async with AsyncSessionLocal() as db:
            await db.execute(delete(ServerShare).where(ServerShare.server_guid == guid))
            await db.execute(delete(ServerItem).where(ServerItem.server_guid == guid))
            await db.execute(delete(DownloadedFile).where(DownloadedFile.server_guid == guid))
            await db.execute(delete(FileVersion).where(FileVersion.server_guid == guid))
            await db.execute(delete(DownloadJob).where(DownloadJob.server_id == sid))
            await db.execute(delete(GitleaksFinding).where(
                or_(
                    GitleaksFinding.server_id == sid,
                    GitleaksFinding.extracted_server_id == sid,
                    and_(GitleaksFinding.server_name == name, GitleaksFinding.server_ip == ip),
                )
            ))
            await db.execute(delete(Server).where(Server.id == sid))
            await db.commit()

    # ------------------------------------------------------------------ utils
    @staticmethod
    def _move_and_export(src: Optional[str], deleted_base: str, safe_name: str,
                         ident: str, payload: dict, json_name: str):
        """Move o diretório de dados para a área de backup e grava o JSON ao lado.
        Idempotente: se o src não existe (já movido/ausente), só grava o JSON."""
        os.makedirs(deleted_base, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest = os.path.join(deleted_base, f"{ts}_{safe_name}_{ident}")
        if src and os.path.exists(src):
            shutil.move(str(src), dest)
        else:
            os.makedirs(dest, exist_ok=True)
        with open(os.path.join(dest, json_name), "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, default=_json_default)

    async def _mark_failed(self, model_name: str, obj_id: int, err: str):
        from database import AsyncSessionLocal, GitRepo, Server
        Model = GitRepo if model_name == "GitRepo" else Server
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    update(Model).where(Model.id == obj_id)
                    .values(deletion_state="failed", deletion_error=err[:2000])
                )
                await db.commit()
        except Exception as e:  # noqa: BLE001
            logger.error(f"[deletion] não consegui marcar {model_name}#{obj_id} como failed: {e}")


def _safe_name(name: str) -> str:
    return re.sub(r"[^\w\-]", "_", name or "obj")[:50]


async def start_deletion_worker():
    global _worker
    if _worker is None:
        _worker = DeletionWorker()
    await _worker.start()
    return _worker


async def stop_deletion_worker():
    global _worker
    if _worker is not None:
        await _worker.stop()
