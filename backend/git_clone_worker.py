"""
Git Clone Worker - clones queued GitHub repositories in background and runs the
post-download pipeline on each: GitLeaks -> content extraction (plain/OCR) ->
indexing into OpenSearch.

Follows the same DB-polled asyncio singleton pattern as share_scan_worker.py.
"""
import os
import re
import time
import json
import uuid
import shutil
import hashlib
import asyncio
import logging
import tempfile
import mimetypes
import traceback
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, List, Tuple

from sqlalchemy import select, update, delete, func, nullslast, or_

logger = logging.getLogger(__name__)

# Base de armazenamento dos clones (dentro do bind-mount /app/data)
GITCLONES_BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "gitclones")
os.makedirs(GITCLONES_BASE, exist_ok=True)

# Config do GitLeaks (reaproveita os caminhos do serviço existente)
from leaks_service import GITLEAKS_CONFIG_PATH, GITLEAKS_OUTPUT_DIR  # noqa: E402

OCR_DOC_EXTS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".rtf", ".odt", ".ods", ".odp",
}
# Extensões claramente binárias que nunca indexamos como texto
SKIP_BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".bmp", ".tiff", ".svg",
    ".mp4", ".avi", ".mkv", ".mov", ".mp3", ".wav", ".flac", ".ogg",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".jar", ".war",
    ".exe", ".dll", ".so", ".dylib", ".a", ".o", ".obj", ".bin", ".class", ".pyc",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".psd", ".iso",
}
OCR_MAX_BYTES = 25 * 1024 * 1024  # 25MB cap p/ docs enviados ao Tika

# Watchdog: periodicamente reconcilia os jobs marcados 'running' no DB com as
# tasks realmente vivas no worker. Jobs 'running' sem task viva (reboot/crash) ou
# presos além do tempo máximo são reenfileirados ('pending') para não travar a fila.
# Sequências ANSI (cores/controle) — removidas do conteúdo indexado e do arquivo
# varrido pelo gitleaks (o RAW com cores é mantido só p/ exibição).
_ANSI_STRIP = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]|\r")

WATCHDOG_INTERVAL = 30          # segundos entre verificações (NÃO é um timeout)
HEARTBEAT_TIMEOUT = 180         # s sem heartbeat => job órfão (processo morto) -> reenfileira
MAX_JOB_ATTEMPTS = 6            # tentativas antes de desistir (evita reprocesso infinito)
MAX_JOB_SECONDS_DEFAULT = 7200  # backstop absoluto (2h) — setting: git_clone_job_timeout_min (0 desativa)
STALL_SECONDS_DEFAULT = 600     # sem progresso (bytes/arquivos) por este tempo => travado (setting: git_clone_stall_min)


def _inject_token(url: str, token: str, platform: str = None) -> str:
    """Injeta um token numa URL https de clone, de forma host-aware (com dica
    opcional de plataforma p/ hosts self-hosted cujo nome não denuncia a plataforma):
      - GitHub/GHE:   x-access-token:<token>   (token como senha)
      - GitLab:       oauth2:<token>
      - Bitbucket:    x-token-auth:<token>
      - Azure DevOps: pat:<token>              (usuário ignorado, PAT é a senha)
      - Gitea/outros: <token>                  (token como usuário)
    URLs não-https são retornadas inalteradas."""
    if not token:
        return url
    try:
        from urllib.parse import urlparse, urlunparse
        p = urlparse(url)
        if p.scheme != "https" or not p.hostname:
            return url
        host = p.hostname.lower()
        plat = (platform or "").lower()
        if "github" in host or plat in ("github", "github_enterprise"):
            userinfo = f"x-access-token:{token}"
        elif "gitlab" in host or plat == "gitlab":
            userinfo = f"oauth2:{token}"
        elif "bitbucket" in host or plat == "bitbucket":
            userinfo = f"x-token-auth:{token}"
        elif "dev.azure.com" in host or "visualstudio.com" in host or plat == "azure_devops":
            userinfo = f"pat:{token}"
        else:
            userinfo = token
        netloc = f"{userinfo}@{p.hostname}" + (f":{p.port}" if p.port else "")
        return urlunparse((p.scheme, netloc, p.path, p.params, p.query, p.fragment))
    except Exception:  # noqa: BLE001
        return url


