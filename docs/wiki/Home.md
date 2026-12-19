# ShadowIndex

**Enterprise Data Discovery & Credential Intelligence Platform** — descoberta de
dados em shares SMB, OCR/indexação, detecção de *leaks*, exploração de Active
Directory e execução de queries em bancos de dados, com **armazenamento local
para visualização offline**.

🌐 **Idioma / Language:** **Português** · [English](#english)

---

## Português

Guia de uso, uma página por funcionalidade:

| Funcionalidade | Descrição |
|----------------|-----------|
| [Dashboard](Dashboard-PT) | Visão geral e métricas |
| [Servidores](Servidores-PT) | Inventário de servidores, risco, leaks, shares |
| [GIT](GIT-PT) | Buscar no GitHub, clonar, varrer e indexar repositórios |
| [Arquivos](Arquivos-PT) | Navegar shares, visualizar conteúdo, OCR e offline |
| [Credenciais](Credenciais-PT) | Usuário/senha, NTLM, Kerberos, token, SSH |
| [Proxy Servers](Proxy-Servers-PT) | SOCKS5 (Proxychains) e HTTP |
| [AD Explorer](AD-Explorer-PT) | Domínios e árvore do Active Directory |
| [Leaks](Leaks-PT) | Detecção de secrets/credenciais (GitLeaks) |
| [SQL](SQL-PT) | Conexões e enumeração de bancos de dados |
| [Configurações](Configuracoes-PT) | Aparência, downloads, OCR e mais |

### Começando

O ShadowIndex roda a partir de **imagens pré-buildadas publicadas no Docker Hub**
(`m4v3r1ckbr/shadowindex-backend` e `m4v3r1ckbr/shadowindex-nginx`), então **não
é preciso clonar o repositório** — baixe apenas o compose e seus arquivos de
configuração para um diretório de trabalho e suba a stack:

```bash
mkdir -p shadowindex && cd shadowindex

BASE="https://raw.githubusercontent.com/helviojunior/shadowindex/main"
curl -fsSLO "$BASE/docker-compose.yml"   # stack (imagens pré-buildadas do Docker Hub)
curl -fsSLO "$BASE/.env"                 # COMPOSE_PROJECT_NAME, WEB_PORT, APP_VERSION
curl -fsSLO "$BASE/tika-config.xml"      # configuração do OCR (Apache Tika)

docker compose up -d        # http://localhost:3000
```

> O `docker compose up -d` baixa as imagens do Docker Hub (tag `latest` por
> padrão; fixe uma release com `APP_VERSION` no `.env`). Para atualizar depois:
> `docker compose pull && docker compose up -d`.

---

## English

Usage guide, one page per feature:

| Feature | Description |
|---------|-------------|
| [Dashboard](Dashboard-EN) | Overview and metrics |
| [Servers](Servers-EN) | Server inventory, risk, leaks, shares |
| [GIT](GIT-EN) | Search GitHub, clone, scan and index repositories |
| [Files](Files-EN) | Browse shares, view content, OCR and offline |
| [Credentials](Credentials-EN) | User/password, NTLM, Kerberos, token, SSH |
| [Proxy Servers](Proxy-Servers-EN) | SOCKS5 (Proxychains) and HTTP |
| [AD Explorer](AD-Explorer-EN) | Active Directory domains and tree |
| [Leaks](Leaks-EN) | Secret/credential detection (GitLeaks) |
| [SQL](SQL-EN) | Database connections and enumeration |
| [Settings](Settings-EN) | Appearance, downloads, OCR and more |

### Getting started

ShadowIndex runs from **pre-built images published on Docker Hub**
(`m4v3r1ckbr/shadowindex-backend` and `m4v3r1ckbr/shadowindex-nginx`), so there
is **no need to clone the repository** — just download the compose file and its
config into a working directory and start the stack:

```bash
mkdir -p shadowindex && cd shadowindex

BASE="https://raw.githubusercontent.com/helviojunior/shadowindex/main"
curl -fsSLO "$BASE/docker-compose.yml"   # stack (pre-built Docker Hub images)
curl -fsSLO "$BASE/.env"                 # COMPOSE_PROJECT_NAME, WEB_PORT, APP_VERSION
curl -fsSLO "$BASE/tika-config.xml"      # OCR (Apache Tika) config

docker compose up -d        # http://localhost:3000
```

> `docker compose up -d` pulls the images from Docker Hub (tag `latest` by
> default; pin a release with `APP_VERSION` in `.env`). To update later:
> `docker compose pull && docker compose up -d`.

> As telas desta Wiki usam dados **fictícios** (domínio `tests.local`). /
> The screens in this Wiki use **fictitious** data (`tests.local` domain).
