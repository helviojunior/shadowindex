"""Versão única do ShadowIndex.

A fonte autoritativa é o arquivo /VERSION na raiz do projeto. Em build, o
scripts/version.sh propaga uma cópia para backend/VERSION (dentro do contexto de
build do backend), lida aqui em runtime. Fallback para a cópia na raiz (dev) e,
por fim, uma constante, para nunca quebrar.
"""
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _read_version() -> str:
    for p in (_HERE / "VERSION", _HERE.parent / "VERSION"):
        try:
            v = p.read_text(encoding="utf-8").strip()
            if v:
                return v
        except Exception:  # noqa: BLE001
            pass
    return "0.0.0"


APP_VERSION = _read_version()