def _parse_leak_date(s) -> Optional[datetime]:
    """Converte a data ISO8601 do gitleaks (ex.: '2021-01-01T00:00:00Z') em datetime."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        return None


def _dir_size(path: str) -> int:
    """Soma o tamanho dos arquivos sob `path` (bytes). Usado p/ medir progresso do clone."""
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    except Exception:  # noqa: BLE001
        pass
    return total

_git_clone_worker: Optional["GitCloneWorker"] = None


class GitCloneWorker:
    def __init__(self):
        self.running = False
        # Duas filas independentes: CLONE (rede) e PÓS-PROCESSAMENTO (gitleaks/
        # extração/indexação, CPU/disco). Cada uma com seu loop, concorrência,
        # conjunto de tasks vivas, boot-reset e watchdog de progresso.
        self._clone_task: Optional[asyncio.Task] = None
        self._post_task: Optional[asyncio.Task] = None
        self._supervisor_task: Optional[asyncio.Task] = None
        self._active_clone: Dict[int, dict] = {}   # jobs clonando
        self._active_post: Dict[int, dict] = {}    # jobs em pós-processamento
        self._last_watchdog_clone: float = 0.0
        self._last_watchdog_post: float = 0.0

    async def start(self):
        if self.running:
            return
        self.running = True
        self._booted = False
        self._active_clone.clear()
        self._active_post.clear()
        self._last_watchdog_clone = 0.0
        self._last_watchdog_post = 0.0
        self._clone_task = asyncio.create_task(self._run_loop("clone"))
        self._post_task = asyncio.create_task(self._run_loop("post"))
        self._supervisor_task = asyncio.create_task(self._supervise())
        logger.info("Git clone worker started (filas: clone + pos-processamento + supervisor)")

    async def stop(self):
        self.running = False
        for t in (self._clone_task, self._post_task, self._supervisor_task):
            if t:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        logger.info("Git clone worker stopped")

    async def _supervise(self):
        """Reinicia loops que morreram (ex.: exceção não tratada) enquanto o worker
        está ativo. Sem isso, se o loop de pós-processamento cair, jobs ficam presos
        em 'processing'/'cloned' para sempre."""
        while self.running:
            await asyncio.sleep(15)
            try:
                if self.running and self._clone_task and self._clone_task.done():
                    exc = self._clone_task.exception() if not self._clone_task.cancelled() else None
                    logger.error(f"[git supervisor] loop CLONE morreu ({exc}); reiniciando")
                    self._clone_task = asyncio.create_task(self._run_loop("clone"))
                if self.running and self._post_task and self._post_task.done():
                    exc = self._post_task.exception() if not self._post_task.cancelled() else None
                    logger.error(f"[git supervisor] loop POST morreu ({exc}); reiniciando")
                    self._post_task = asyncio.create_task(self._run_loop("post"))
            except Exception as e:  # noqa: BLE001
                logger.error(f"[git supervisor] erro: {e}")

    # ------------------------------------------------------------------
    # Configuração por fase (clone x pós-processamento)
    # ------------------------------------------------------------------
    def _phase_cfg(self, phase: str) -> dict:
        if phase == "clone":
            return {
                "pick_status": "pending",     # fila: aguardando clone
                "running_status": "cloning",  # em clone
                "requeue_status": "pending",  # volta p/ cá se travar/reiniciar
                "active": self._active_clone,
                "last_wd_attr": "_last_watchdog_clone",
                "concurrency": self._get_clone_concurrency,
                "executor": self._execute_clone,
            }
        return {
            "pick_status": "cloned",          # fila: clonado, aguardando pós
            "running_status": "processing",   # em pós-processamento
            "requeue_status": "cloned",       # volta p/ cá se travar/reiniciar
            "active": self._active_post,
            "last_wd_attr": "_last_watchdog_post",
            "concurrency": self._get_post_concurrency,
            "executor": self._execute_postprocess,
        }

    async def _run_loop(self, phase: str):
        from database import AsyncSessionLocal, GitCloneJob
        from sqlalchemy.exc import OperationalError

        cfg = self._phase_cfg(phase)

        # Reconciliação de boot (AMBAS as fases): jobs 'em execução' sem task viva
        # voltam p/ a fila. Respeita as tasks vivas (active sets), então é seguro
        # também quando o supervisor reinicia um loop com tasks ainda rodando.
        try:
            is_boot = not self._booted
            self._booted = True
            async with AsyncSessionLocal() as db:
                await self._reconcile_all_phases(db, boot=is_boot)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[git {phase}] erro no reset de boot: {e}")

        while self.running:
            try:
                async with AsyncSessionLocal() as db:
                    now = time.monotonic()
                    last = getattr(self, cfg["last_wd_attr"])
                    if now - last >= WATCHDOG_INTERVAL:
                        await self._watchdog(db, phase)
                        setattr(self, cfg["last_wd_attr"], time.monotonic())
                    await self._process(db, phase)
            except OperationalError as e:
                if "database is locked" in str(e):
                    await asyncio.sleep(5)
                else:
                    logger.error(f"[git {phase}] erro de banco: {e}")
            except Exception as e:  # noqa: BLE001
                logger.error(f"[git {phase}] erro no loop: {e}")
            await asyncio.sleep(3)

    async def _watchdog(self, db, phase: str):
        """Reconcilia os jobs 'em andamento' desta fase com as tasks vivas.

        - Jobs no status de execução sem task viva (reboot/crash) voltam p/ a fila.
        - Jobs vivos SEM progresso (bytes do clone / nº de GitRepoFile sem crescer)
          por `git_clone_stall_min` são considerados travados: cancela e reenfileira.
        - Backstop absoluto `git_clone_job_timeout_min` como última rede.
        Cada fase só mexe no SEU status (nunca na outra fila).
        """
        from database import GitCloneJob, GitRepoFile

        cfg = self._phase_cfg(phase)
        active = cfg["active"]

        # Reconciliação CROSS-FASE: libera órfãos de clone E de pós-processamento,
        # independentemente de qual loop está rodando o watchdog. Assim, mesmo que o
        # loop de pós-processamento morra, o loop de clone (vivo) libera os
        # 'processing' presos (e o supervisor reinicia o loop morto p/ reprocessá-los).
        await self._reconcile_all_phases(db)

        max_seconds = await self._get_job_timeout_seconds(db)   # backstop (0 = off)
        stall_seconds = await self._get_stall_seconds(db)       # janela sem progresso (0 = off)
        now = time.monotonic()
        for jid, info in list(active.items()):
            clone_dir = info.get("clone_dir")
            repo_id = info.get("repo_id")
            reason = None

            if stall_seconds > 0 and clone_dir and repo_id is not None:
                fcount = (await db.execute(
                    select(func.count(GitRepoFile.id)).where(GitRepoFile.repo_id == repo_id)
                )).scalar() or 0
                prev = info.get("progress")  # (dir_bytes, file_count)
                progressed = False
                if prev is None:
                    dbytes = await asyncio.to_thread(_dir_size, clone_dir)
                    info["progress"] = (dbytes, fcount)
                    info["progress_ts"] = now
                    progressed = True
                elif fcount > prev[1]:
                    info["progress"] = (prev[0], fcount)
                    info["progress_ts"] = now
                    progressed = True
                else:
                    dbytes = await asyncio.to_thread(_dir_size, clone_dir)
                    if dbytes > prev[0]:
                        info["progress"] = (dbytes, fcount)
                        info["progress_ts"] = now
                        progressed = True
                if not progressed and (now - info.get("progress_ts", info["since"])) > stall_seconds:
                    reason = f"sem progresso há {stall_seconds // 60}min"

            if reason is None and max_seconds > 0 and (now - info["since"]) > max_seconds:
                reason = f"excedeu {max_seconds // 60}min (backstop)"

            if reason is None:
                continue

            task = info.get("task")
            if task and not task.done():
                task.cancel()
            active.pop(jid, None)
            try:
                await db.execute(
                    update(GitCloneJob)
                    .where(GitCloneJob.id == jid, GitCloneJob.status == cfg["running_status"])
                    .values(status=cfg["requeue_status"], started_at=None, current_step=None)
                )
                await db.commit()
            except Exception:  # noqa: BLE001
                pass
            logger.warning(
                f"[git {phase} watchdog] job {jid} travado ({reason}); "
                f"cancelado e reenfileirado p/ '{cfg['requeue_status']}'"
            )

    async def _reconcile_all_phases(self, db, boot: bool = False) -> int:
        """Controle de estado DURÁVEL dos jobs (independe de memória e de shutdown
        gracioso): usa o heartbeat gravado no próprio job.

        - Jobs vivos (task em execução) têm o heartbeat renovado aqui.
        - Jobs 'cloning'/'processing' SEM task viva e com heartbeat velho/nulo são
          ÓRFÃOS (processo morto/kill/crash) e voltam para a fila automaticamente.
          No boot, TODOS os 'running' são órfãos (processo novo não roda nada ainda),
          então a retomada é imediata.
        - attempts limita reprocessos infinitos: acima de MAX_JOB_ATTEMPTS -> 'failed'.
        O re-enfileiramento é commitado antes da correção cosmética de status de repo."""
        from database import GitCloneJob, GitRepo
        now = datetime.now(timezone.utc)
        stale_before = now - timedelta(seconds=HEARTBEAT_TIMEOUT)

        total = 0
        for running_status, requeue_status, active in (
            ("cloning", "pending", self._active_clone),
            ("processing", "cloned", self._active_post),
        ):
            active_ids = set(active.keys())
            # Renova o heartbeat dos jobs REALMENTE vivos (task em execução).
            if active_ids:
                await db.execute(
                    update(GitCloneJob).where(GitCloneJob.id.in_(active_ids)).values(heartbeat_at=now)
                )

            # Seleciona os ÓRFÃOS: status 'running', sem task viva e (fora do boot)
            # com heartbeat velho/nulo.
            orphan_q = select(GitCloneJob).where(GitCloneJob.status == running_status)
            if active_ids:
                orphan_q = orphan_q.where(GitCloneJob.id.notin_(active_ids))
            if not boot:
                orphan_q = orphan_q.where(or_(GitCloneJob.heartbeat_at.is_(None),
                                              GitCloneJob.heartbeat_at < stale_before))
            orphans = (await db.execute(orphan_q)).scalars().all()
            if not orphans:
                continue

            requeue_ids, requeue_repos, fail_ids, fail_repos = [], [], [], []
            for j in orphans:
                if (j.attempts or 0) >= MAX_JOB_ATTEMPTS:
                    fail_ids.append(j.id)
                    if j.repo_id:
                        fail_repos.append(j.repo_id)
                else:
                    requeue_ids.append(j.id)
                    if running_status == "cloning" and j.repo_id:
                        requeue_repos.append(j.repo_id)

            if requeue_ids:
                await db.execute(update(GitCloneJob).where(GitCloneJob.id.in_(requeue_ids))
                                 .values(status=requeue_status, started_at=None, current_step=None))
                total += len(requeue_ids)
                if requeue_repos:
                    await db.execute(update(GitRepo)
                                     .where(GitRepo.id.in_(requeue_repos), GitRepo.clone_status == "cloning")
                                     .values(clone_status="pending"))
                logger.warning(f"[git watchdog] {len(requeue_ids)} job(s) órfão(s) "
                               f"'{running_status}' -> re-enfileirado p/ '{requeue_status}'")
            if fail_ids:
                await db.execute(update(GitCloneJob).where(GitCloneJob.id.in_(fail_ids))
                                 .values(status="failed", completed_at=now,
                                         error_message=f"excedeu {MAX_JOB_ATTEMPTS} tentativas "
                                                       f"(travamentos/reboots repetidos)"))
                if fail_repos:
                    await db.execute(update(GitRepo)
                                     .where(GitRepo.id.in_(fail_repos),
                                            GitRepo.clone_status.in_(["pending", "cloning"]))
                                     .values(clone_status="failed"))
                total += len(fail_ids)
                logger.error(f"[git watchdog] {len(fail_ids)} job(s) excederam "
                             f"{MAX_JOB_ATTEMPTS} tentativas -> 'failed'")

        # COMMIT do re-enfileiramento ANTES de qualquer outra coisa (crítico).
        if total:
            await db.commit()

        # Correção cosmética (isolada, best-effort): repo preso em 'pending'/'cloning'
        # que já tem conteúdo e NÃO tem mais job ativo/na fila -> 'cloned'. Usa NOT IN
        # (robusto) e nunca derruba o re-enfileiramento acima.
        try:
            live_ids = (
                select(GitCloneJob.repo_id)
                .where(GitCloneJob.status.in_(["pending", "cloning", "cloned", "processing"]),
                       GitCloneJob.repo_id.isnot(None))
                .distinct()
            )
            repo_fix = (
                update(GitRepo)
                .where(GitRepo.clone_status.in_(["pending", "cloning"]),
                       or_(GitRepo.files_count > 0, GitRepo.cloned_at.isnot(None)),
                       GitRepo.id.notin_(live_ids))
                .values(clone_status="cloned")
            )
            rf = await db.execute(repo_fix)
            if rf.rowcount:
                await db.commit()
                logger.warning(
                    f"[git watchdog] {rf.rowcount} repo(s) com conteúdo e sem job ativo "
                    f"-> 'cloned'"
                )

            # Repos que só têm tarefa de CI (pipelines/secrets) e NUNCA foram pedidos
            # para clone ficam presos em 'pending'. Sem job de CLONE e sem conteúdo
            # -> 'not_cloned' (não contam como pendentes de clone).
            clone_job_repos = (
                select(GitCloneJob.repo_id)
                .where(GitCloneJob.task_type == "clone", GitCloneJob.repo_id.isnot(None))
                .distinct()
            )
            notcloned_fix = (
                update(GitRepo)
                .where(GitRepo.clone_status == "pending",
                       or_(GitRepo.files_count == 0, GitRepo.files_count.is_(None)),
                       GitRepo.cloned_at.is_(None),
                       GitRepo.id.notin_(clone_job_repos))
                .values(clone_status="not_cloned")
            )
            nf = await db.execute(notcloned_fix)
            if nf.rowcount:
                await db.commit()
                logger.warning(
                    f"[git watchdog] {nf.rowcount} repo(s) sem pedido de clone "
                    f"-> 'not_cloned'"
                )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[git watchdog] correção de status de repo falhou: {e}")
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
        return total

    async def _get_setting_int(self, db, key: str, default: int) -> int:
        from database import AppSettings
        try:
            val = (await db.execute(
                select(AppSettings.value).where(AppSettings.key == key)
            )).scalar()
            return max(1, int(val)) if val not in (None, "") else default
        except Exception:  # noqa: BLE001
            return default

    async def _get_setting_bool(self, db, key: str, default: bool) -> bool:
        from database import AppSettings
        try:
            val = (await db.execute(
                select(AppSettings.value).where(AppSettings.key == key)
            )).scalar()
            if val in (None, ""):
                return default
            return str(val).strip().lower() in ("1", "true", "yes", "on", "sim")
        except Exception:  # noqa: BLE001
            return default

    async def _get_clone_concurrency(self, db) -> int:
        return await self._get_setting_int(db, "max_simultaneous_git_clones", 2)

    async def _get_post_concurrency(self, db) -> int:
        return await self._get_setting_int(db, "max_simultaneous_git_postprocess", 2)

    async def _get_job_timeout_seconds(self, db) -> int:
        """Limite (s) p/ o watchdog considerar um job travado. 0 = desativado."""
        from database import AppSettings
        try:
            val = (await db.execute(
                select(AppSettings.value).where(AppSettings.key == "git_clone_job_timeout_min")
            )).scalar()
            minutes = int(val) if val not in (None, "") else (MAX_JOB_SECONDS_DEFAULT // 60)
            return max(0, minutes) * 60
        except Exception:  # noqa: BLE001
            return MAX_JOB_SECONDS_DEFAULT

    async def _get_stall_seconds(self, db) -> int:
        """Janela (s) sem progresso para o watchdog considerar um job travado. 0 = desativado."""
        from database import AppSettings
        try:
            val = (await db.execute(
                select(AppSettings.value).where(AppSettings.key == "git_clone_stall_min")
            )).scalar()
            minutes = int(val) if val not in (None, "") else (STALL_SECONDS_DEFAULT // 60)
            return max(0, minutes) * 60
        except Exception:  # noqa: BLE001
            return STALL_SECONDS_DEFAULT

    async def _process(self, db, phase: str):
        from database import GitCloneJob, GitRepo

        cfg = self._phase_cfg(phase)
        active = cfg["active"]
        max_conc = await cfg["concurrency"](db)

        # Concorrência pelas tasks REALMENTE vivas (não pelo count do DB).
        slots = max_conc - len(active)
        if slots <= 0:
            return

        stmt = (
            select(GitCloneJob)
            .outerjoin(GitRepo, GitRepo.id == GitCloneJob.repo_id)
            .where(GitCloneJob.status == cfg["pick_status"])
        )
        if phase == "clone":
            # 1) priority, 2) pushed_at desc (mais novo), 3) size asc (menor), 4) created asc
            stmt = stmt.order_by(
                GitCloneJob.priority.desc(),
                nullslast(GitRepo.pushed_at.desc()),
                nullslast(GitRepo.size_kb.asc()),
                GitCloneJob.created_at.asc(),
            )
        else:
            # GATE "download-primeiro": enquanto houver QUALQUER download em voo
            # (pending/cloning em qualquer task_type) e o gate estiver ligado, só
            # processa jobs marcados com force=True ("Processar agora" / "Executar
            # novamente"). Ao zerar a fila de download, todos os 'cloned' fluem.
            gate = await self._get_setting_bool(db, "git_autoprocess_gate", True)
            if gate:
                downloads_in_flight = (await db.execute(
                    select(func.count(GitCloneJob.id)).where(
                        GitCloneJob.status.in_(["pending", "cloning"])
                    )
                )).scalar() or 0
                if downloads_in_flight > 0:
                    stmt = stmt.where(GitCloneJob.force.is_(True))
            # Ordem de PROCESSAMENTO (fase pós): override do operador (force/priority)
            # e então 1) FAVORITOS primeiro, 2) MENORES primeiro (tamanho real do
            # clone; cai p/ size_kb da API quando ainda não medido), 3) MAIS
            # ATUALIZADOS (pushed_at desc), 4) created asc (desempate).
            size_key = func.coalesce(GitRepo.clone_size_bytes, GitRepo.size_kb * 1024)
            stmt = stmt.order_by(
                GitCloneJob.force.desc(),
                GitCloneJob.priority.desc(),
                nullslast(GitRepo.favorite.desc()),
                nullslast(size_key.asc()),
                nullslast(GitRepo.pushed_at.desc()),
                GitCloneJob.created_at.asc(),
            )
        stmt = stmt.limit(slots)

        jobs = (await db.execute(stmt)).scalars().all()
        for job in jobs:
            if job.id in active:
                continue
            task = asyncio.create_task(cfg["executor"](job.id))
            active[job.id] = {"task": task, "since": time.monotonic()}

    # ------------------------------------------------------------------
    # Fase 1: CLONE (rede) -> ao terminar, status 'cloned' (handoff)
    # ------------------------------------------------------------------
    async def _execute_clone(self, job_id: int):
        from database import AsyncSessionLocal, GitCloneJob

        try:
            async with AsyncSessionLocal() as db:
                job = (await db.execute(
                    select(GitCloneJob).where(GitCloneJob.id == job_id)
                )).scalar_one_or_none()
                if not job or job.status != "pending":
                    return

                job.status = "cloning"
                job.started_at = datetime.now(timezone.utc)
                job.heartbeat_at = datetime.now(timezone.utc)
                job.attempts = (job.attempts or 0) + 1
                job.current_step = "clone"
                await db.commit()

                repo = await self._ensure_repo(db, job)
                if repo is None:
                    job.status = "failed"
                    job.error_message = "Repositório associado não encontrado"
                    job.completed_at = datetime.now(timezone.utc)
                    await db.commit()
                    return

                clone_dir = os.path.join(GITCLONES_BASE, repo.guid)
                info = self._active_clone.get(job_id)
                if info is not None:
                    info["clone_dir"] = clone_dir
                    info["repo_id"] = repo.id

                # Tarefas de CI (secrets/pipelines): fluxo próprio, isolado do clone.
                # Concluem o job aqui mesmo (não passam pelo pós-processamento do clone).
                task_type = getattr(job, "task_type", "clone") or "clone"
                if task_type in ("secrets", "pipelines"):
                    # Mantém o status na fase de CLONE ('cloning' já definido) para o
                    # watchdog reconciliar corretamente (cloning->pending), já que este
                    # job roda no loop de clone (não no de pós-processamento).
                    job.current_step = task_type
                    state_attr = "secrets_state" if task_type == "secrets" else "pipelines_state"
                    setattr(repo, state_attr, "running")
                    await db.commit()
                    try:
                        if task_type == "secrets":
                            n, note = await self._do_secrets(db, job, repo)
                        else:
                            n, note = await self._do_pipelines(db, job, repo, clone_dir)
                        job.status = "completed"
                        job.current_step = "done"
                        job.processed_files = n or 0
                        job.total_files = n or 0
                        job.completed_at = datetime.now(timezone.utc)
                        setattr(repo, state_attr, "done")
                        await db.commit()
                        logger.info(f"[git {task_type}] job {job_id} concluído ({repo.full_name}): {n} item(ns)")
                    except Exception as e:  # noqa: BLE001
                        logger.error(f"[git {task_type}] job {job_id} erro: {e}\n{traceback.format_exc()}")
                        job.status = "failed"
                        job.error_message = str(e)[:1000]
                        job.completed_at = datetime.now(timezone.utc)
                        setattr(repo, state_attr, "failed")
                        await db.commit()
                    return

                ok, err = await self._do_clone(db, job, repo, clone_dir)
                if not ok:
                    job.status = "failed"
                    job.error_message = f"clone: {err}"[:1000]
                    job.current_step = "clone"
                    job.completed_at = datetime.now(timezone.utc)
                    repo.clone_status = "failed"
                    repo.downloaded_state = "failed"
                    repo.clone_error = (err or "")[:1000]
                    await db.commit()
                    return

                if await self._is_cancelled(db, job_id):
                    return

                # Tamanho REAL em disco do clone (inclui .git), medido agora — ainda
                # no processo de clone, antes do handoff. Em thread p/ não travar o loop.
                try:
                    repo.clone_size_bytes = await asyncio.to_thread(_dir_size, clone_dir)
                except Exception:  # noqa: BLE001
                    repo.clone_size_bytes = None

                # HANDOFF -> fila de pós-processamento (gitleaks/extração/index)
                job.status = "cloned"
                job.current_step = "queued"
                repo.clone_status = "cloned"
                repo.downloaded_state = "done"
                repo.cloned_at = datetime.now(timezone.utc)
                await db.commit()
                logger.info(f"[git clone] job {job_id} clonado -> pos-processamento ({repo.full_name})")

        except Exception as e:  # noqa: BLE001
            logger.error(f"Fatal error in git clone job {job_id}: {e}\n{traceback.format_exc()}")
            try:
                async with AsyncSessionLocal() as db2:
                    job = (await db2.execute(
                        select(GitCloneJob).where(GitCloneJob.id == job_id)
                    )).scalar_one_or_none()
                    if job and job.status == "cloning":
                        from database import GitRepo
                        job.status = "failed"
                        job.error_message = str(e)[:1000]
                        job.completed_at = datetime.now(timezone.utc)
                        # Marca a flag da dimensão certa conforme o tipo de tarefa.
                        tt = getattr(job, "task_type", "clone") or "clone"
                        state_col = {"secrets": "secrets_state",
                                     "pipelines": "pipelines_state"}.get(tt, "downloaded_state")
                        if job.repo_id:
                            await db2.execute(
                                update(GitRepo).where(GitRepo.id == job.repo_id)
                                .values(**{state_col: "failed"})
                            )
                        await db2.commit()
            except Exception:  # noqa: BLE001
                pass
        finally:
            self._active_clone.pop(job_id, None)

    # ------------------------------------------------------------------
    # Fase 2: PÓS-PROCESSAMENTO (gitleaks -> extração -> indexação)
    # ------------------------------------------------------------------
    async def _execute_postprocess(self, job_id: int):
        from database import AsyncSessionLocal, GitCloneJob

        try:
            async with AsyncSessionLocal() as db:
                job = (await db.execute(
                    select(GitCloneJob).where(GitCloneJob.id == job_id)
                )).scalar_one_or_none()
                if not job or job.status != "cloned":
                    return

                repo = await self._ensure_repo(db, job)
                if repo is None:
                    job.status = "failed"
                    job.error_message = "Repositório associado não encontrado"
                    job.completed_at = datetime.now(timezone.utc)
                    await db.commit()
                    return

                clone_dir = os.path.join(GITCLONES_BASE, repo.guid)
                info = self._active_post.get(job_id)
                if info is not None:
                    info["clone_dir"] = clone_dir
                    info["repo_id"] = repo.id

                job.status = "processing"
                job.started_at = datetime.now(timezone.utc)
                job.heartbeat_at = datetime.now(timezone.utc)
                job.attempts = (job.attempts or 0) + 1
                job.current_step = "gitleaks"
                repo.processed_state = "running"

                # Histórico disponível? (indexação habilitada + clone completo com .git)
                history_enabled = await self._git_index_history_enabled(db)
                has_history = (
                    history_enabled
                    and os.path.isdir(os.path.join(clone_dir, ".git"))
                    and not await self._is_shallow(clone_dir)
                )
                repo.history_indexed = bool(has_history)
                await db.commit()

                if await self._is_cancelled(db, job_id):
                    return

                # 1) GITLEAKS (modo 'git' varre todo o histórico; 'dir' só o working tree)
                try:
                    leaks = await self._run_gitleaks(db, repo, clone_dir, has_history)
                    job.leaks_found = leaks
                    repo.leaks_count = leaks
                    repo.scan_status = "completed"
                except Exception as e:  # noqa: BLE001
                    logger.error(f"[git {repo.full_name}] gitleaks error: {e}")
                    repo.scan_status = "failed"
                await db.commit()

                if await self._is_cancelled(db, job_id):
                    return

                # 2) EXTRAÇÃO + 3) INDEX
                job.current_step = "ocr"
                repo.ocr_status = "running"
                await db.commit()
                try:
                    total, indexed = await self._extract_and_index(db, job, repo, clone_dir, has_history)
                    job.total_files = total
                    job.processed_files = total
                    repo.files_count = total
                    repo.ocr_status = "completed"
                    repo.index_status = "completed" if indexed >= 0 else "failed"
                except Exception as e:  # noqa: BLE001
                    logger.error(f"[git {repo.full_name}] extract/index error: {e}\n{traceback.format_exc()}")
                    repo.ocr_status = "failed"
                    repo.index_status = "failed"
                await db.commit()

                # Finalizar
                job.status = "completed"
                job.current_step = "done"
                job.completed_at = datetime.now(timezone.utc)
                # Flag de processamento: 'done' só quando gitleaks E indexação deram
                # certo; caso contrário 'failed' (a etapa é gitleaks → extração → index).
                repo.processed_state = (
                    "done" if (repo.scan_status != "failed" and repo.index_status == "completed")
                    else "failed"
                )
                await db.commit()
                logger.info(f"[git post] job {job_id} concluido ({repo.full_name})")

        except Exception as e:  # noqa: BLE001
            logger.error(f"Fatal error in git post-process job {job_id}: {e}\n{traceback.format_exc()}")
            try:
                async with AsyncSessionLocal() as db2:
                    job = (await db2.execute(
                        select(GitCloneJob).where(GitCloneJob.id == job_id)
                    )).scalar_one_or_none()
                    if job and job.status == "processing":
                        from database import GitRepo
                        job.status = "failed"
                        job.error_message = str(e)[:1000]
                        job.completed_at = datetime.now(timezone.utc)
                        if job.repo_id:
                            await db2.execute(
                                update(GitRepo).where(GitRepo.id == job.repo_id)
                                .values(processed_state="failed")
                            )
                        await db2.commit()
            except Exception:  # noqa: BLE001
                pass
        finally:
            self._active_post.pop(job_id, None)

    async def _ensure_repo(self, db, job):
        from database import GitRepo
        if job.repo_id:
            repo = (await db.execute(select(GitRepo).where(GitRepo.id == job.repo_id))).scalar_one_or_none()
            if repo:
                return repo
        # fallback: achar/crear por full_name
        full = job.repo_full_name
        if not full and job.repo_url:
            m = re.search(r"github\.com[:/](.+?)(?:\.git)?$", job.repo_url)
            full = m.group(1) if m else None
        if not full:
            return None
        repo = (await db.execute(select(GitRepo).where(GitRepo.full_name == full))).scalar_one_or_none()
        if not repo:
            owner, _, name = full.partition("/")
            repo = GitRepo(full_name=full, owner=owner, name=name,
                           clone_url=job.repo_url or f"https://github.com/{full}.git",
                           html_url=f"https://github.com/{full}")
            db.add(repo)
            await db.flush()
            job.repo_id = repo.id
            await db.commit()
        return repo

    async def _is_cancelled(self, db, job_id) -> bool:
        from database import GitCloneJob
        status = (await db.execute(
            select(GitCloneJob.status).where(GitCloneJob.id == job_id)
        )).scalar()
        return status == "cancelled"

    # ------------------------------------------------------------------
    async def _do_clone(self, db, job, repo, clone_dir) -> Tuple[bool, Optional[str]]:
        from database import Credential

        repo.clone_status = "cloning"
        repo.downloaded_state = "running"
        await db.commit()

        # Limpar diretório anterior, se houver. rmtree de um clone grande é SÍNCRONO
        # e bloquearia o event loop (travando TODO o backend), então roda numa thread.
        if os.path.isdir(clone_dir):
            await asyncio.to_thread(shutil.rmtree, clone_dir, ignore_errors=True)
        await asyncio.to_thread(os.makedirs, os.path.dirname(clone_dir), exist_ok=True)

        # Proxy (string) resolvido uma vez — usado no git e no dump.
        proxy_url = None
        if getattr(job, "proxy_id", None):
            try:
                from github_api import resolve_proxy_url
                proxy_url = await resolve_proxy_url(db, job.proxy_id)
            except Exception:  # noqa: BLE001
                proxy_url = None

        # Modo DUMP: reconstrói o repo a partir de um .git EXPOSTO na web.
        if getattr(job, "clone_mode", "clone") == "dump":
            site_url = repo.clone_url or job.repo_url
            max_objects = await self._get_setting_int_zero(db, "git_dump_max_objects", 1000000)
            ok, err = await self._do_dump(clone_dir, site_url, proxy_url, max_objects)
            if ok:
                repo.local_path = repo.guid
                repo.default_branch = repo.default_branch or await self._detect_branch(clone_dir)
                return True, None
            return False, f"git dump: {err}"

        # Modo SERVER_DUMP: baixa um .git encontrado num SERVIDOR (SMB/S3/etc.) pelo
        # plugin do servidor e reconstrói a working tree, igual ao dump web.
        if getattr(job, "clone_mode", "clone") == "server_dump":
            max_files = await self._get_setting_int_zero(db, "git_server_dump_max_files", 0)
            ok, err = await self._do_server_dump(db, job, repo, clone_dir, max_files)
            if ok:
                repo.local_path = repo.guid
                repo.default_branch = repo.default_branch or await self._detect_branch(clone_dir)
                return True, None
            return False, f"git server-dump: {err}"

        full_name = repo.full_name
        # URL base: funciona p/ QUALQUER host (github, gitlab, bitbucket, self-hosted),
        # não só github.com. Prioriza o clone_url do repo / a URL do job.
        base_url = repo.clone_url or job.repo_url or f"https://github.com/{full_name}.git"
        url = base_url
        if job.clone_auth == "authenticated" and job.credential_id:
            cred = (await db.execute(
                select(Credential).where(Credential.id == job.credential_id)
            )).scalar_one_or_none()
            token = (cred.token if cred else None) or ""
            if token:
                url = _inject_token(base_url, token, getattr(repo, "source", None))

        # Estratégia: clone COMPLETO por padrão; raso (--depth) só para repositórios
        # grandes (pelo size_kb da API do GitHub) ou se o completo estourar o timeout.
        # Com indexação de histórico habilitada, SEMPRE tenta completo primeiro
        # (o raso descartaria o histórico); o raso fica apenas como fallback de timeout.
        shallow_depth, is_large = await self._resolve_shallow_depth(db, job, repo)
        history_enabled = await self._git_index_history_enabled(db)
        # GIT_SSL_NO_VERIFY: ignora falhas de certificado em TODO cenário de clone
        # (hosts self-hosted/MITM/proxy com cert próprio).
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/true",
               "GIT_SSL_NO_VERIFY": "true"}

        # Limita as threads que o git usa na resolução de deltas do clone (index-pack),
        # que é a etapa CPU-bound do clone. Por padrão o git usaria ~1 thread por núcleo.
        # Aplicado via GIT_CONFIG_* (herdado pelo subprocesso index-pack). 0 = sem limite.
        pack_threads = await self._get_setting_int_zero(db, "git_clone_pack_threads", 2)
        if pack_threads > 0:
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = "pack.threads"
            env["GIT_CONFIG_VALUE_0"] = str(pack_threads)

        # Proxy (opcional) por job: git usa curl, que respeita estas variáveis
        # (socks5 via ALL_PROXY). None = sem proxy.
        if proxy_url:
            env["HTTP_PROXY"] = proxy_url
            env["HTTPS_PROXY"] = proxy_url
            env["ALL_PROXY"] = proxy_url

        # 1ª tentativa: completa (a menos que o repo já seja sabidamente grande,
        # ou que o job force uma profundidade explícita).
        forced_depth = job.depth is not None and int(job.depth) > 0
        attempt_shallow = is_large and not (history_enabled and not forced_depth)
        ok, err, timed_out = await self._run_clone(
            url, clone_dir, env, shallow_depth if attempt_shallow else None, base_url,
        )
        if ok:
            repo.local_path = repo.guid
            repo.default_branch = repo.default_branch or await self._detect_branch(clone_dir)
            return True, None

        # Fallback: se a tentativa COMPLETA estourou o timeout, repete em modo raso.
        if timed_out and not attempt_shallow and shallow_depth and shallow_depth > 0:
            logger.warning(
                f"[git {full_name}] clone completo excedeu o timeout; refazendo raso (depth={shallow_depth}) — sem histórico"
            )
            if os.path.isdir(clone_dir):
                await asyncio.to_thread(shutil.rmtree, clone_dir, ignore_errors=True)
            ok, err, _ = await self._run_clone(
                url, clone_dir, env, shallow_depth, base_url,
            )
            if ok:
                repo.local_path = repo.guid
                repo.default_branch = repo.default_branch or await self._detect_branch(clone_dir)
                return True, None

        return False, err

    async def _do_dump(self, clone_dir, site_url, proxy_url, max_objects=1000000) -> Tuple[bool, Optional[str]]:
        """Reconstrói um repositório a partir de um .git EXPOSTO na web (git-dumper).
        Resultado é um repo git válido em clone_dir, indexável pelo pipeline normal.
        `max_objects` (0 = ilimitado) limita o total de objetos baixados."""
        if not site_url:
            return False, "URL ausente para dump"
        try:
            import git_dumper
        except Exception as e:  # noqa: BLE001
            return False, f"git_dumper indisponível: {e}"
        try:
            logger.info(f"[git dump] reconstruindo a partir de {site_url} (max_objects={max_objects})")
            return await git_dumper.dump_git(site_url, clone_dir, proxy_url, max_objects=max_objects)
        except Exception as e:  # noqa: BLE001
            return False, str(e)[:500]

    async def _do_server_dump(self, db, job, repo, clone_dir, max_files=0) -> Tuple[bool, Optional[str]]:
        """Baixa um diretório .git de um SERVIDOR (via plugin) e reconstrói a working
        tree. Resultado é um repo git válido em clone_dir, indexável pelo pipeline
        normal (gitleaks git + histórico). `max_files` (0 = ilimitado) limita o total
        de arquivos baixados do .git."""
        from database import Server
        from plugins.factory import get_plugin_for_server
        import git_dumper
        import git_server_dump

        git_path = repo.server_path or repo.clone_url or job.repo_url
        server_id = getattr(job, "server_id", None) or getattr(repo, "server_id", None)
        if not git_path:
            return False, "caminho do .git ausente"
        if not server_id:
            return False, "servidor de origem ausente"

        server = (await db.execute(
            select(Server).where(Server.id == server_id)
        )).scalar_one_or_none()
        if not server:
            return False, f"servidor ID {server_id} não encontrado"

        try:
            plugin = await get_plugin_for_server(db, server)
        except Exception as e:  # noqa: BLE001
            return False, f"plugin indisponível: {str(e)[:300]}"

        dest_git_dir = os.path.join(clone_dir, ".git")
        logger.info(f"[server-git] baixando {git_path} -> {dest_git_dir} (max_files={max_files})")
        try:
            n_files, n_bytes = await git_server_dump.download_git_dir_via_plugin(
                plugin, git_path, dest_git_dir, max_files=max_files,
            )
        except Exception as e:  # noqa: BLE001
            return False, f"download do .git falhou: {str(e)[:300]}"

        if n_files == 0:
            return False, "nenhum arquivo baixado do diretório .git"

        repo.clone_size_bytes = n_bytes

        # Reconstrói a working tree a partir do .git baixado (reusa a lógica do dump web).
        try:
            ok_restore = await git_dumper._git_restore(clone_dir)
        except Exception as e:  # noqa: BLE001
            ok_restore = False
            logger.warning(f"[server-git] erro no restore: {e}")

        wt_files = git_dumper._worktree_file_count(clone_dir)
        if wt_files == 0:
            return False, (
                "dump parcial: nenhum arquivo restaurado da working tree "
                "(objetos/packs ausentes ou .git incompleto no servidor)"
            )
        if not ok_restore:
            logger.warning(f"[server-git] checkout parcial em {clone_dir} (histórico ainda indexável)")
        logger.info(f"[server-git] {repo.full_name}: {n_files} arquivo(s) .git, {wt_files} na working tree")
        return True, None

    # ------------------------------------------------------------------
    # CI/CD: contexto da instância + coleta de SECRETS e PIPELINES
    # ------------------------------------------------------------------
    async def _resolve_instance_ctx(self, db, job):
        """Resolve (platform, api_url, token, proxy_url, variant, org, web_url,
        obtained_with, cred_id) p/ uma tarefa de CI. `obtained_with` é hard-coded
        com o token/usuário usado, para auditoria mesmo se a credencial sumir."""
        from database import GitInstance, Credential
        inst = None
        if getattr(job, "instance_id", None):
            inst = (await db.execute(
                select(GitInstance).where(GitInstance.id == job.instance_id))).scalar_one_or_none()
        platform = (inst.platform if inst else None) or "gitlab"
        api_url = inst.api_url if inst else None
        variant = inst.variant if inst else None
        org = inst.org if inst else None
        web_url = inst.web_url if inst else None
        token, obtained, cred_id = None, "anônimo", getattr(job, "credential_id", None)
        if cred_id:
            cred = (await db.execute(
                select(Credential).where(Credential.id == cred_id))).scalar_one_or_none()
            if cred:
                token = cred.token
                label = cred.name or getattr(cred, "username", None) or f"#{cred.id}"
                obtained = f"token: {label}"
        proxy_url = None
        if getattr(job, "proxy_id", None):
            try:
                from github_api import resolve_proxy_url
                proxy_url = await resolve_proxy_url(db, job.proxy_id)
            except Exception:  # noqa: BLE001
                proxy_url = None
        return platform, api_url, token, proxy_url, variant, org, web_url, obtained, cred_id

    async def _do_secrets(self, db, job, repo) -> Tuple[int, Optional[str]]:
        """Coleta variáveis/secrets de CI do projeto, armazena em GitProjectSecret,
        decodifica JWTs e cria um leak por secret. Idempotente por repo."""
        import git_ci, jwt_utils
        from database import GitProjectSecret, GitleaksFinding
        (platform, api_url, token, proxy_url, variant, org, web_url,
         obtained, cred_id) = await self._resolve_instance_ctx(db, job)
        res = await git_ci.list_secrets(platform, api_url, token, repo.full_name,
                                        proxy_url, variant, org, web_url)
        note = res.get("note")
        items = res.get("items") or []

        # Reprocesso idempotente: limpa secrets e leaks de CI anteriores deste repo.
        await db.execute(delete(GitProjectSecret).where(GitProjectSecret.repo_id == repo.id))
        await db.execute(delete(GitleaksFinding).where(
            GitleaksFinding.git_repo_id == repo.id, GitleaksFinding.rule_id == "ci-secret"))
        await db.flush()

        saved = 0
        for it in items:
            name = (it.get("name") or "").strip()
            if not name:
                continue
            value = it.get("value")
            exposed = value is not None
            is_jwt = bool(value) and jwt_utils.looks_like_jwt(value)
            claims = jwt_utils.jwt_search_text(value) if value else None
            scope = it.get("scope") or "project"
            fp = f"ci-secret:{repo.guid}:{scope}:{name}"
            db.add(GitProjectSecret(
                repo_id=repo.id, repo_guid=repo.guid, repo_full_name=repo.full_name,
                instance_id=getattr(job, "instance_id", None), platform=platform,
                scope=scope, name=name, value=value, value_exposed=exposed,
                is_protected=it.get("protected"), is_masked=it.get("masked"),
                is_jwt=is_jwt, decoded_claims=claims,
                obtained_with=obtained, obtained_credential_id=cred_id,
                finding_fingerprint=fp,
            ))
            # Cada secret também vira um leak.
            db.add(GitleaksFinding(
                fingerprint=fp, rule_id="ci-secret",
                description=f"CI/CD secret '{name}' coletado de {platform} ({obtained})",
                match=f"{name}={'' if value is None else value}",
                secret=(value if value else name),
                file_path=f"__ci_secrets__/{name}", original_file=f"__ci_secrets__/{name}",
                server_path=f"__ci_secrets__/{name}", file_name=name,
                server_name=repo.full_name, share_name=repo.full_name,
                git_repo_id=repo.id, git_repo_guid=repo.guid,
                decoded_claims=claims, tags=["ci-secret", platform],
                leak_date=datetime.now(timezone.utc), scanned_at=datetime.now(timezone.utc),
                raw_data={"source": "ci-secret", "name": name, "scope": scope,
                          "obtained_with": obtained, "value_exposed": exposed},
            ))
            saved += 1

        repo.secrets_count = saved
        repo.ci_secrets_note = note
        await db.flush()
        repo.leaks_count = (await db.execute(
            select(func.count(GitleaksFinding.id)).where(GitleaksFinding.git_repo_id == repo.id)
        )).scalar() or 0
        await db.commit()
        return saved, note

    async def _do_pipelines(self, db, job, repo, clone_dir) -> Tuple[int, Optional[str]]:
        """Coleta os logs dos jobs dos pipelines mais recentes, grava como arquivos,
        passa pelo gitleaks e indexa (source='pipeline'). Acumula com rodadas anteriores."""
        import git_ci, opensearch_client
        from database import GitRepoFile, GitleaksFinding
        (platform, api_url, token, proxy_url, variant, org, web_url,
         _obtained, _cred) = await self._resolve_instance_ctx(db, job)
        default_n = await self._get_setting_int(db, "git_pipelines_fetch_count", 20)
        limit = job.task_limit or default_n
        offset = job.task_offset or 0
        res = await git_ci.list_pipeline_logs(platform, api_url, token, repo.full_name,
                                              proxy_url, variant, org, web_url, limit, offset)
        note = res.get("note")
        items = res.get("items") or []

        pdir = os.path.join(clone_dir, "__pipelines__")
        # Coleta FRESCA (não "baixar mais"): limpa os logs de pipeline anteriores do
        # repo (inclui o esquema antigo de nome plano) para a árvore
        # <pipeline>/<step>/<arquivo> substituir tudo sem órfãos. "Baixar mais"
        # (offset>0) preserva e acumula.
        if not offset:
            await db.execute(delete(GitRepoFile).where(
                GitRepoFile.repo_id == repo.id, GitRepoFile.source == "pipeline"))
            await db.commit()
            try:
                if os.path.isdir(pdir):
                    await asyncio.to_thread(shutil.rmtree, pdir, ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass
        await asyncio.to_thread(os.makedirs, pdir, exist_ok=True)
        max_text_bytes = await self._get_index_max_bytes(db)
        ctx = self._new_idx_ctx()
        def _seg(s, fallback):
            # Sanitiza um segmento de caminho (vira pasta): sem barras nem controle.
            s = (str(s) if s is not None else "") or fallback
            return s.replace("/", "_").replace("\\", "_").replace("\x00", "").strip() or fallback

        saved = 0
        for it in items:
            # ID do pipeline (rótulo legível, p/ exibição e contagem).
            pl_label = str(it.get("pipeline") or it.get("ref") or f"pipeline-{saved}")
            # Pasta no disco/DB usa um UUID INTERNO determinístico (instância+plataforma+
            # pipeline), evitando conflito quando o MESMO repo é coletado de instâncias
            # diferentes (IDs de pipeline podem coincidir entre plataformas). A UI relê
            # o rótulo via pipeline_ref para exibir o ID real na árvore.
            pl_uuid = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"{getattr(job, 'instance_id', '') or ''}:{platform}:{pl_label}"
            ).hex
            step_seg = _seg(it.get("step"), f"step-{saved}")
            rel = f"__pipelines__/{pl_uuid}/{step_seg}/{step_seg}.log"
            fpath = os.path.join(clone_dir, rel)
            raw = it.get("text") or ""          # com ANSI -> exibição com cores
            clean = _ANSI_STRIP.sub("", raw)    # sem ANSI -> gitleaks + índice
            try:
                # Cria as SUBPASTAS (<pipeline>/<step>) antes de gravar — senão o open
                # falha e o item é descartado (causa de "coletou mas ficou vazio").
                os.makedirs(os.path.dirname(fpath), exist_ok=True)
                # No disco grava LIMPO (o gitleaks varre esta pasta).
                with open(fpath, "w", errors="replace") as f:
                    f.write(clean)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[git pipelines] falha ao gravar {rel}: {e}")
                continue
            # Substitui a versão anterior deste mesmo log, se houver.
            await db.execute(delete(GitRepoFile).where(
                GitRepoFile.repo_id == repo.id, GitRepoFile.rel_path == rel,
                GitRepoFile.source == "pipeline"))
            # content = RAW (com ANSI) p/ o visualizador renderizar as cores.
            content = raw[:max_text_bytes] if raw else None
            index_content = clean[:max_text_bytes] if clean else None
            gf = GitRepoFile(
                repo_id=repo.id, repo_guid=repo.guid, rel_path=rel, name=f"{step_seg}.log",
                extension=".log", size=len(raw.encode("utf-8", "replace")),
                mimetype="text/plain", is_binary=False, content=content,
                content_extracted=bool(content), is_head=True,
                source="pipeline", pipeline_ref=pl_label, branch=it.get("status"),
            )
            db.add(gf)
            await db.flush()
            if index_content:
                self._queue_index_doc(ctx, repo, gf, rel, gf.name, ".log", "text/plain",
                                      gf.size, index_content, extra={"source": "pipeline"})
            saved += 1
        await self._flush_index(ctx)

        # gitleaks dir-mode sobre a pasta de pipelines (cada achado vira leak do repo).
        try:
            if saved:
                await self._run_gitleaks(db, repo, pdir, has_history=False)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[git pipelines] gitleaks falhou: {e}")

        # Acumula contadores (rodadas "baixar mais" somam).
        repo.pipeline_files_count = (await db.execute(
            select(func.count(GitRepoFile.id)).where(
                GitRepoFile.repo_id == repo.id, GitRepoFile.source == "pipeline")
        )).scalar() or 0
        # nº de PIPELINES distintos já coletados (base do offset do "baixar mais").
        repo.pipelines_count = (await db.execute(
            select(func.count(func.distinct(GitRepoFile.pipeline_ref))).where(
                GitRepoFile.repo_id == repo.id, GitRepoFile.source == "pipeline",
                GitRepoFile.pipeline_ref.isnot(None))
        )).scalar() or 0
        repo.ci_pipelines_note = note
        repo.leaks_count = (await db.execute(
            select(func.count(GitleaksFinding.id)).where(GitleaksFinding.git_repo_id == repo.id)
        )).scalar() or 0
        await db.commit()
        return saved, note

    async def _run_clone(self, url, clone_dir, env, depth, safe_url=None) -> Tuple[bool, Optional[str], bool]:
        """Executa `git clone`. depth>0 => clone raso. Retorna (ok, err, timed_out).
        `safe_url` (sem token) é usada para mascarar a URL em mensagens de erro."""
        cmd = ["git", "clone", "--quiet"]
        if depth and int(depth) > 0:
            cmd += ["--depth", str(int(depth)), "--single-branch", "--no-tags"]
        cmd += [url, clone_dir]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=1800)
            if proc.returncode != 0:
                # Não logar a URL (pode conter token)
                msg = (stderr.decode("utf-8", "replace") if stderr else "").strip()
                if safe_url:
                    msg = msg.replace(url, safe_url)
                return False, msg or f"git exited {proc.returncode}", False
            return True, None, False
        except asyncio.TimeoutError:
            return False, "clone timed out (1800s)", True
        except Exception as e:  # noqa: BLE001
            return False, str(e), False

    async def _git_index_history_enabled(self, db) -> bool:
        from database import AppSettings
        try:
            val = (await db.execute(
                select(AppSettings.value).where(AppSettings.key == "git_index_history")
            )).scalar()
            if val is None:
                return True
            return str(val).strip().lower() in ("1", "true", "yes", "on")
        except Exception:  # noqa: BLE001
            return True

    async def _history_limits(self, db) -> Tuple[int, int]:
        """(max_commits, max_versions_per_file) — 0 = ilimitado."""
        mc = await self._get_setting_int_zero(db, "git_history_max_commits", 5000)
        mv = await self._get_setting_int_zero(db, "git_history_max_versions_per_file", 100)
        return mc, mv

    async def _get_setting_int_zero(self, db, key: str, default: int) -> int:
        """Lê um inteiro >= 0 (0 permitido, significa 'ilimitado')."""
        from database import AppSettings
        try:
            val = (await db.execute(
                select(AppSettings.value).where(AppSettings.key == key)
            )).scalar()
            return max(0, int(val)) if val not in (None, "") else default
        except Exception:  # noqa: BLE001
            return default

    async def _is_shallow(self, clone_dir) -> bool:
        """True se o clone é raso (sem histórico completo)."""
        if os.path.exists(os.path.join(clone_dir, ".git", "shallow")):
            return True
        try:
            proc = await asyncio.create_subprocess_exec(
                "git", "-C", clone_dir, "rev-parse", "--is-shallow-repository",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out, _ = await proc.communicate()
            return out.decode().strip() == "true"
        except Exception:  # noqa: BLE001
            return False

    async def _resolve_shallow_depth(self, db, job, repo) -> Tuple[int, bool]:
        """Retorna (depth_para_raso, repo_eh_grande).

        - `depth_para_raso`: profundidade a usar quando o clone for raso (setting git_clone_depth, default 1).
        - `repo_eh_grande`: True se o repo deve ser clonado raso já de cara, decidido pelo
          tamanho informado pela API do GitHub (repo.size_kb) contra git_clone_large_repo_mb.
        Um `job.depth` explícito (>0) força raso nessa profundidade.
        """
        from database import AppSettings

        async def _setting(key, default):
            try:
                val = (await db.execute(
                    select(AppSettings.value).where(AppSettings.key == key)
                )).scalar()
                return int(val) if val not in (None, "") else default
            except Exception:  # noqa: BLE001
                return default

        depth = await _setting("git_clone_depth", 1)
        if depth <= 0:
            depth = 1

        # Override explícito por job.
        if job.depth is not None and int(job.depth) > 0:
            return int(job.depth), True

        threshold_mb = await _setting("git_clone_large_repo_mb", 100)
        size_kb = repo.size_kb or 0
        is_large = threshold_mb > 0 and size_kb > 0 and (size_kb / 1024.0) > threshold_mb
        return depth, is_large

    async def _detect_branch(self, clone_dir) -> Optional[str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                "git", "-C", clone_dir, "rev-parse", "--abbrev-ref", "HEAD",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out, _ = await proc.communicate()
            return out.decode().strip() or None
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------
    async def _run_gitleaks(self, db, repo, clone_dir, has_history: bool = False) -> int:
        from database import GitleaksFinding

        gitleaks_bin = shutil.which("gitleaks") or "/usr/sbin/gitleaks"
        report_path = os.path.join(
            GITLEAKS_OUTPUT_DIR, f"git_{repo.guid}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        )
        # 'git' varre TODO o histórico de commits (segredos em commits antigos/removidos);
        # 'dir' varre apenas a árvore de trabalho (fallback p/ clone raso).
        mode = "git" if has_history else "dir"
        cmd = [
            gitleaks_bin, mode, clone_dir,
            "--report-format", "json", "--report-path", report_path,
            "--config", GITLEAKS_CONFIG_PATH,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "GITLEAKS_CONFIG": GITLEAKS_CONFIG_PATH},
        )
        await proc.communicate()
        if proc.returncode not in (0, 1):
            raise RuntimeError(f"gitleaks exited {proc.returncode}")

        if not os.path.exists(report_path):
            return 0
        try:
            with open(report_path, "r") as f:
                findings = json.load(f) or []
        except Exception:  # noqa: BLE001
            return 0

        saved = 0
        for fd in findings:
            abs_file = fd.get("File", "") or ""
            rel = os.path.relpath(abs_file, clone_dir) if abs_file.startswith(clone_dir) else abs_file
            import jwt_utils
            secret_val = fd.get("Secret") or fd.get("Match") or ""
            decoded_claims = jwt_utils.jwt_search_text(secret_val) or None
            commit_hash = (fd.get("Commit") or "") or None
            # No modo 'git' o Fingerprint já inclui o commit; no 'dir' não.
            raw_fp = fd.get("Fingerprint") or f"{commit_hash or ''}:{rel}:{fd.get('RuleID')}:{fd.get('StartLine')}"
            fingerprint = f"git:{repo.guid}:{raw_fp}"
            exists = (await db.execute(
                select(GitleaksFinding.id).where(GitleaksFinding.fingerprint == fingerprint)
            )).scalar()
            if exists:
                continue
            finding = GitleaksFinding(
                fingerprint=fingerprint,
                rule_id=fd.get("RuleID", "unknown"),
                description=fd.get("Description"),
                match=fd.get("Match"),
                secret=fd.get("Secret"),
                start_line=fd.get("StartLine"),
                end_line=fd.get("EndLine"),
                start_column=fd.get("StartColumn"),
                end_column=fd.get("EndColumn"),
                entropy=fd.get("Entropy"),
                tags=fd.get("Tags"),
                file_path=rel,
                original_file=rel,
                file_name=os.path.basename(rel),
                server_name=repo.full_name,
                share_name=repo.full_name,
                server_path=rel,
                git_repo_id=repo.id,
                git_repo_guid=repo.guid,
                commit_hash=commit_hash,
                commit_author=(fd.get("Author") or fd.get("Email") or None),
                commit_date=_parse_leak_date(fd.get("Date")),
                # Data do leak = data do commit (fallback: agora).
                leak_date=_parse_leak_date(fd.get("Date")) or datetime.now(timezone.utc),
                decoded_claims=decoded_claims,
                scanned_at=datetime.now(timezone.utc),
                raw_data=fd,
            )
            db.add(finding)
            saved += 1
        if saved:
            await db.commit()
        return saved

    # ------------------------------------------------------------------
    async def _get_index_max_bytes(self, db) -> int:
        from database import AppSettings
        try:
            val = (await db.execute(
                select(AppSettings.value).where(AppSettings.key == "git_index_max_size_mb")
            )).scalar()
            return int(float(val)) * 1024 * 1024 if val else 2 * 1024 * 1024
        except Exception:  # noqa: BLE001
            return 2 * 1024 * 1024

    async def _extract_and_index(self, db, job, repo, clone_dir, has_history: bool = False) -> Tuple[int, int]:
        from database import GitRepoFile
        import opensearch_client

        max_text_bytes = await self._get_index_max_bytes(db)

        # Re-processamento idempotente: remove arquivos/índice de uma execução
        # anterior deste repo (ex.: job reenfileirado pelo watchdog/reboot) para
        # não acumular linhas duplicadas no DB nem docs duplicados no OpenSearch.
        # PRESERVA os logs de pipeline (source='pipeline') — eles têm coleta própria
        # e NÃO devem ser apagados por um clone/reindex do repositório.
        await db.execute(delete(GitRepoFile).where(
            GitRepoFile.repo_id == repo.id,
            or_(GitRepoFile.source.is_(None), GitRepoFile.source != "pipeline")))
        await db.commit()
        try:
            await asyncio.to_thread(opensearch_client.delete_repo, repo.guid)
        except Exception:  # noqa: BLE001
            pass

        if has_history:
            try:
                return await self._index_history(db, job, repo, clone_dir, max_text_bytes)
            except Exception as e:  # noqa: BLE001
                logger.error(
                    f"[git {repo.full_name}] falha ao indexar histórico ({e}); "
                    f"caindo para indexação do HEAD\n{traceback.format_exc()}"
                )
                # Limpa parcial e cai para o HEAD snapshot (preserva pipeline).
                await db.execute(delete(GitRepoFile).where(
                    GitRepoFile.repo_id == repo.id,
                    or_(GitRepoFile.source.is_(None), GitRepoFile.source != "pipeline")))
                await db.commit()
                try:
                    await asyncio.to_thread(opensearch_client.delete_repo, repo.guid)
                except Exception:  # noqa: BLE001
                    pass
                repo.history_indexed = False

        return await self._index_head_snapshot(db, job, repo, clone_dir, max_text_bytes)

    @staticmethod
    def _new_idx_ctx() -> dict:
        """Estado de indexação POR JOB (o worker é singleton e roda vários jobs
        em paralelo, então este estado NÃO pode viver em self)."""
        return {"total": 0, "batch": [], "indexed": 0}

    async def _flush_index(self, ctx):
        import opensearch_client
        if ctx["batch"]:
            n = await asyncio.to_thread(opensearch_client.bulk_index, list(ctx["batch"]))
            ctx["indexed"] += n
            ctx["batch"] = []

    def _queue_index_doc(self, ctx, repo, gf, rel, name, ext, mimetype, size, content, extra=None):
        # Se o conteúdo tiver JWTs, anexa os claims decodificados ao texto INDEXADO
        # (não ao conteúdo salvo no DB), para permitir busca pelo conteúdo dos claims.
        index_content = content
        try:
            import jwt_utils
            claims = jwt_utils.extract_and_decode_claims_text(content)
            if claims:
                index_content = f"{content}\n\n[JWT CLAIMS]\n{claims}"
        except Exception:  # noqa: BLE001
            pass
        doc = {
            "_id": f"{repo.guid}:{gf.id}",
            "repo_id": repo.id,
            "repo_guid": repo.guid,
            "repo_full_name": repo.full_name,
            "file_id": gf.id,
            "rel_path": rel,
            "name": name,
            "extension": ext or None,
            "mimetype": mimetype,
            "size": size,
            "content": index_content,
        }
        if extra:
            doc.update(extra)
        ctx["batch"].append(doc)

    # ------------------------------------------------------------------
    # Indexação do HEAD (working tree) — usada no modo raso/fallback.
    # ------------------------------------------------------------------
    async def _index_head_snapshot(self, db, job, repo, clone_dir, max_text_bytes) -> Tuple[int, int]:
        from database import GitRepoFile
        head_commit = await self._head_commit_info(clone_dir)
        ctx = self._new_idx_ctx()

        for root, dirs, files in os.walk(clone_dir):
            if ".git" in dirs:
                dirs.remove(".git")
            for fname in files:
                fpath = os.path.join(root, fname)
                try:
                    if os.path.islink(fpath):
                        continue
                    size = os.path.getsize(fpath)
                except OSError:
                    continue
                rel = os.path.relpath(fpath, clone_dir)
                ext = os.path.splitext(fname)[1].lower()
                mimetype = mimetypes.guess_type(fname)[0]
                sha1 = self._sha1(fpath)

                content, is_binary, cerr = await self._extract_text(fpath, ext, size, max_text_bytes)

                gf = GitRepoFile(
                    repo_id=repo.id, repo_guid=repo.guid, rel_path=rel, name=fname,
                    extension=ext or None, size=size, sha1=sha1, mimetype=mimetype,
                    is_binary=is_binary, content=content,
                    content_extracted=bool(content), content_error=cerr,
                    is_head=True,
                    commit_hash=(head_commit or {}).get("hash"),
                    commit_short=(head_commit or {}).get("short"),
                    branch=repo.default_branch,
                    author=(head_commit or {}).get("author"),
                    author_email=(head_commit or {}).get("email"),
                    commit_date=(head_commit or {}).get("date"),
                    change_type="M",
                )
                db.add(gf)
                await db.flush()
                ctx["total"] += 1

                if content:
                    gf.indexed = True
                    gf.indexed_at = datetime.now(timezone.utc)
                    self._queue_index_doc(
                        ctx, repo, gf, rel, fname, ext, mimetype, size, content,
                        extra={
                            "is_head": True,
                            "commit_hash": (head_commit or {}).get("hash"),
                            "branch": repo.default_branch,
                            "change_type": "M",
                        },
                    )

                if ctx["total"] % 200 == 0:
                    job.processed_files = ctx["total"]
                    job.total_files = ctx["total"]
                    await db.commit()
                    await self._flush_index(ctx)

        job.processed_files = ctx["total"]
        job.total_files = ctx["total"]
        await db.commit()
        await self._flush_index(ctx)
        return ctx["total"], ctx["indexed"]

    # ------------------------------------------------------------------
    # Indexação do HISTÓRICO completo (todas as branches/commits) — filecrawler-style.
    # ------------------------------------------------------------------
    async def _index_history(self, db, job, repo, clone_dir, max_text_bytes) -> Tuple[int, int]:
        from database import GitRepoFile
        from git_history import GitHistoryReader

        max_commits, max_versions = await self._history_limits(db)
        ctx = self._new_idx_ctx()

        reader = await asyncio.to_thread(GitHistoryReader, clone_dir)
        try:
            versions, meta = await asyncio.to_thread(
                reader.collect, max_commits, max_versions,
            )
            repo.commits_count = meta.get("commits_count")
            repo.branches_count = meta.get("branches_count")
            logger.info(
                f"[git {repo.full_name}] histórico: {len(versions)} versões de arquivo em "
                f"{meta.get('commits_count')} commits / {meta.get('branches_count')} branches"
            )

            for v in versions:
                mimetype = mimetypes.guess_type(v.name)[0]
                data = None
                content = None
                is_binary = False
                cerr = None
                sha1 = None

                if v.extension in SKIP_BINARY_EXTS:
                    is_binary = True
                else:
                    data = await asyncio.to_thread(reader.read_blob, v.blob_sha)
                    if data is None:
                        cerr = "blob_unreadable"
                    else:
                        sha1 = hashlib.sha1(data).hexdigest()
                        content, is_binary, cerr = await self._extract_text_bytes(
                            v.name, v.extension, data, max_text_bytes,
                        )

                gf = GitRepoFile(
                    repo_id=repo.id, repo_guid=repo.guid, rel_path=v.rel_path, name=v.name,
                    extension=v.extension, size=v.size, sha1=sha1, mimetype=mimetype,
                    is_binary=is_binary, content=content,
                    content_extracted=bool(content), content_error=cerr,
                    blob_sha=v.blob_sha,
                    commit_hash=v.commit_hash, commit_short=v.commit_short,
                    branch=v.branch, author=v.author, author_email=v.author_email,
                    commit_date=v.commit_date, change_type=v.change_type, is_head=v.is_head,
                )
                db.add(gf)
                await db.flush()
                ctx["total"] += 1

                if content:
                    gf.indexed = True
                    gf.indexed_at = datetime.now(timezone.utc)
                    self._queue_index_doc(
                        ctx, repo, gf, v.rel_path, v.name, v.extension, mimetype, v.size, content,
                        extra={
                            "is_head": v.is_head,
                            "commit_hash": v.commit_hash,
                            "branch": v.branch,
                            "author": v.author,
                            "commit_date": v.commit_date.isoformat() if v.commit_date else None,
                            "change_type": v.change_type,
                            "blob_sha": v.blob_sha,
                        },
                    )

                if ctx["total"] % 200 == 0:
                    job.processed_files = ctx["total"]
                    job.total_files = ctx["total"]
                    await db.commit()
                    await self._flush_index(ctx)
        finally:
            await asyncio.to_thread(reader.close)

        job.processed_files = ctx["total"]
        job.total_files = ctx["total"]
        await db.commit()
        await self._flush_index(ctx)
        return ctx["total"], ctx["indexed"]

    async def _head_commit_info(self, clone_dir) -> Optional[dict]:
        """Metadados do commit HEAD (hash/autor/data), para o snapshot sem histórico."""
        try:
            fmt = "%H%x00%h%x00%an%x00%ae%x00%aI"
            proc = await asyncio.create_subprocess_exec(
                "git", "-C", clone_dir, "log", "-1", f"--format={fmt}",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out, _ = await proc.communicate()
            parts = out.decode("utf-8", "replace").strip().split("\x00")
            if len(parts) >= 5:
                return {
                    "hash": parts[0] or None,
                    "short": parts[1] or None,
                    "author": parts[2] or None,
                    "email": parts[3] or None,
                    "date": _parse_leak_date(parts[4]),
                }
        except Exception:  # noqa: BLE001
            pass
        return None

    @staticmethod
    def _sha1(path) -> Optional[str]:
        try:
            h = hashlib.sha1()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    h.update(chunk)
            return h.hexdigest()
        except Exception:  # noqa: BLE001
            return None

    async def _extract_text(self, fpath, ext, size, max_text_bytes) -> Tuple[Optional[str], bool, Optional[str]]:
        """Returns (content, is_binary, error)."""
        if ext in SKIP_BINARY_EXTS:
            return None, True, None

        # Documentos -> Tika/OCR
        if ext in OCR_DOC_EXTS:
            if size > OCR_MAX_BYTES:
                return None, True, "too_large_for_ocr"
            try:
                from ocr_service import process_file_ocr
                content, _meta, err = await process_file_ocr(fpath)
                if content:
                    return content.strip() or None, False, None
                return None, True, err
            except Exception as e:  # noqa: BLE001
                return None, True, str(e)[:200]

        # Tentar como texto
        try:
            with open(fpath, "rb") as f:
                head = f.read(8192)
            if b"\x00" in head:
                return None, True, None
            if size > max_text_bytes:
                return None, False, "too_large"
            with open(fpath, "rb") as f:
                raw = f.read()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("utf-8", "replace")
            return (text if text.strip() else None), False, None
        except Exception as e:  # noqa: BLE001
            return None, True, str(e)[:200]

    async def _extract_text_bytes(self, name, ext, data: bytes, max_text_bytes) -> Tuple[Optional[str], bool, Optional[str]]:
        """Versão de _extract_text para um blob de histórico (bytes em memória).
        Retorna (content, is_binary, error)."""
        if ext in SKIP_BINARY_EXTS:
            return None, True, None
        size = len(data)

        # Documentos -> Tika/OCR (precisa de um arquivo em disco)
        if ext in OCR_DOC_EXTS:
            if size > OCR_MAX_BYTES:
                return None, True, "too_large_for_ocr"
            tmp_path = None
            try:
                from ocr_service import process_file_ocr
                with tempfile.NamedTemporaryFile(delete=False, suffix=(ext or "")) as tf:
                    tf.write(data)
                    tmp_path = tf.name
                content, _meta, err = await process_file_ocr(tmp_path)
                if content:
                    return content.strip() or None, False, None
                return None, True, err
            except Exception as e:  # noqa: BLE001
                return None, True, str(e)[:200]
            finally:
                if tmp_path:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

        # Tratar como texto
        if b"\x00" in data[:8192]:
            return None, True, None
        if size > max_text_bytes:
            return None, False, "too_large"
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("utf-8", "replace")
        return (text if text.strip() else None), False, None


def get_git_clone_worker() -> GitCloneWorker:
    global _git_clone_worker
    if _git_clone_worker is None:
        _git_clone_worker = GitCloneWorker()
    return _git_clone_worker


async def start_git_clone_worker():
    await get_git_clone_worker().start()


async def stop_git_clone_worker():
    await get_git_clone_worker().stop()
