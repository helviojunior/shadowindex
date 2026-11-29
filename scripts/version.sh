#!/usr/bin/env bash
# ------------------------------------------------------------------------------
# Fonte autoritativa de versão do ShadowIndex.
#
# O arquivo /VERSION na raiz é a ÚNICA fonte de verdade. Todos os módulos internos
# derivam dele (backend e frontend) via este script, que PROPAGA o valor para os
# contextos de build (backend/ e frontend/) — necessário porque o compose builda
# o backend com contexto ./backend e o frontend copia apenas frontend/.
#
# Uso:
#   scripts/version.sh bump    # incrementa o revision (3º segmento, sem teto) e propaga
#   scripts/version.sh sync    # apenas propaga o VERSION atual para os módulos
#   scripts/version.sh print   # imprime a versão atual
#
# Formato: MAJOR.MINOR.REVISION  (o REVISION é um contador que só cresce)
# ------------------------------------------------------------------------------
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION_FILE="$ROOT/VERSION"

read_version() {
  [ -f "$VERSION_FILE" ] || { echo "0.0.0" > "$VERSION_FILE"; }
  tr -d '[:space:]' < "$VERSION_FILE"
}

bump_revision() {
  local v major minor rev
  v="$(read_version)"
  major="${v%%.*}"
  rev="${v##*.}"
  minor="${v#*.}"; minor="${minor%.*}"
  # Guarda contra formatos inesperados.
  [[ "$major" =~ ^[0-9]+$ ]] || major=0
  [[ "$minor" =~ ^[0-9]+$ ]] || minor=0
  [[ "$rev"   =~ ^[0-9]+$ ]] || rev=0
  rev=$((rev + 1))          # sem limite de teto
  printf '%s.%s.%s\n' "$major" "$minor" "$rev" > "$VERSION_FILE"
}

propagate() {
  local v; v="$(read_version)"

  # Cópia dentro do contexto de build do backend (lida em runtime por version.py).
  printf '%s\n' "$v" > "$ROOT/backend/VERSION"

  # Módulo de versão do frontend (importado pelo app; fica no contexto frontend/).
  printf "// GERADO automaticamente por scripts/version.sh — NÃO editar à mão.\nexport const APP_VERSION = '%s';\n" "$v" \
    > "$ROOT/frontend/src/version.js"

  # package.json do frontend (campo version).
  python3 - "$ROOT/frontend/package.json" "$v" <<'PY'
import json, sys
path, ver = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as f:
    data = json.load(f)
data["version"] = ver
with open(path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2, ensure_ascii=False)
    f.write("\n")
PY

  echo "$v"
}

cmd="${1:-print}"
case "$cmd" in
  bump)  bump_revision; propagate >/dev/null; echo "ShadowIndex -> $(read_version)";;
  sync)  propagate >/dev/null; echo "ShadowIndex -> $(read_version)";;
  print) read_version;;
  *) echo "uso: $0 {bump|sync|print}" >&2; exit 2;;
esac
