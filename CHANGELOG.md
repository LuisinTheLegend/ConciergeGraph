# Changelog

Todas as mudanças notáveis deste projeto serão documentadas neste arquivo.
O formato é baseado em [Keep a Changelog](https://keepachangelog.com/pt-BR/1.0.0/).

## [Unreleased]

## [4.3.0] - 2026-12-21

### Release `v4.3.0` — Cross-Chat Single Brain (Schema `4.0.0`), Perfis `GRAFO_TOOL_PROFILE`, Schemas Enxutos e Deduplicação de `concierge_load`

- **Fatia `4.3-A` (commit `dab1cea`) — Schema SQLite `4.0.0`, Escopo `project` Nativo, Memória Bi-Temporal `$0`, Hand-offs de Sessão e `concierge_wakeup` Global/Orçado (`storage/schema.py`, `storage/store.py`, `storage/semantic_logic.py`, `core/middleware.py`, `core/vector_backend.py`, `interface/mcp_server.py`):**
  - Migração idempotente do schema SQLite `3.9.0 -> 4.0.0` com conversão segura de dados legados (preservando `('user', 'default')` e `('user', 'global')`, resolvendo colisões `UNIQUE` em `core_memory` pelo `updated_at` mais recente) e adição das colunas de hand-off em `commit_log`.
  - Isolamento nativo de `scope_type="project"` chaveado por `project_uuid` (resistente a renomeação), simetria em `concierge_set_memory` / `concierge_get_memory` com validação *fail-closed* para projetos não registrados e aceitação de `scope_type="project"` na validação de payload do `QdrantVectorStore` (`episodic_memory`).
  - Higiene bi-temporal `$0`: substituição explícita via `supersedes_fact_id` (com guarda contra cruzamento de escopo) e revogação via `concierge_feedback(..., revoke=True)`.
  - Hand-off cross-chat em `concierge_commit` (`source_client`, `decisions`, `discarded`, `next_steps`), incluindo suporte a projetos conceituais/sem código e preservação de `CommitValidationError` para projetos de código sem hand-off nem ponteiros.
  - `concierge_wakeup` em modo global (quando `project_uuid` é omitido), retornando `active_projects` e filtragem estrita `PUBLIC`-only em `focus_query`, além de suporte a `include_global`, `focus_query` e `token_budget` com poda determinística no modo projeto, mantendo o catálogo invariante de 31 ferramentas.
- **Fatia `4.3-B` (commit `6522acb`) — Perfis `GRAFO_TOOL_PROFILE`, Schemas Enxutos e Deduplicação de `concierge_load` (`core/mcp_governor.py`, `core/middleware.py`, `interface/mcp_server.py`, `main.py`, `storage/store.py`):**
  - Adicionado `GRAFO_TOOL_PROFILE` (`full`: 18/29/31; `brain`: 6/12/12; `code`: 11/18/18 em `PLANNING`/`EXECUTION`/`MAINTENANCE`, padrão `full`) com banner de inicialização, validação *fail-closed* (`ValueError` para perfil inválido) e bloqueio ativo (`SecurityException`) em `governed_call_tool` preservando o invariante `BL-011`.
  - Enxugamento (*thinning*) dos schemas das ferramentas MCP (`brain/EXECUTION < 1500` tokens, `code/EXECUTION < 2200` tokens) preservando integralmente o contrato de nomes/propriedades/`required` das 31 ferramentas.
  - Deduplicação de `edges_out` e `edges_in` em `concierge_load` (modos unitário e em lote) e consolidação da atualização de `last_accessed` em escrita única em lote em `lazy_load_batch` (`1` escrita para `N` nós existentes; `0` quando todos ausentes).

## [4.2.2] - 2026-12-20

### Patch `v4.2.2` — Hardening de Isolamento Vetorial, Privacidade `INTERNAL`, SSE *Fail-Closed*, Storage/Janitor e Unificação da Fila de Escrita

- **Onda 1 (`P0`, commit `73c4f6f`) — Isolamento Vetorial, Privacidade `INTERNAL` e SSE *Fail-Closed* (`core/project_index.py`, `core/vector_backend.py`, `interface/cli.py`, `interface/mcp_server.py`, `services/janitor.py`, `storage/base_backend.py`, `storage/vector_store.py`):**
  - Restringido o escopo de `verify_sync`, `JanitorService._sync_vectors` e `concierge sync-vector` por projeto (ChromaDB e Qdrant) para evitar remoção ou contaminação de vetores entre projetos.
  - Aplicado enforcement real de `privacy_level="INTERNAL"` (além de `PUBLIC` e `RESTRICTED`) em `ProjectIndex`, `find_similar`, `HybridSearchEngine` e no *fallback* FTS-only.
  - Configurada inicialização *fail-closed* do servidor SSE fora de hosts loopback quando `GRAFO_API_KEY` não está definida.
- **Onda 2A (`P1`, commit `eea2fbd`) — Qdrant Episódico, Ingestão/Renomeação/L2, Janitor e `GraphLogic` (`core/middleware.py`, `core/vector_backend.py`, `ingestion/crawler.py`, `ingestion/orchestrator.py`, `ingestion/summarizer.py`, `interface/mcp_server.py`, `services/janitor.py`, `storage/logic.py`, `storage/store.py`):**
  - Corrigido o roteamento dinâmico de coleções no `QdrantVectorStore` antes da validação de payload, criação/fallback seguro de `episodic_memory` e sincronização em `store_fact`.
  - Adicionada guarda contra autorreferência em `GrafoConcierge.add_reference_wing` (paridade com `ProjectIndex`) e observabilidade do alias `scope_type="project"` mantendo schema SQLite `3.9.0`.
  - Corrigidos persistência L2 do Zoom Gear usando `project_uuid` real (não `folder_name`), preservação de arquivos renomeados sem edição de conteúdo no re-mining (sem remoção indevida no GC) e remoção do sufixo `::symbol` antes do agrupamento por diretório em `build_l1_clusters`.
  - Endurecido o `JanitorService`: *fallback* para `last_commit_at` em `_archive_inactive_nodes`, filtro `valid_to_commit IS NULL` em `detect_communities` e disparo de `_auto_zoom` por delta de contagem de nós entre ciclos.
  - Normalizados timestamps UTC (`tz-aware`, `Z` e `naive`) em `GraphLogic._calculate_decay`, tornada atômica a validação/atualização otimista em `GraphLogic.decay_trajectory` e restringida `SqliteStore.get_lightweight_topology(None)` a nós `ACTIVE` e arestas abertas.
- **Onda 2B (`P2`, commit `19c57ed`) — Unificação da Fila de Escrita, `GRAFO_EMBEDDING_MODEL` e Limites Centralizados (`core/config.py`, `core/database.py`, `core/middleware.py`, `ingestion/crawler.py`, `ingestion/orchestrator.py`, `ingestion/summarizer.py`, `interface/cli.py`, `interface/mcp_server.py`, `main.py`, `storage/store.py`, `storage/vector_store.py`):**
  - Removido `interface/queue_writer.py` (e suítes obsoletas `test_queue_writer_*`), eliminando imports reversos `core -> interface`, unificando `ConciergeDatabaseManager` e `AgnosticCheckpointer` no `storage/connection.py::ConnectionManager` canônico (`WAL`, `busy_timeout`, `PRAGMA foreign_keys = ON`) e compartilhando o `ConnectionManager` do store ativo em `GrafoConciergeServer`.
  - Propagado `GRAFO_EMBEDDING_MODEL` / `ConciergeConfig.embedding_model` para `EmbeddingManager` em `main.bootstrap`, `interface.cli._bootstrap_concierge` e `GrafoConcierge` (mantendo `all-MiniLM-L6-v2` como padrão e respeitando `GRAFO_LIGHTWEIGHT_MODE=true`).
  - Centralizados os limites oficiais em `ConciergeConfig` (`max_file_size_bytes=10 MB`, `max_l0_tokens=1000`, `max_l1_tokens=1500`, `max_l2_tokens=1500`) com propagação de overrides para `ProjectCrawler`, `IngestionManager` e `ZoomSummarizer`.

## [4.2.1] - 2026-12-11

### Patch `v4.2.1` — Isolamento Estrito, Crawler Anti-Ruído, Grafo Poliglota Preciso & Ergonomia MCP/CLI

- **Fatia `4.2.1-A` — Isolamento Estrito de Projeto em Busca Híbrida, `search_symbols` e `get_callers` (`core/hybrid_search.py`, `core/project_index.py`, `storage/logic.py`, `storage/store.py`, `interface/mcp_server.py`):**
  - Endurecido o escopo estrito por `project_uuid` / `project_uuids` na busca híbrida, FTS5/BM25, `search_symbols` (FTS5 + *fallback* `LIKE` com ordenação determinística) e `get_callers`.
- **Fatia `4.2.1-B` — Precedência `.conciergeignore`, Crawler Anti-Ruído, `dry_run` e `auto_tag` Preciso (`ingestion/crawler.py`, `ingestion/parser.py`, `ingestion/orchestrator.py`, `core/middleware.py`, `interface/mcp_server.py`):**
  - Aplicada precedência de `.conciergeignore`, exclusão padrão de diretórios/artefatos ruidosos, modo `concierge_mine(dry_run=True)` 100% somente-leitura e detecção precisa de *tags* sem falsos positivos em comentários.
- **Fatia `4.2.1-C` — Resolução de Chamadas Isolada por Linguagem, Go Interface Dispatch Conservador e `ast_skeleton` v2 (`ingestion/orchestrator.py`, `core/middleware.py`, `storage/store.py`):**
  - Isolada a resolução de chamadas por linguagem e ordem determinística de registro, refinado *dispatch* conservador de interfaces em Go e priorizados módulos/símbolos de produção no `ast_skeleton` do `concierge_wakeup`.
- **Fatia `4.2.1-D` — `concierge_load` em Lote, `scope_type="project"`, `node_summaries` por ID, `core/version.py` & Paridade CLI (`core/version.py`, `storage/store.py`, `core/middleware.py`, `interface/mcp_server.py`, `interface/cli.py`, `main.py`):**
  - `concierge_load` passa a aceitar `node_ids` em lote (máx. 20) mantendo compatibilidade total com `node_id`, retornando `edges_out` e `edges_in` enriquecidos (`target_label`/`target_node_type`, `source_label`/`source_node_type`).
  - `concierge_store_fact` e `concierge_list_facts` aceitam `scope_type="project"` via *alias* transparente para `("user", folder_name)` sem migração de schema SQLite (`3.9.0`).
  - `concierge_commit` (`node_summaries`) aceita IDs numéricos com isolamento estrito por `project_uuid` e retorna `unmatched_keys`.
  - Unificada a resolução de versão em `core/version.py` (prioridade para `pyproject.toml` local com fallback `importlib.metadata` e parser compatível com Python 3.10+) e aplicada paridade `folder_name -> UUID` em todos os subcomandos `--project` da CLI.
- **Fatia `4.2.1-E` — Preservação de `project_identifier` no Auto-Registro e Garbage Collection em Lote com `time_budget_seconds` (`interface/mcp_server.py`, `storage/store.py`, `storage/vector_store.py`, `ingestion/orchestrator.py`):**
  - Corrigido `_handle_mine` (incluindo `dry_run=True`) para preservar `project_identifier` explícito não-UUID durante auto-registro sem colidir por `basename(path)`, e rejeitar UUIDs sintáticos inexistentes com erro explícito.
  - Transformado `_step_garbage_collection` em deleção em lote (`SqliteStore.delete_nodes_batch` para nós/arestas/FTS5 + `delete_batch` no Vector Store em chunks de até 500) com respeito estrito a `time_budget_seconds` (`deadline`) e retomada limpa em `status="partial"`.

## [4.2.0] - 2026-12-03

### Release `v4.2.0` — AX Nativa, AST Poliglota Opcional, Mine Retomável, Esqueleto AST `$0` e Benchmark Reproduzível

- **Fatia `4.2-A` — AX Nativa no MCP, Resolução por Nome, Observabilidade e Filtro `node_types` (`main.py`, `interface/mcp_server.py`, `core/hybrid_search.py`, `core/middleware.py`, `storage/logic.py`, `storage/store.py`):**
  - Adicionado `instructions` nativo no handshake `FastMCP` orientando clientes sobre o fluxo `wakeup -> search -> load -> commit` e o teto `GRAFO_DEFAULT_STATE`.
  - Adicionada resolução transparente de `project_uuid` por UUID ou `folder_name` (com erro explícito em caso de ambiguidade ou ausência) em `concierge_wakeup`, `concierge_commit`, `concierge_resume` e `concierge_status`.
  - Exposto filtro `node_types: Optional[list[str]]` em `concierge_search` / `HybridSearchEngine.search` / `GraphLogic.fts_search` para restringir buscas a símbolos de código (ex.: `["CLASS", "FUNCTION", "METHOD"]`).
  - Enriquecido `concierge_status` com blocos de observabilidade `governance`, `vector_store` e `llm`.
- **Fatia `4.2-B` — Ingestão 100% Local por Padrão, Batches Retomáveis e CLI `summarize` (`ingestion/orchestrator.py`, `core/middleware.py`, `interface/cli.py`, `interface/mcp_server.py`, `storage/vector_store.py`):**
  - `concierge_mine` e `IngestionManager.mine` executam sem chamadas externas de LLM por padrão (`summarize=False`), gravando SQLite primeiro e processando embeddings em sub-lotes (`embed_batch_size=64`) com orçamento `time_budget_seconds` (`90.0s` padrão no MCP).
  - Quando o orçamento expira antes de concluir todos os vetores, retorna `status: "partial"` com `embeddings_pending` e `resume_hint`, retomando automaticamente nas chamadas seguintes.
  - Adicionado subcomando explícito `concierge summarize --project <uuid_or_name> --limit <N>` na CLI (elevando a CLI para **11 subcomandos**).
- **Fatia `4.2-C` — Migração Atômica de Schema `3.8.2 -> 3.9.0` (PK Composta em `edges`) e Extra AST Poliglota `[ast]` (`storage/schema.py`, `storage/logic.py`, `storage/store.py`, `ingestion/parser.py`, `ingestion/orchestrator.py`, `pyproject.toml`):**
  - Migrada a tabela `edges` no SQLite de `3.8.2` para **`3.9.0`** com chave primária composta `(source_id, target_id, relation_type)` de forma atômica via tabela temporária (`edges_new`), preservando grafos pré-existentes sem perda de dados para suportar múltiplas relações (`calls` e `imports`) entre os mesmos nós.
  - Adicionado extra opcional **`[ast]`** (`pip install "concierge-graph[ast]"`) com suporte `tree-sitter` poliglota para **Python, TypeScript/JavaScript/TSX, Go e Rust**, extraindo arestas `calls` + `imports` e reportando `parse_quality` (`AST`, `STRUCTURED`, `DEGRADED`) com *fallback* determinístico quando `[ast]` não está instalado.
- **Fatia `4.2-D` — Esqueleto AST `$0` no `wakeup` e *Write-Back* Opcional no `commit` (`storage/store.py`, `core/middleware.py`, `interface/mcp_server.py`):**
  - `concierge_wakeup` retorna `ast_skeleton` determinístico (`$0`, `< 300 tokens`, `<= 1100 chars`) destacando módulos indexados e símbolos centrais ordenados por `call_in_degree`.
  - `concierge_commit` aceita `node_summaries` opcional (`dict[str, str]`, 1 linha até 300 chars) para atualizar resumos de nós em SQLite + FTS5 sem chamadas de LLM externas.
- **Fatia `4.2-E` — Benchmark Reproduzível, Polimento `_handle_commit`, Higiene de Vocabulário e Prep `v4.2.0` (`scripts/benchmark_v4_2.py`, `interface/mcp_server.py`, `pyproject.toml`, `README.md`, `README.pt-BR.md`, `docs-grafo-concierge/README.md`, `.env.example`):**
  - Corrigida guarda em `_handle_commit` para aplicar `node_summaries` mesmo quando `updated_pointers=[]` (usando as chaves de `node_summaries` como ponteiros efetivos no `commit_log`).
  - Criado `scripts/benchmark_v4_2.py` (`--mode lightweight|standard`, `--json`) isolado em diretório temporário com `GRAFO_LLM_MODEL=none`.
  - Atualizada versão do pacote para **`4.2.0`**, removida referência legada da descrição do `pyproject.toml`, atualizada documentação pública e validado empacotamento limpo (`sdist` + `wheel`).

## [4.1.1] - 2026-11-28

### Patch `v4.1.1` — Custo Zero LLM, Lightweight Limpo, Cache Offline e Governança de Wakeup

- **Guarda de Custo Zero em LLM e Contagem Honesta de Sumários (`ingestion/summarizer.py`, `ingestion/orchestrator.py` — Bug #2):**
  - `LLMAdapter.__init__` agora desativa provedores de nuvem (`gemini`, `openai`, `openrouter`) com `is_enabled=False` e log `INFO` único quando nenhuma chave de API efetiva está configurada (mantendo `call_fn` customizada e gateways locais `openai_compatible` com `GRAFO_LLM_BASE_URL` ativos).
  - `IngestionManager._step_summarize` contabiliza em `summaries_generated` exclusivamente sumários LLM genuínos persistidos em SQLite, ignorando fallbacks `[DUMB]`.
- **Modo Lightweight sem Falsos Erros de Embedding (`ingestion/orchestrator.py` — Bug #3):**
  - `mine()` verifica `GRAFO_LIGHTWEIGHT_MODE=true` antes das etapas vetoriais, pulando `_step_embed`, `_step_store_vector` e `repair_missing_vectors` com log `INFO` e mantendo `embeddings_failed=0` e `errors=[]` sem afetar o relato de falhas reais em modo padrão.
- **Carga Offline-First de `SentenceTransformer` (`storage/vector_store.py` — UX #9):**
  - `EmbeddingManager._load_model` tenta carregar inicialmente com `local_files_only=True` e faz fallback transparente para o carregamento padrão caso o modelo ainda não esteja em cache local.
- **Reclassificação Somente-Leitura e Memória Central no `concierge_wakeup` (`core/mcp_governor.py`, `core/middleware.py`, `interface/mcp_server.py` — UX #4):**
  - `concierge_wakeup` movida para `READ_ONLY` (`18 READ_ONLY / 11 LOCAL_MUTATION / 2 DANGEROUS`; total permanece `31`) e `GrafoConcierge.wake_up` passa a incluir `core_memory` deduplicada via consultas puramente de leitura.
- **Mensagens Acionáveis de Governança e Documentação (`core/mcp_governor.py`, `README.md`, `README.pt-BR.md`, `docs-grafo-concierge/README.md`, `.env.example` — UX #1):**
  - `MCPToolGovernor.validate_tool_execution` mantém o prefixo `Access denied: ...` e informa a variável `GRAFO_DEFAULT_STATE=EXECUTION` (para `LOCAL_MUTATION` em `PLANNING`) ou `GRAFO_DEFAULT_STATE=MAINTENANCE` (para ferramentas `DANGEROUS`).
  - Documentado no *Quick Start* / *Início Rápido* o comportamento padrão `PLANNING` vs `EXECUTION` e o consumo medido do Modo Lightweight (~108 MB RSS, ~5,8x menos RAM).

## [4.1.0] - 2026-11-25

> **Nota histórica:** a tag pré-auditoria `V4.0.0` permanece preservada sem alterações no histórico Git; o pacote publicado como `4.1.0` consolida todo o núcleo V4 auditado em substituição à versão legada `3.8.2` no PyPI.

### Rodada 4.9 — Preparação de Release `v4.1.0`

- **Bump e Versão Dinâmica (`pyproject.toml`, `interface/cli.py`, `interface/mcp_server.py`, `.github/workflows/ci.yml`):**
  - Elevada a versão oficial do pacote `concierge-graph` para `4.1.0` em `pyproject.toml`.
  - Substituídas as strings *hardcoded* `"v3.8.0"` por `_get_version()` dinâmico (`importlib.metadata` com *fallback* para `pyproject.toml`) em `interface/cli.py` (`cmd_status`, `build_parser`) e `interface/mcp_server.py` (`_handle_status`), adicionada opção `--version`/`-V` ao CLI `concierge` e validada dinamicamente a versão no job `Docker Smoke` do CI.
- **Empacotamento, Documentação e Higiene de Relatórios (`README.md`, `README.pt-BR.md`, `audits/`):**
  - Validados *build* limpo (`sdist` + `wheel`) e instalação isolada em ambiente virtual fora do repositório (`concierge --version` e `concierge-mcp --version` retornando `4.1.0`).
  - Reconvertido `audits/relatorio_4_8.md` para UTF-8 estrito (`0` bytes NUL) e consolidado o relatório pré-publicação `audits/relatorio_4_9.md`.

### Rodada 4.8 — Docker Real com CI Smoke, CLI `concierge-mcp`, `/health` e Empacotamento Limpo

- **CLI `concierge-mcp` (`main.py`):**
  - Adicionados `_get_package_version()` (leitura via `importlib.metadata` com fallback para `pyproject.toml`), `parse_args()` e suporte a `--help`, `--version` e `--transport {stdio,sse}` antes de `setup_logging`, `decouple_stdin_from_fd0()` e `bootstrap()`, eliminando bloqueio em `stdin` e removendo `"v3.8.0"` *hardcoded* do banner (`tests/test_cli_mcp_entrypoint.py`).
- **Rota Pública `/health` e Middleware ASGI Puro (`interface/mcp_server.py`):**
  - Exposto endpoint de *liveness* `GET` / `HEAD /health` retornando `200 {"status": "ok"}` em `custom_sse_app`.
  - Substituído `BaseHTTPMiddleware` por `_BearerAuthASGIMiddleware` ASGI puro com isenção restrita estritamente a `method in ("GET", "HEAD")`, `path == "/health"` e `raw_path in (None, b"", b"/health")`, mantendo `401` em `/sse`, `/messages/`, `/health/`, `/healthz`, `/%68ealth`, `/health/../sse` e `POST /health`, preservando `hmac.compare_digest` e eliminando *buffering* no *streaming* SSE.
- **Empacotamento PEP 639 / SPDX e Separação de Dependências (`pyproject.toml`, `requirements.txt`, `requirements-dev.txt`):**
  - Atualizado `[build-system]` para `setuptools>=77.0.0`, migrado `license = "MIT"` + `license-files = ["LICENSE"]` removendo o *classifier* legado (zero `SetuptoolsDeprecationWarning`), adicionado extra `[gemini]` e incluídos `packaging>=21.0` e `setuptools>=77.0.0` em `[dev]` (mantendo `version = "3.8.2"`).
  - Separado `requirements.txt` (produção pura) de `requirements-dev.txt` (`-r requirements.txt` + ferramentas de teste/qualidade/build) e endurecidos `tests/test_wheel_integrity.py` e `tests/test_dependency_pins.py`.
- **Container Não-Root e Job `docker-smoke` (`Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml`):**
  - Endurecido `Dockerfile` multi-stage com `pip install --no-cache-dir --no-deps .`, usuário não-root `concierge` (`UID/GID 10001`), `HOME=/home/concierge`, `/app/data` gravável, `GRAFO_TRANSPORT=sse`, `HEALTHCHECK` nativo em Python (`/health`) e `CMD ["concierge-mcp"]`.
  - Removido `version: '3.8'` depreciado do `docker-compose.yml`, fixados `GRAFO_TRANSPORT=sse` e caminhos `/app/data/*`, adotado volume nomeado `concierge_data:/app/data`, expostos `GRAFO_DEFAULT_STATE` e `GRAFO_AGENT_TOKEN`, e corrigido `healthcheck` em Python.
  - Adicionado job `docker-smoke` em `.github/workflows/ci.yml` (`ubuntu-latest`) validando build Docker, `UID 10001`, ausência de pacotes `dev`, CLI, `/health`, rejeição `401` e *stream* SSE autenticado — elevando o CI para **7/7 GREEN** e a suíte para **367 testes aprovados** (normal e `--reverse`).

### Rodada 4.7 — Hardening HTTP/SSE, Read-TOCTOU no Checkpointer e Higiene de DDL

- **Hardening do `auth_middleware` HTTP/SSE (`interface/mcp_server.py`):**
  - Removida completamente a autenticação por query string na URL em `custom_sse_app`; o middleware aceita exclusivamente header `Authorization: Bearer <key>` (prefixo `bearer` *case-insensitive*) com comparação em tempo constante via `hmac.compare_digest` e `BaseHTTPMiddleware` (compatível com Starlette 1.x).
- **Separação Estrita entre Transporte `GRAFO_API_KEY` e Posse `X-Grafo-Agent-Token` (`interface/mcp_server.py`):**
  - `_resolve_checkpoint_owner_token()` no ramo HTTP/SSE lê exclusivamente `X-Grafo-Agent-Token`, removendo qualquer fallback para `Authorization: Bearer`. Sem `X-Grafo-Agent-Token`, cada `ServerSession` recebe seu próprio segredo efêmero (`WeakKeyDictionary`), impedindo compartilhamento acidental de posse entre agentes autenticados pela mesma `GRAFO_API_KEY`.
- **Redação de Credenciais Qdrant (`main.py`):**
  - Adicionada `"GRAFO_QDRANT_API_KEY"` à lista de variáveis redigidas em `main.py::redact_log_secrets`.
- **Fechamento Read-TOCTOU e Higiene de DDL (`core/checkpointer.py`, `tests/test_agent_checkpointer.py`):**
  - Incluído `AND owner_hash = ?` (com `caller_hash = self._hash_owner_token(owner_token)`) nas queries de leitura de `get_checkpoint` e `list_checkpoints`.
  - Substituído o DDL manual de 5 colunas em `tests/test_agent_checkpointer.py` pela inicialização oficial via `SchemaManager(conn).apply_full_schema()`, ampliando a suíte para **353 testes aprovados** (normal e `--reverse`).

### Rodada 4.6 — Segurança de Fronteira e Governança MCP (BL-011, BL-012, BL-013, BL-014, BL-015)

- **Teto de Privilégio e Governança de 3 Estados (`core/mcp_governor.py` — BL-011, BL-014, BL-015):**
  - Alterado o estado padrão `GRAFO_DEFAULT_STATE` de `"EXECUTION"` para `"PLANNING"` (menor privilégio) e imposto o teto `max_state` (`PLANNING < EXECUTION < MAINTENANCE`) com exceção explícita `SecurityException(PermissionError)` em tentativas de escalonamento acima do teto; estados `default_state` / `max_state` inválidos falham imediatamente (`ValueError`) no `__init__`.
  - Consolidada a `TOOL_DISCLOSURE_MATRIX` de 8 para **3 estados** (`PLANNING`, `EXECUTION`, `MAINTENANCE`, todos com `"allowed_tools": []`).
  - Reclassificada `concierge_set_state` de `READ_ONLY` para `LOCAL_MUTATION` (`17 READ_ONLY / 12 LOCAL_MUTATION / 2 DANGEROUS`).
- **Isolamento de Sessão por Transporte e Filtragem de `list_tools` (`interface/mcp_server.py` — BL-011, BL-013):**
  - Removido o parâmetro `session_id` controlado pelo cliente em `concierge_set_state(state_name)` e vinculada a sessão de governança estritamente à instância de transporte MCP em `WeakKeyDictionary`.
  - Implementada allowlist estrita de parâmetros em `governed_call_tool` (rejeitando argumentos extras não declarados e payloads não-`dict` antes da invocação) e dupla vinculação de `governed_list_tools()` em `self._mcp.list_tools` e no handler low-level `ListToolsRequest`.
- **Propriedade Persistente em Checkpoints (`storage/schema.py`, `core/checkpointer.py`, `interface/mcp_server.py`, `main.py` — BL-012):**
  - Adicionada coluna `owner_hash TEXT NOT NULL DEFAULT ''` à tabela `agent_checkpoints` com migração idempotente `ALTER TABLE` em bancos SQLite pré-existentes sem perda de dados.
  - Aplicada verificação constante (`hmac.compare_digest` sobre SHA-256) no namespace `(agent_id, session_id)` em `save_checkpoint_detailed`, `save_checkpoint`, `get_checkpoint` e `list_checkpoints` com política *fail-closed* (`PermissionError`).
  - Resolvido o token de posse pelo servidor MCP (`X-Grafo-Agent-Token` > `Authorization: Bearer` em HTTP/SSE; `GRAFO_AGENT_TOKEN` em `stdio`; fallback efêmero por `ServerSession` em `WeakKeyDictionary`) e adicionada `GRAFO_AGENT_TOKEN` à função `main.py::redact_log_secrets`.
  - Cobertura de regressão ampliada para **347 testes aprovados** (incluindo `tests/test_mcp_security_governance.py` e `tests/test_checkpoint_ownership.py`).

### Rodada 4.5g — Governança MCP, Empacotamento/Docker e Documentação Viva

- **Governança MCP (`core/mcp_governor.py`):**
  - Removidas 10 ferramentas fantasma de `TOOL_CLASSIFICATION`, reduzindo o catálogo de 41 para exatamente as **31 ferramentas vivas** registradas em `interface/mcp_server.py` (`18 READ_ONLY`, `11 LOCAL_MUTATION`, `2 DANGEROUS`: `delete_project`, `reset_collection`).
  - Zerado `"allowed_tools": []` nos 7 estados da `TOOL_DISCLOSURE_MATRIX` que ainda listavam `"get_telemetry_snapshot"`, preservando as 8 chaves de estado, `BL-011` e `BL-015`.
  - Endurecidos os contratos em `tests/test_interface_contracts.py` (igualdade estrita `registered == classified` e isolamento do `_shared_governor`), `tests/test_mcp_governor.py` (cobertura fail-closed independente em `filter_tools` e `validate_tool_execution`) e `tests/test_governor_wiring.py` (validação de `governed_list_tools` e ausência de imports de `archive/`).
- **Dependências, `.dockerignore` e `Dockerfile`:**
  - Criado `.dockerignore` na raiz excluindo `.git/`, `.venv*/`, `archive/`, `audits/`, `scratch/`, `tests/`, `data/`, `.env`, `docs-grafo-concierge/`, `grafo-dashboard-web/` e artefatos locais, preservando `README.md`, `LICENSE`, `pyproject.toml`, `requirements.txt`, `main.py` e os 6 pacotes vivos.
  - Podadas 9 dependências dormentes ou transitivas de `[project].dependencies` em `pyproject.toml` e `# Core System & Framework` em `requirements.txt` (`fastapi`, `watchdog`, `pathspec`, `psutil`, `uvicorn`, `sse-starlette`, `httpx`, `pydantic`, `tenacity`), mantendo as 5 dependências diretas vivas (`chromadb`, `mcp>=1.27,<2`, `sentence-transformers`, `python-dotenv`, `starlette`), e movido `rich>=13.0` para `[dev]` / `# Test & Quality Tools`.
  - Atualizadas as URLs em `[project.urls]` de `GrafoConcierge` para `ConciergeGraph` (mantendo `version = "3.8.2"`).
  - Corrigida a ordem no `Dockerfile` (`COPY requirements.txt ./` → `pip install -r requirements.txt` → `COPY . .` → `pip install --no-cache-dir -e .`) para garantir que todos os 6 pacotes vivos sejam mapeados no editable install e preservar o cache de camadas.
- **Documentação Viva e `.env.example`:**
  - Arquivados via `git mv` os 8 documentos legados de `docs-grafo-concierge/` em `archive/v4-experimental/docs-grafo-concierge/` e criado novo `docs-grafo-concierge/README.md` refletindo o núcleo vivo V4.
  - Reescritos `README.md`, `README.pt-BR.md` e `CONTRIBUTING.md` removendo referências ativas a módulos em quarentena, alinhando contagem de ferramentas (**31 MCP tools**), testes (**335 testes**), URLs (`ConciergeGraph`) e nota honesta sobre a versão `3.8.2` publicada no PyPI.
  - Adicionada coluna de status (Ativo vs Quarentena) em `ATTRIBUTION_AND_LINEAGE.md`, limpo `.env.example` (preservando `# GRAFO_LLM_PROVIDER=gemini` comentado e aviso `gemini-` / `disabled`) e corrigidas docstrings em `interface/__init__.py`, `interface/mcp_server.py` e `core/middleware.py`.

---

### Quebras de Compatibilidade (Breaking Changes) — Desacoplamento de Domínio ([F4-030])

Em conformidade com o propósito central do **Grafo Concierge** (ser uma ferramenta de memória neutra quanto a domínio, confiável e honesta sobre o que sabe e o que não sabe), a Rodada 4.4 eliminou taxonomias fixas hardcoded e heurísticas de autocategorização que alteravam arbitrariamente a categorização definida pelo usuário.

Abaixo estão detalhadas as três quebras de compatibilidade introduzidas:

---

#### 1. Parâmetro `auto_categorize` removido de `GrafoConcierge.mine`

- **O que era:**  
  A assinatura do método `GrafoConcierge.mine` continha o parâmetro booleano opcional `auto_categorize: bool = True`:
  ```python
  def mine(self, file_path: str, wing: Optional[str] = None, auto_categorize: bool = True) -> Dict[str, Any]:
  ```
  Quando mantido como `True` (o padrão), qualquer mineração bem-sucedida invocava heurísticas de autocategorização que sobrescreviam silenciosamente a ala primária (`primary_wing`) do projeto no banco de dados.

- **O que virou:**  
  O parâmetro `auto_categorize` foi completamente removido da assinatura:
  ```python
  def mine(self, file_path: str, wing: Optional[str] = None) -> Dict[str, Any]:
  ```
  A mineração agora foca estritamente em analisar e indexar o código-fonte, preservando a ala atribuída pelo usuário no momento do cadastro ou configuração de estado.

- **Exemplo de código antes:**
  ```python
  from core.middleware import GrafoConcierge

  concierge = GrafoConcierge(config=config)
  # Chamada anterior especificando explicitamente auto_categorize
  resultado = concierge.mine("services/payment.py", wing="financeiro", auto_categorize=True)
  ```

- **Exemplo de código depois:**
  ```python
  from core.middleware import GrafoConcierge

  concierge = GrafoConcierge(config=config)
  # Chamada atual sem o parâmetro auto_categorize
  resultado = concierge.mine("services/payment.py", wing="financeiro")
  ```

- **Como migrar:**  
  Remova o argumento `auto_categorize` de todas as chamadas a `concierge.mine(...)` em seu código ou scripts de integração. Se invocado posicionalmente como 3º argumento, passe apenas `file_path` e `wing`. A ala primária do projeto agora é soberana e respeita exclusivamente a atribuição explícita realizada pelo usuário ou agente via `concierge_register` ou `concierge_set_state`.

- **Motivo:**  
  Desacoplamento de domínio e garantia da honestidade e neutralidade. O comportamento anterior violava o princípio de menor surpresa ao alterar metadados de projeto sem consentimento ou intenção explícita do usuário.

---

#### 2. Chave `auto_categorized_wing` removida do retorno de `GrafoConcierge.mine`

- **O que era:**  
  O dicionário retornado por `concierge.mine(...)` incluía a chave `"auto_categorized_wing": Optional[str]`, contendo a ala atribuída pela heurística de palavras-chave caso uma reclassificação tivesse ocorrido.

- **O que virou:**  
  A chave `"auto_categorized_wing"` foi eliminada do dicionário de retorno de `mine`. O payload retornado foca estritamente nas métricas e no status do processo de ingestão:
  ```python
  {
      "status": "success",
      "file_path": file_path,
      "nodes_created": count_nodes,
      "edges_created": count_edges,
      "ast_edges_created": count_ast,
      ...
  }
  ```

- **Exemplo de código antes:**
  ```python
  res = concierge.mine("models/customer.py")
  nova_ala = res.get("auto_categorized_wing")
  if nova_ala:
      print(f"Projeto reclassificado para: {nova_ala}")
  ```

- **Exemplo de código depois:**
  ```python
  res = concierge.mine("models/customer.py")
  # A chave auto_categorized_wing não existe mais
  print(f"Status: {res['status']}, Nós criados: {res['nodes_created']}")
  # Para verificar a ala do projeto, consulte concierge_status ou list_projects
  status = concierge.get_status(project_identifier)
  print(f"Ala atual do projeto: {status['primary_wing']}")
  ```

- **Como migrar:**  
  Remova acessos diretos à chave `res["auto_categorized_wing"]` ou `res.get("auto_categorized_wing")`. Se sua aplicação precisa verificar ou consultar a ala primária do projeto, consulte os métodos oficiais de inspeção de estado (`get_status`, `list_projects` ou ferramentas MCP equivalentes).

- **Motivo:**  
  Desacoplamento de domínio. Com o fim da autocategorização embutida na mineração, a presença dessa chave era enganosa e propagava acoplamento a heurísticas legadas.

---

#### 3. Campo `wing_keywords` removido de `ConciergeConfig`

- **O que era:**  
  A classe `ConciergeConfig` (`core/config.py`) possuía o campo `wing_keywords: Dict[str, List[str]]`, pré-populado com um mapa de palavras-chave arbitrário (ex: `"marketing/vendas"`, `"finanças/quant"`, `"gestão/saas"`, `"automação/rh"`, etc.).

- **O que virou:**  
  O campo `wing_keywords` foi completamente removido de `ConciergeConfig`. A classe de configuração não carrega mais nenhum dicionário de taxonomia pré-fixado.

- **Exemplo de código antes:**
  ```python
  from core.config import ConciergeConfig

  config = ConciergeConfig(
      db_path="concierge.db",
      wing_keywords={
          "custom_wing": ["token1", "token2"]
      }
  )
  ```

- **Exemplo de código depois:**
  ```python
  from core.config import ConciergeConfig

  config = ConciergeConfig(
      db_path="concierge.db"
  )
  ```

- **Como migrar:**  
  Remova o argumento `wing_keywords` de chamadas de instanciação de `ConciergeConfig` e quaisquer acessos a `config.wing_keywords`. Se a sua arquitetura necessita de classificação taxonômica personalizada, realize essa gestão na camada externa do agente ou passe a ala desejada diretamente via `concierge_register(..., wing="sua-ala")` ou `add_reference_wing`.

- **Motivo:**  
  Desacoplamento de domínio. A memória do Grafo Concierge deve ser agnóstica em relação ao domínio da aplicação. Taxonomias de negócios pertencem à camada de aplicação ou aos prompts dos agentes, nunca ao núcleo do motor de grafos.
