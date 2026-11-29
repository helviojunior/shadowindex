"""
OpenSearch client for the GIT module.

Indexes the textual content of cloned repository files so they can be searched
quickly (with highlighting). Degrades gracefully: if OpenSearch is unreachable
the worker keeps going and the ILIKE fallback in git_routes still works.

Índice-por-objeto
-----------------
Cada repositório tem o SEU próprio índice: ``idx_<guid>_repo`` (guid = id interno
do DB). As buscas textuais varrem TODOS os índices via o padrão ``idx_*`` (pega
repos e, no futuro, servers com a mesma estrutura). Vantagem: excluir um objeto
é só apagar o índice dele (``indices.delete``), operação O(1) no servidor em vez
de um ``delete_by_query`` varrendo um índice gigante compartilhado.

Transição: o índice legado único (``shadowindex-git``) continua sendo incluído
nas buscas enquanto existir; conforme os repos são reprocessados, seus docs
migram para o índice próprio e são removidos do legado.
"""
import os
import logging
from typing import Optional, List, Dict, Any

logger = logging.getLogger(__name__)

OPENSEARCH_URL = os.environ.get("OPENSEARCH_URL", "").strip()

# Índice legado único (pré índice-por-objeto). Mantido só para leitura/limpeza
# durante a transição; nada novo é escrito nele.
LEGACY_GIT_INDEX = "shadowindex-git"

# Padrão que casa TODOS os índices de objetos (repos e, no futuro, servers).
ALL_PATTERN = "idx_*"

_client = None
# Cache de índices já garantidos nesta instância (evita exists() repetido).
_ready_indices: set = set()

INDEX_MAPPING = {
    "settings": {
        "index": {
            "number_of_shards": 1,
            "number_of_replicas": 0,
        }
    },
    "mappings": {
        "properties": {
            "repo_id": {"type": "integer"},
            "repo_guid": {"type": "keyword"},
            "repo_full_name": {"type": "keyword"},
            "file_id": {"type": "integer"},
            "rel_path": {"type": "text", "fields": {"raw": {"type": "keyword", "ignore_above": 1024}}},
            "name": {"type": "text", "fields": {"raw": {"type": "keyword", "ignore_above": 512}}},
            "extension": {"type": "keyword"},
            "mimetype": {"type": "keyword"},
            "size": {"type": "long"},
            "content": {"type": "text"},
            # Versionamento por commit (indexação de histórico)
            "commit_hash": {"type": "keyword"},
            "commit_short": {"type": "keyword"},
            "branch": {"type": "keyword"},
            "author": {"type": "keyword"},
            "commit_date": {"type": "date"},
            "change_type": {"type": "keyword"},
            "blob_sha": {"type": "keyword"},
            "is_head": {"type": "boolean"},
        }
    },
}


def is_enabled() -> bool:
    return bool(OPENSEARCH_URL)


def repo_index_name(guid: str) -> str:
    """Nome do índice de um repositório. OpenSearch exige nome minúsculo."""
    return f"idx_{str(guid).lower()}_repo"


def server_index_name(guid: str) -> str:
    """Nome do índice de um server (reservado p/ uso futuro; usado na exclusão)."""
    return f"idx_{str(guid).lower()}_server"


def get_client():
    """Lazily build the OpenSearch client. Returns None if disabled/unavailable."""
    global _client
    if not OPENSEARCH_URL:
        return None
    if _client is not None:
        return _client
    try:
        from opensearchpy import OpenSearch
        _client = OpenSearch(
            hosts=[OPENSEARCH_URL],
            http_compress=True,
            use_ssl=OPENSEARCH_URL.startswith("https"),
            verify_certs=False,
            ssl_show_warn=False,
            timeout=30,
            max_retries=2,
            retry_on_timeout=True,
        )
        return _client
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[opensearch] could not create client: {e}")
        return None


def ensure_index() -> bool:
    """Checagem de conectividade no startup. Com índice-por-objeto não há um índice
    global a criar — cada índice nasce sob demanda em ensure_repo_index(). Mantida
    para compatibilidade com o startup do server."""
    client = get_client()
    if client is None:
        return False
    try:
        client.cluster.health(request_timeout=5)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[opensearch] connectivity check failed: {e}")
        return False


def ensure_repo_index(guid: str) -> Optional[str]:
    """Garante o índice ``idx_<guid>_repo`` (cria com mapping se faltar).
    Retorna o nome do índice, ou None se indisponível."""
    idx = repo_index_name(guid)
    if idx in _ready_indices:
        return idx
    client = get_client()
    if client is None:
        return None
    try:
        if not client.indices.exists(index=idx):
            client.indices.create(index=idx, body=INDEX_MAPPING)
            logger.info(f"[opensearch] created index {idx}")
        _ready_indices.add(idx)
        return idx
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[opensearch] ensure_repo_index({idx}) failed: {e}")
        return None


def health() -> Dict[str, Any]:
    """Return a small health dict for status endpoints."""
    if not OPENSEARCH_URL:
        return {"enabled": False, "available": False, "status": "disabled"}
    client = get_client()
    if client is None:
        return {"enabled": True, "available": False, "status": "unavailable"}
    try:
        h = client.cluster.health()
        return {
            "enabled": True,
            "available": True,
            "status": h.get("status", "unknown"),
            "url": OPENSEARCH_URL,
        }
    except Exception as e:  # noqa: BLE001
        return {"enabled": True, "available": False, "status": "error", "error": str(e)}


