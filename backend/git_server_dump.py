"""
Git dump a partir de um diretório .git encontrado num SERVIDOR (SMB/S3/etc.).

Quando o crawl de arquivos (normal ou critical scan) — ou o operador pela tela de
browse — localiza uma pasta ``.git``, baixamos o diretório inteiro pelo plugin do
servidor (incondicionalmente, sem filtros de tamanho/extensão), reconstruímos a
working tree (``git reset --hard``) e registramos o resultado como um GitRepo
(``source='server-git'``), que então passa pelo MESMO pipeline do módulo GIT
(gitleaks + indexação de histórico + OpenSearch).

Fluxo:
  enqueue_server_git_dump()  -> cria GitRepo + GitCloneJob(clone_mode='server_dump')
  git_clone_worker._do_clone -> chama download_git_dir_via_plugin() + git restore
"""

import os
import uuid
import asyncio
import logging
from typing import Optional, Tuple

from sqlalchemy import select, func

logger = logging.getLogger(__name__)

GIT_DIR_NAME = ".git"
# Lê arquivos grandes (packs) em blocos para não carregar centenas de MB em memória.
_CHUNK = 8 * 1024 * 1024


def _norm(path: str) -> str:
    """Normaliza um caminho UNC/estilo-SMB para barras normais, sem barras nas pontas."""
    return (path or "").replace("\\", "/").strip("/")


def _relpath_under(base_git_path: str, full_path: str) -> str:
    """Caminho relativo de ``full_path`` dentro do diretório .git (base), em os.sep."""
    base = _norm(base_git_path)
    full = _norm(full_path)
    if full.startswith(base):
        rel = full[len(base):].lstrip("/")
    else:
        # Fallback: usa apenas o nome do arquivo
        rel = full.split("/")[-1]
    return rel.replace("/", os.sep)


def _derive_names(server, git_dir_path: str) -> Tuple[str, str]:
    """Deriva (full_name 'owner/repo', repo_name) a partir do caminho do .git."""
    parts = [p for p in _norm(git_dir_path).split("/") if p]
    if parts and parts[-1] == GIT_DIR_NAME:
        parts = parts[:-1]
    repo_name = parts[-1] if parts else (getattr(server, "name", None) or "repo")
    owner = getattr(server, "name", None) or getattr(server, "ip", None) or "server"
    return f"{owner}/{repo_name}", repo_name


async def enqueue_server_git_dump(
    db,
    server,
    git_dir_full_path: str,
    share_name: Optional[str] = None,
    force: bool = False,
    priority: Optional[int] = None,
):
    """
    Registra/garante um GitRepo (source='server-git') e enfileira um GitCloneJob
    no modo 'server_dump' para o diretório .git informado.

    Dedup: um .git já baixado (ou com download em andamento/na fila) do mesmo
    servidor+caminho NÃO é re-enfileirado, a menos que force=True.

    Retorna (repo, job|None). job=None quando nada foi enfileirado (dedup).
    """
    from database import GitRepo, GitCloneJob

    git_path = git_dir_full_path
    server_guid = getattr(server, "guid", None)

    existing = (await db.execute(
        select(GitRepo).where(
            GitRepo.source == "server-git",
            GitRepo.server_guid == server_guid,
            GitRepo.server_path == git_path,
        )
    )).scalar_one_or_none()

    if existing is not None:
        repo = existing
        # Já existe um job de download ativo? então não duplica.
        active_job = (await db.execute(
            select(GitCloneJob).where(
                GitCloneJob.repo_id == repo.id,
                GitCloneJob.clone_mode == "server_dump",
                GitCloneJob.status.in_(["pending", "cloning"]),
            )
        )).scalar_one_or_none()
        if active_job is not None:
            return repo, None
        # Já baixado e não forçado: não re-dumpa a cada novo crawl.
        if not force and (repo.deletion_state is None) and repo.downloaded_state == "done":
            return repo, None
    else:
        full_name, repo_name = _derive_names(server, git_path)
        repo = GitRepo(
            guid=uuid.uuid4().hex,
            full_name=full_name,
            owner=getattr(server, "name", None) or getattr(server, "ip", None),
            name=repo_name,
            source="server-git",
            clone_url=git_path,
            server_id=getattr(server, "id", None),
            server_guid=server_guid,
            server_path=git_path,
            clone_status="pending",
            downloaded_state="pending",
        )
        db.add(repo)
        await db.flush()  # garante repo.id

    if priority is None:
        maxp = (await db.execute(
            select(func.max(GitCloneJob.priority)).where(
                GitCloneJob.status.in_(["pending", "cloning"])
            )
        )).scalar() or 0
        priority = int(maxp) + 1

    job = GitCloneJob(
        repo_id=repo.id,
        repo_url=git_path,
        repo_full_name=repo.full_name,
        clone_auth="anonymous",
        clone_mode="server_dump",
        server_id=getattr(server, "id", None),
        task_type="clone",
        status="pending",
        priority=priority,
        force=force,
    )
    db.add(job)
    repo.clone_status = "pending"
    repo.downloaded_state = "pending"
    repo.clone_error = None
    await db.commit()
    logger.info(
        f"[server-git] enfileirado dump de {git_path} (repo {repo.guid}, job {job.id})"
    )
    return repo, job


