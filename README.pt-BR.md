[English](README.md) · Português (Brasil)
---

# Grafo Concierge (Núcleo V4)

**Servidor Open-Source e Local-First de Memória de Longo Prazo (LTM), Busca Híbrida e Governança MCP para Agentes de IA e IDEs**

[![Licença MIT](https://img.shields.io/badge/Licen%C3%A7a-MIT-green.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![Protocolo MCP](https://img.shields.io/badge/Protocolo-MCP-purple.svg)](https://modelcontextprotocol.io/)
[![Ferramentas MCP](https://img.shields.io/badge/Ferramentas%20MCP-31-blue.svg)](docs-grafo-concierge/README.md)
[![Testes Aprovados](https://img.shields.io/badge/Testes-486%20Aprovados-brightgreen.svg)](tests/)

O Grafo Concierge é um servidor local-first de memória e grafo AST poliglota baseado no **Model Context Protocol (MCP)** que fornece a assistentes de código (Cursor, Claude Desktop e agentes autônomos) memória persistente de projetos, busca híbrida, esqueleto arquitetural `$0` no wakeup, rastreamento recursivo de chamadas, checkpoints duráveis de agentes e governança progressiva de menor privilégio — apoiado em **SQLite WAL (com FTS5)** e armazenamento vetorial plugável (**ChromaDB** por padrão, **Qdrant** opcional).

> **Nota sobre a Consolidação do Núcleo V4:** Módulos experimentais de iterações anteriores foram movidos para quarentena em [`archive/v4-experimental/`](archive/v4-experimental/) para manter o núcleo ativo da V4 enxuto, determinístico e auditado.

---

## Recursos do Núcleo Ativo (V4.3)

1. **Grafo Relacional em SQLite WAL + FTS5 (`storage/`)**: Armazena projetos, nós de código, arestas `calls`/`imports` com chave primária composta (schema `4.0.0`), fatos semânticos com isolamento nativo `scope_type="project"` chaveado por `project_uuid`, commits de memória e checkpoints duráveis (`agent_checkpoints`) em banco SQLite local com WAL e busca textual FTS5.
2. **Busca Híbrida Tri-Sinal v4 (`core/hybrid_search.py`)**: Combina similaridade vetorial densa (`sentence-transformers` + ChromaDB/Qdrant), pontuação lexical SQLite FTS5 BM25 e sinais topológicos/de recência com escopo estrito por projeto/ala, filtragem de vetores órfãos em tempo de consulta e filtro `node_types` em `concierge_search` (ex.: `["CLASS", "FUNCTION", "METHOD"]`).
3. **AST Poliglota Opcional e Ingestão Retomável 100% Local (`ingestion/`, `services/janitor.py`)**: A instalação base analisa Python nativamente; instale `pip install "concierge-graph[ast]"` para suporte `tree-sitter` poliglota em **Python, TypeScript/JavaScript/TSX, Go e Rust** com arestas `calls` + `imports` e `parse_quality` explícito (`AST`, `STRUCTURED`, `DEGRADED`). O `concierge_mine` executa sem chamadas externas de LLM por padrão (`summarize=False`), grava SQLite primeiro, processa embeddings em sub-lotes com `time_budget_seconds` (`90s` padrão no MCP) e retoma automaticamente se retornar `status: "partial"`; sumarização LLM explícita via `concierge summarize`.
4. **Esqueleto AST `$0`, Wakeup Cross-Chat & *Write-Back* de Resumos (`core/middleware.py`, `interface/mcp_server.py`)**: `concierge_wakeup` retorna `ast_skeleton` determinístico (`$0`, `< 300 tokens`) com os módulos indexados e símbolos centrais por `call_in_degree`, e suporta operação cross-chat: sem `project_uuid`, opera em modo global retornando `active_projects` e resultados `PUBLIC`-only para `focus_query`; em modo projeto, aceita `include_global`, `focus_query` e `token_budget` com poda determinística. A higiene bi-temporal `$0` usa `supersedes_fact_id` e revogação via `concierge_feedback(..., revoke=True)`. O `concierge_commit` suporta hand-offs de sessão (`source_client`, `decisions`, `discarded`, `next_steps`) e `node_summaries` opcionais para atualizar resumos de nós em SQLite + FTS5 sem API externa.
5. **AX Nativa no MCP e Observabilidade (`interface/mcp_server.py`)**: Envia `instructions` nativo no handshake MCP, resolve projetos por UUID ou `folder_name` em `concierge_wakeup`, `concierge_commit`, `concierge_resume` e `concierge_status`, e expõe `governance`, `vector_store` e `llm` em `concierge_status`.
6. **GraphRAG Recursivo de Cadeia de Chamadas (`core/graph_rag.py`)**: Percorre dependências multi-hop `calls` na tabela `edges` via CTEs `WITH RECURSIVE` protegidas por guarda de ciclo delimitada por pipes (`|node|`).
7. **Checkpoints Duráveis de Agentes com Posse Persistente (`core/checkpointer.py`)**: Persiste e recupera dicionários de estado de agentes em `agent_checkpoints` via `agent_save_checkpoint`, `agent_get_checkpoint` e `agent_list_checkpoints`, com resolução estrita de argumentos, detecção de JSON corrompido e verificação de posse por `owner_hash` SHA-256 (`GRAFO_AGENT_TOKEN` em `stdio`, ou `X-Grafo-Agent-Token` em HTTP/SSE estritamente desacoplado de `Authorization: Bearer`, com fallback efêmero por `ServerSession`).
8. **Governança MCP de Menor Privilégio & Perfis de Ferramentas (`core/mcp_governor.py`)**: Classifica todas as **31 ferramentas MCP vivas** em 3 estados (**18 `READ_ONLY` em `PLANNING` / 29 ferramentas em `EXECUTION` / 31 ferramentas em `MAINTENANCE`**), iniciando em `PLANNING` (`GRAFO_DEFAULT_STATE`) como teto de privilégio (`max_state`). A variável opcional `GRAFO_TOOL_PROFILE` restringe as ferramentas expostas e executáveis para `full` (padrão: 18/29/31), `brain` (6/12/12) ou `code` (11/18/18) em `PLANNING`/`EXECUTION`/`MAINTENANCE`. As sessões são vinculadas ao transporte no servidor (`WeakKeyDictionary`), argumentos extras não declarados são rejeitados e tanto `list_tools` (`ListToolsRequest`) quanto a execução aplicam filtragem *fail-closed* de governança e de perfil.
9. **Neutralidade de Domínio e Modo Lightweight**: As alas de projetos são strings livres (`tests/test_domain_neutrality_guard.py`). Defina `GRAFO_LIGHTWEIGHT_MODE=true` para operar com SQLite FTS5 BM25 (**~86 MB de RSS** medidos no benchmark reproduzível `lightweight`) sem carga vetorial, e o `LLMAdapter` opera com **custo zero** (`is_enabled=False`) quando nenhuma chave está configurada ou com `GRAFO_LLM_MODEL=none`.

---

## Visão Geral da Arquitetura

```
    ┌───────────────────────────┐      ┌───────────────────────────┐
    │      Cursor / Windsurf    │      │       Claude Desktop      │
    └─────────────┬─────────────┘      └─────────────┬─────────────┘
                  │                                  │
                  │     MCP (stdio padrão / SSE)     │
                  └─────────────────┬────────────────┘
                                    │
                                    ▼
                     ┌─────────────────────────────┐      ┌─────────────────────┐
                     │ Servidor MCP Grafo Concierge│      │   CLI concierge     │
                     │ concierge-mcp (Porta 8000)  │      │  (11 subcomandos)   │
                     └──────────────┬──────────────┘      └──────────┬──────────┘
                                    │                                │
                                    └───────────────┬────────────────┘
                                                    ▼
                                     ┌──────────────────────────────┐
                                     │   Fachada GrafoConcierge     │
                                     │   + MCPToolGovernor (31)     │
                                     └──────────────┬───────────────┘
                                                    ▼
                                     ┌──────────────────────────────┐
                                     │  SQLite WAL/FTS5 + ChromaDB  │
                                     │  (ou Qdrant opcional)        │
                                     └──────────────────────────────┘
```

---

## Início Rápido

### Instalação Rápida (`v4.3.0`)

> **Status de Release e PyPI:** A versão `4.3.0` sucede os lançamentos `v4.2.2`, `v4.2.1` e `v4.2.0` (que sucederam `v4.1.1` e `v4.1.0`, substituindo a versão legada `v3.8.2` no PyPI e a tag pré-auditoria `V4.0.0` no GitHub).

1. **Instalar via pip (ou a partir do código-fonte em modo editável):**
   ```bash
   # Instalação base do pacote (AST Python nativo):
   pip install concierge-graph

   # Com suporte AST poliglota opcional (Python, TS/JS/TSX, Go, Rust):
   pip install "concierge-graph[ast]"

   # Ou em modo editável a partir da fonte:
   git clone https://github.com/LuisinTheLegend/ConciergeGraph.git
   cd ConciergeGraph
   python -m venv .venv
   # Linux / macOS: source .venv/bin/activate
   # Windows PowerShell: .venv\Scripts\Activate.ps1
   pip install --upgrade pip
   pip install -e .
   ```
   Para desenvolvimento e execução de testes (ou via `pip install -r requirements-dev.txt`; `requirements.txt` contém apenas dependências de produção):
   ```bash
   pip install -e ".[dev]"
   ```

2. **Configurar variáveis de ambiente (`.env`):**
   ```bash
   cp .env.example .env
   ```
   Configuração mínima local-first (custo zero de LLM sem chave configurada; modo `PLANNING` somente leitura por padrão):
   ```env
   GRAFO_LLM_MODEL=none
   GRAFO_TRANSPORT=stdio
   GRAFO_DEFAULT_STATE=PLANNING   # 18 READ_ONLY / 29 EXECUTION / 31 MAINTENANCE; use EXECUTION para liberar register/mine/commit/gravações
   GRAFO_TOOL_PROFILE=full        # full (18/29/31) | brain (6/12/12) | code (11/18/18) em PLANNING/EXECUTION/MAINTENANCE
   GRAFO_DB_PATH=./data/concierge.db
   GRAFO_CHROMA_PATH=./data/chroma
   ```
   > **Dica de governança e precedência:** Por padrão, sessões MCP iniciam em `GRAFO_DEFAULT_STATE=PLANNING` (18 ferramentas `READ_ONLY`). Defina `GRAFO_DEFAULT_STATE=EXECUTION` (29 ferramentas) para habilitar `concierge_register`, `concierge_mine`, `concierge_commit` e gravações de memória, ou `MAINTENANCE` (31 ferramentas) para operações destrutivas. Defina `GRAFO_TOOL_PROFILE` como `full` (padrão), `brain` ou `code` para restringir as ferramentas expostas e executáveis em modo *fail-closed*. Lembre-se de que variáveis definidas no bloco `"env"` do cliente MCP sobrescrevem o `.env` local (`"GRAFO_LLM_MODEL": "none"` garante modo `$0` mesmo quando o `cwd` possui um `.env` com chave de API).
   Para executar via HTTP/SSE em vez de `stdio`:
   ```env
   GRAFO_TRANSPORT=sse
   GRAFO_HOST=127.0.0.1
   GRAFO_PORT=8000
   GRAFO_API_KEY=seu_token_bearer_opcional
   ```

3. **Executar o Servidor MCP ou a CLI:**
   ```bash
   # Iniciar o servidor MCP (usa GRAFO_TRANSPORT: stdio padrão ou sse na porta 8000)
   concierge-mcp --help
   concierge-mcp --version
   concierge-mcp --transport sse

   # Ou subir via Docker Compose (usuário não-root UID 10001, SSE + /health)
   docker compose up -d --build

   # Usar a interface de terminal (11 subcomandos)
   concierge --help
   concierge register --name meu-projeto --wing backend/core
   concierge mine --path /caminho/para/meu-projeto --name meu-projeto
   concierge summarize --project meu-projeto --limit 50
   concierge search --query "fluxo de autenticacao" --project <project-uuid>
   ```
   Em HTTP/SSE, `GET /health` e `HEAD /health` respondem `200 {"status": "ok"}` sem exigir `GRAFO_API_KEY`, enquanto `/sse`, `/messages/` e qualquer outro caminho permanecem protegidos por validação ASGI pura `Authorization: Bearer`.

---

## Ferramentas MCP (31 Ferramentas Vivas)

| Categoria | Qtd. | Ferramentas |
| :--- | :---: | :--- |
| **`READ_ONLY`** | 18 | `concierge_search`, `concierge_wakeup`, `concierge_resume`, `concierge_load`, `concierge_status`, `concierge_list_projects`, `concierge_list_facts`, `concierge_get_memory`, `get_full_topology`, `get_trajectories`, `find_similar`, `search_symbols`, `get_implementations`, `get_callers`, `concierge_get_call_chain`, `count_embeddings`, `agent_get_checkpoint`, `agent_list_checkpoints` |
| **`LOCAL_MUTATION`** | 11 | `concierge_register`, `concierge_mine`, `concierge_commit`, `concierge_set_state`, `concierge_store_fact`, `concierge_set_memory`, `concierge_feedback`, `update_project`, `add_reference_wing`, `remove_reference_wing`, `agent_save_checkpoint` |
| **`DANGEROUS`** | 2 | `delete_project`, `reset_collection` |

Consulte [`docs-grafo-concierge/README.md`](docs-grafo-concierge/README.md) para detalhes da arquitetura e a lista completa dos 11 subcomandos da CLI.

---

## Benchmark Reproduzível (`$0` Local)

Execute o script de benchmark isolado contra este repositório (ou qualquer projeto local via `--path`):

```bash
python scripts/benchmark_v4_2.py
# Ou saída JSON / modo padrão com embeddings:
python scripts/benchmark_v4_2.py --mode lightweight --json
python scripts/benchmark_v4_2.py --mode standard
```

Exemplo reproduzível medido neste repositório (`--mode lightweight --json`, Windows x64, Python 3.13, `GRAFO_LLM_MODEL=none`):
- **Mineração fria (`cold_mine`):** `1.2921s` (`44` arquivos, `678` nós, `1156` arestas; `parse_quality`: `AST=563`, `STRUCTURED=114`, `DEGRADED=1`)
- **Mineração incremental (`delta_mine`):** `0.1921s`
- **Wakeup (`ast_skeleton`):** `0.0175s` (`230` tokens, dentro do limite `< 300`)
- **Busca de símbolos (`CLASS`, `FUNCTION`, `METHOD`, top-5):** `0.0032s`
- **Pegada de contexto:** `596` tokens (`ast_skeleton` + top-5 resultados) vs. `161.784` tokens de código bruto (**`99,63%`** de redução, `ratio=0.9963`)
- **RSS do processo:** `86.15 MB`

---

## Testes e Verificação

O núcleo ativo V4 é coberto por **486 testes automatizados aprovados** (verificados em ordem normal e `--reverse`, além de CI em Linux, Windows e `docker-smoke` em container real):

```bash
python -m pytest tests/ -q
```

---

## Contribuição e Linhagem Técnica

- Leia [`CONTRIBUTING.md`](CONTRIBUTING.md) para os pilares arquiteturais, regras de testes e contratos de governança MCP.
- Leia [`ATTRIBUTION_AND_LINEAGE.md`](ATTRIBUTION_AND_LINEAGE.md) para créditos técnicos e matriz de status (ativo vs. quarentena).
- Leia [`CHANGELOG.md`](CHANGELOG.md) para histórico de alterações e guias de migração.

## Licença

Distribuído sob a Licença MIT. Consulte [`LICENSE`](LICENSE) para mais detalhes.