def bulk_index(docs: List[Dict[str, Any]]) -> int:
    """Index a list of file documents. Cada doc traz 'repo_guid' e é roteado para o
    índice próprio do repo (idx_<guid>_repo), criado sob demanda. Each doc may carry
    a unique '_id'. Returns the number of successfully indexed docs (0 on failure)."""
    if not docs:
        return 0
    client = get_client()
    if client is None:
        return 0
    try:
        from opensearchpy import helpers
        actions = []
        ensured: set = set()
        for d in docs:
            guid = d.get("repo_guid")
            if not guid:
                # Sem repo_guid não há como rotear; ignora (não deveria ocorrer).
                continue
            idx = repo_index_name(guid)
            if idx not in ensured:
                if ensure_repo_index(guid) is None:
                    return 0
                ensured.add(idx)
            doc_id = d.pop("_id", None)
            action = {"_op_type": "index", "_index": idx, "_source": d}
            if doc_id is not None:
                action["_id"] = doc_id
            actions.append(action)
        if not actions:
            return 0
        success, errors = helpers.bulk(client, actions, stats_only=False, raise_on_error=False)
        if errors:
            logger.warning(f"[opensearch] bulk had {len(errors)} errors (indexed {success})")
        return success
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[opensearch] bulk_index failed: {e}")
        return 0


def delete_index(name: str) -> bool:
    """Apaga um índice pelo nome (best-effort, ignora 404)."""
    client = get_client()
    if client is None:
        return False
    try:
        client.indices.delete(index=name, ignore=[404])
        _ready_indices.discard(name)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[opensearch] delete_index({name}) failed: {e}")
        return False


def delete_repo(repo_guid: str) -> bool:
    """Remove TODO o conteúdo indexado de um repo: apaga o índice próprio
    (idx_<guid>_repo) e, durante a transição, também remove os docs do índice
    legado por query. Idempotente."""
    client = get_client()
    if client is None:
        return False
    ok = delete_index(repo_index_name(repo_guid))
    # Limpeza do legado (se ainda existir): remove docs deste repo.
    try:
        client.delete_by_query(
            index=LEGACY_GIT_INDEX,
            body={"query": {"term": {"repo_guid": repo_guid}}},
            ignore=[404],
            refresh=True,
        )
    except Exception:  # noqa: BLE001
        pass
    return ok


def _search_targets(repo_guid: Optional[str]) -> List[str]:
    """Índices a consultar. Para um repo específico, o índice dele + legado
    (filtrado por repo_guid). Caso geral: todos (idx_*) + legado."""
    if repo_guid:
        return [repo_index_name(repo_guid), LEGACY_GIT_INDEX]
    return [ALL_PATTERN, LEGACY_GIT_INDEX]


def search_content(
    query: str,
    repo_guid: Optional[str] = None,
    size: int = 50,
    highlight: bool = True,
) -> Optional[Dict[str, Any]]:
    """Full-text search over indexed file content (todos os índices idx_* + legado).
    Returns a dict {total, hits:[...]} or None if OpenSearch is unavailable
    (caller should fall back to ILIKE)."""
    client = get_client()
    if client is None:
        return None
    must = [{
        "multi_match": {
            "query": query,
            "fields": ["content", "name^2", "rel_path"],
            "type": "best_fields",
        }
    }]
    filt = []
    if repo_guid:
        # Com o índice legado ainda incluído, mantém o filtro por repo_guid para
        # não vazar docs de outros repos que ainda estejam no legado.
        filt.append({"term": {"repo_guid": repo_guid}})
    body: Dict[str, Any] = {
        "size": size,
        "query": {"bool": {"must": must, "filter": filt}},
        "_source": ["repo_id", "repo_guid", "repo_full_name", "rel_path", "name", "extension",
                    "file_id", "commit_hash", "commit_short", "branch", "change_type", "is_head"],
    }
    if highlight:
        body["highlight"] = {
            "fields": {"content": {"fragment_size": 160, "number_of_fragments": 3}},
            "pre_tags": ["<mark>"],
            "post_tags": ["</mark>"],
        }
    try:
        res = client.search(
            index=",".join(_search_targets(repo_guid)),
            body=body,
            ignore_unavailable=True,
            allow_no_indices=True,
        )
        hits = []
        for h in res.get("hits", {}).get("hits", []):
            src = h.get("_source", {})
            hits.append({
                "repo_id": src.get("repo_id"),
                "repo_guid": src.get("repo_guid"),
                "repo_full_name": src.get("repo_full_name"),
                "rel_path": src.get("rel_path"),
                "name": src.get("name"),
                "extension": src.get("extension"),
                "file_id": src.get("file_id"),
                "commit_hash": src.get("commit_hash"),
                "commit_short": src.get("commit_short"),
                "branch": src.get("branch"),
                "change_type": src.get("change_type"),
                "is_head": src.get("is_head"),
                "score": h.get("_score"),
                "highlights": h.get("highlight", {}).get("content", []),
            })
        total = res.get("hits", {}).get("total", {})
        total_val = total.get("value") if isinstance(total, dict) else total
        return {"total": total_val or 0, "hits": hits, "backend": "opensearch"}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[opensearch] search_content failed: {e}")
        return None