async def _download_to_file(plugin, full_path: str, local_path: str, expected_size=None) -> int:
    """Baixa um arquivo do servidor para o disco local, em blocos. Retorna bytes."""
    # Arquivo vazio: cria o arquivo e retorna. Evita requisição de Range em objeto
    # de 0 bytes (S3 responde 416 InvalidRange).
    if expected_size == 0:
        await asyncio.to_thread(lambda: open(local_path, "wb").close())
        return 0

    offset = 0
    fh = open(local_path, "wb")
    try:
        while True:
            fc = await plugin.download_file(
                full_path, offset=offset, length=_CHUNK,
                ignore_cache=True, expected_size=expected_size,
            )
            data = (fc.data if fc else None) or b""
            if data:
                await asyncio.to_thread(fh.write, data)
                offset += len(data)
            total = getattr(fc, "total_size", None) if fc else None
            done = (
                not data
                or (fc is not None and getattr(fc, "is_complete", False))
                or (total is not None and offset >= total)
                or len(data) < _CHUNK
            )
            if done:
                break
    finally:
        fh.close()
    return offset


async def download_git_dir_via_plugin(
    plugin,
    git_dir_full_path: str,
    dest_git_dir: str,
    max_files: int = 0,
) -> Tuple[int, int]:
    """
    Baixa recursivamente TODO o conteúdo do diretório .git (incondicional) para
    ``dest_git_dir`` (local), preservando a estrutura.

    max_files=0 => sem limite. Retorna (qtd_arquivos, total_bytes).
    """
    await asyncio.to_thread(os.makedirs, dest_git_dir, exist_ok=True)
    base = git_dir_full_path
    stack = [base]
    files = 0
    total_bytes = 0

    while stack:
        cur = stack.pop()
        try:
            items = await plugin.list_directory(cur, ignore_cache=True)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[server-git] falha ao listar {cur}: {e}")
            continue

        for it in items or []:
            if getattr(it, "item_type", "") == "Directory":
                stack.append(it.full_path)
                continue

            rel = _relpath_under(base, it.full_path)
            if not rel:
                continue
            local = os.path.join(dest_git_dir, rel)
            await asyncio.to_thread(os.makedirs, os.path.dirname(local), exist_ok=True)
            try:
                n = await _download_to_file(
                    plugin, it.full_path, local, expected_size=getattr(it, "size", None)
                )
                files += 1
                total_bytes += n
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[server-git] falha ao baixar {it.full_path}: {e}")
                continue

            if max_files and files >= max_files:
                logger.warning(
                    f"[server-git] limite de {max_files} arquivos atingido em {base}"
                )
                return files, total_bytes

    return files, total_bytes
