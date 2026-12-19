# ShadowIndex — Convenções

## Frontend (React)

- **Largura total e margens consistentes**: toda página em `frontend/src/pages/`
  deve usar a largura inteira do canvas e as mesmas margens das telas existentes
  (ex.: Servers, Advanced Search). O `<main>` do `Layout.js` **já aplica `p-6`**,
  então a raiz da página NÃO deve adicionar o próprio `p-6`/`px-*` nem `w-full`
  nem container centralizado (`max-w-*` + `mx-auto`) — isso dobra a margem. Use
  a raiz como `className="space-y-6"` (igual ao Servers). Telas full-bleed tipo
  browser (ServerBrowser/GitRepoBrowser) usam `h-[calc(100vh-120px)] flex flex-col`.
  `max-w-*` em blocos de texto/tooltip internos é permitido.

## Versionamento

- O arquivo **`/VERSION`** na raiz é a **fonte autoritativa** da versão
  (`MAJOR.MINOR.REVISION`). Todos os módulos internos derivam dele: o backend lê
  `backend/VERSION` em runtime (`backend/version.py`) e o frontend importa
  `@/version` (`frontend/src/version.js`). **Nunca** escreva a versão à mão nesses
  arquivos derivados nem em `frontend/package.json` — eles são gerados.
- **Regra: todo commit DEVE aumentar o `REVISION`** (3º segmento, **sem limite de
  teto**: 2.0.1 → 2.0.2 → … → 2.0.173 …). Use `scripts/version.sh bump`, que
  incrementa o `/VERSION` e **propaga** para os módulos (backend/VERSION,
  frontend/src/version.js, frontend/package.json). O hook `.githooks/pre-commit`
  faz isso automaticamente em cada commit — ative uma vez por checkout com
  `git config core.hooksPath .githooks`. Sem o hook, rode o bump manualmente
  **antes** de cada commit e inclua os arquivos gerados no mesmo commit.

## Deploy (stack prod, docker-compose.yml)

- O **`docker-compose.yml` de produção consome imagens pré-buildadas do Docker
  Hub** (`m4v3r1ckbr/shadowindex-backend` e `m4v3r1ckbr/shadowindex-nginx`), NÃO
  builda localmente. A tag é escolhida por `APP_VERSION` no `.env` (default
  `latest`). Para rodar/testar com build local use `docker-compose.dev.yml`
  (que mantém as seções `build:`).
- As imagens são publicadas pelo workflow **`.github/workflows/docker-publish.yml`**,
  disparado quando uma **release do GitHub é publicada** (ou manualmente pela aba
  Actions). Ele aplica as tags `<VERSION>` (de `/VERSION`), a tag git da release e
  `latest`. O **frontend** já vem embutido na imagem **nginx** (`nginx/Dockerfile`,
  stage builder) e a **versão do backend** vem embutida via `backend/VERSION`.
  Pré-requisito: secrets `DOCKERHUB_USERNAME` e `DOCKERHUB_TOKEN` no repositório.
- Fluxo para publicar mudanças: bump do `/VERSION` (hook/`scripts/version.sh`) →
  commit/push → **criar uma release** (o pipeline builda e publica). No servidor:
  `docker compose pull` + `docker compose up -d`.
- Depois de recriar o **backend**, **reinicie o nginx** (`docker compose restart
  nginx`) — ele cacheia o IP do upstream no startup e passa a servir 502 até
  reiniciar.
