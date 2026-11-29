# git-sync

Ferramenta CLI concorrente para auditoria de status e sincronização em lote de múltiplos repositórios Git em workspaces de desenvolvimento.

**[English](README.md)** | **[Português (Brasil)](README.pt-br.md)**

[![CI](https://github.com/yegear1/git-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/yegear1/git-sync/actions)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-blue.svg)](https://www.python.org/)

---

## Visão Geral

O git-sync gerencia operações em lote sobre repositórios Git em workspaces com múltiplos projetos. Ele inspeciona divergências de branches locais, commits upstream, arquivos modificados na working tree e commits pendentes de push em paralelo, substituindo loops manuais de inspeção por um comando determinístico único.

Construído especificamente para fluxos de trabalho de alto rendimento e agentes autônomos de IA (como Google Antigravity), o git-sync é agent-first: emite por padrão JSON compacto com alta densidade de informação para minimizar o consumo de tokens de contexto e latência, e renderiza tabelas ANSI legíveis no terminal sob demanda com `--human`.

- **Inspeção Concorrente:** Varre mais de 30 repositórios em ~2 segundos utilizando um pool de workers gerenciado via `ThreadPoolExecutor` com ajuste adaptativo de concorrência.
- **Zero Dependências Externas em Execução:** Implementado integralmente com a biblioteca padrão do Python 3.10+ (`argparse`, `subprocess`, `concurrent.futures`, `json`, `dataclasses`).
- **Prevenção de Travamentos Interativos:** Injeta `GIT_TERMINAL_PROMPT=0` e timeouts de execução configuráveis (padrão: 20s) em todos os subprocessos Git para evitar processos travados em segundo plano.
- **Invariantes de Segurança Fast-Forward:** Aplica `--ff-only` por padrão em operações de pull e atualiza atomicamente branches auxiliares de tracking sem necessidade de alternar a working tree.
- **Payloads para Agentes Autônomos:** `--json --compact` é o modo de saída padrão: resumos em JSON compacto que listam apenas anomalias. Use `--full` para payloads completos por repositório e `--human` para tabelas formatadas e indicadores de progresso no terminal. Use `--pending` e alvos posicionais (`git-sync status <repo>`, `git-sync dirty <repo>`) para isolar repositórios que necessitam de ação com consumo mínimo de tokens.
- **Subcomando Nativo do Git e Autocompletar:** Invocável tanto como `git-sync` quanto diretamente via despachante do Git como `git sync`, com autocompletar completo para Bash e Zsh.

<p align="center">
  <img src="docs/demo.svg" alt="Demonstração do git-sync no terminal" width="840">
</p>

<details>
<summary>Ver transcrição em texto puro do terminal</summary>

```text
➜ ~/github $ git sync status --human --pending --changelog
REPOSITORY               BRANCH     STATUS          SYNC    DIRTY   CHANGELOG
─────────────────────────────────────────────────────────────────────────────────────────────
ye-dev/api-gateway       main       PULL_PENDING    ↓2      clean   Added: 1, Fixed: 1
  └─ ↓ a1b2c3d [Added] feat(router): add rate-limit token bucket middleware
  └─ ↓ f4e5d6c [Fixed] fix(tls): renew upstream mTLS session ticket cache
ye-dev/auth-service      main       PULL_PENDING    ↓1      ~2      Security: 1
  └─ ↓ 9c8b7a6 [Security] sec(jwt): enforce strict EdDSA key rotation window
ye-dev/git-sync          main       PUSH_PENDING    ↑1      clean   Added: 1
ye-dev/infra-deploy      main       SYNCED          ✓       clean   —

Summary: 30 total | 27 synced | 2 pull pending | 1 push pending | 1 dirty  (0.38s)

➜ ~/github $ git sync pull --all --human
✓ ye-dev/api-gateway    fast-forward main (2 commits) + 1 aux branch
✓ ye-dev/auth-service   autostashed 2 files → fast-forward main → restored stash
✨ Synchronized 2 repositories cleanly in 0.42s (zero conflicts).
```

</details>

## Arquitetura

```mermaid
flowchart LR
    User["CLI / Agente de IA"] -->|"Parâmetros e Flags"| CLI["Parser CLI (argparse)"]
    CLI -->|"Configuração do Workspace"| Config["Resolvedor de Configuração (.git-sync.json)"]
    CLI -->|"Despacho de Varredura/Ações"| Pool["Pool de Workers Adaptativo"]
    Pool -->|"Workers Concorrentes"| Subshell["Subshell Git (GIT_TERMINAL_PROMPT=0)"]
    Subshell -->|"Status / Fetch / Pull / Push"| Repos["Repositórios Locais e Remotos"]
    Pool -->|"Telemetria e Progresso"| UI["Formatador de UI (ANSI / JSON)"]
```

## Início Rápido

### Pré-requisitos

- Python 3.10 ou superior (apenas biblioteca padrão)
- Git 2.25 ou superior

### Instalação e Execução

```bash
# 1. Clonar o repositório
git clone https://github.com/yegear1/git-sync.git
cd git-sync

# 2. Instalar o executável em ~/.local/bin
PYTHONPATH=src python3 -m git_sync.cli install
# Alternativamente, execute o script de instalação:
# ./scripts/install.sh

# 3. Habilitar o autocompletar no terminal (opcional)
git-sync completion bash --install  # Para Bash
git-sync completion zsh --install   # Para Zsh

# 4. Verificar a instalação e rodar checagem local rápida
git-sync status --no-fetch
```

## Configuração

### Variáveis de Ambiente

| Variável | Descrição | Padrão | Obrigatório |
| :--- | :--- | :--- | :--- |
| `GIT_SYNC_ROOT` | Diretório raiz que contém os repositórios Git | `~/github`, `~/Github`, `~/src` ou `.` | Não |
| `GIT_SYNC_CONFIG` | Caminho explícito para o arquivo de configuração JSON | `~/.git-sync.json` ou `~/.config/git-sync/config.json` | Não |
| `XDG_CONFIG_HOME` | Diretório base XDG para resolução de configurações | `~/.config` | Não |
| `GITHUB_TOKEN` | Token de acesso pessoal do GitHub para limites de requisição maiores | Nenhum | Não |

Configurações persistentes também podem ser definidas por repositório ou globalmente via arquivo `.git-sync.json` na raiz do workspace ou em `$XDG_CONFIG_HOME/git-sync/config.json`.

## Uso

```bash
# Inspecionar todos os repositórios com fetch paralelo nos remotes (JSON compacto por padrão)
git-sync status

# Renderizar tabelas formatadas e indicadores de progresso no terminal em vez de JSON
git-sync status --human

# Checagem instantânea de status local (sem chamadas de rede, < 0.5s)
git-sync status --no-fetch

# Exibir apenas repositórios com pendência de pull/push ou modificações locais
git-sync status --pending

# Emitir o JSON completo com itens detalhados por repositório (o padrão é --json --compact)
git-sync status --pending --full

# Inspecionar apenas repositórios específicos (alvos posicionais)
git-sync status repo-a repo-b

# Sincronizar via fast-forward todos os repositórios com alterações no remote
git-sync pull --all

# Sincronizar repositórios específicos por nome
git-sync pull repo-a repo-b

# Simulação dry-run de push para repositórios com commits pendentes
git-sync push --dry-run --all

# Enviar commits pendentes de todos os repositórios
git-sync push --all

# Enviar commits de repositórios específicos
git-sync push repo-a repo-b

# Listar alterações não comitadas ou não rastreadas em todos os repositórios
git-sync dirty

# Listar alterações não comitadas ou não rastreadas em repositórios específicos
git-sync dirty repo-a

# Inspecionar worktrees vinculadas (somente anomalias no modo compacto)
git-sync worktree list

# Limpar metadados obsoletos de worktrees vinculadas (use --preview antes)
git-sync worktree prune --preview
git-sync worktree prune

# Auditar identidades de commit Git e conformidade de e-mail noreply nos repositórios
git-sync identity check --human

# Padronizar identidade de commit em todos os repositórios (simule antes com --dry-run)
git-sync identity set --all --name "seu-nome" --email "id+user@users.noreply.github.com" --dry-run
git-sync identity set --all --from-config
```

## Desenvolvimento

### Estrutura do Projeto

```text
├── src/git_sync/       # CLI parser principal, motor de execução, UI e telemetria
│   ├── engine/         # Abstração de subshell Git e concorrência adaptativa
│   └── ui/             # Formatadores e relatores de progresso no terminal
├── tests/              # Suítes de testes unitários e de integração
├── scripts/            # Scripts de instalação global e empacotamento
├── docs/adr/           # Registros de Decisão de Arquitetura (ADRs)
├── .agent/             # Diretrizes de agentes, skills e base de conhecimento
├── .env.example        # Modelo de esquema de variáveis de ambiente
└── pyproject.toml      # Metadados do pacote e configurações de ferramentas
```

### Comandos de Validação

```bash
# Executar a suíte de testes unitários
python3 -m unittest discover -s tests

# Verificar compilação e sintaxe de bytecode
python3 -m py_compile src/git_sync/*.py tests/*.py scripts/*.py

# Teste de execução rápida (smoke test) da CLI
python3 -m git_sync.cli status --no-fetch
```

### Empacotamento e Distribuição

```bash
# Construir pacotes de distribuição fonte (sdist) e wheel binário
python3 scripts/build.py

# Auditar metadados e higiene dos pacotes de distribuição
python3 scripts/build.py --check-dist

# Limpar artefatos de build transitórios
python3 scripts/build.py --clean

# Instalar o pacote wheel localmente (ou via PyPI: pip install git-sync-cli)
pip install dist/git_sync_cli-*.whl
```

## Licença

Distribuído sob a licença [MIT](LICENSE).
