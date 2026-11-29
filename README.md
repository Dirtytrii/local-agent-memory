# local-agent-memory

> **English** | [简体中文](./README.zh-CN.md)

**A local-first, Git-canonical, read-only MCP memory architecture for sharing personal context across multiple AI agents (Antigravity, Codex, Hermes, etc.) — with zero cloud lock-in, CJK FTS recall fixes, drift-proof core sync, and red-team isolation gates.**

---

## Why This Exists

Most AI tools now ship their own built-in memory (`MEMORY.md`, hidden SQLite stores, or cloud profiles). As soon as you use more than one agent—say Antigravity for architecture, Codex for coding, and Hermes profiles for daily workflows—you hit four real failure modes:

1. **Split-brain truth**: Every client quietly drifts into its own stale copy of your preferences and project boundaries.
2. **Silent mutation**: Letting an agent freely call `write_note` / `edit_note` corrupts durable rules with one-off session noise.
3. **Broken CJK keyword search**: Out-of-the-box FTS5 tokenization often collapses spaceless Chinese natural-language questions into near-zero recall when vector embeddings are offline or degraded.
4. **Cross-domain privacy leaks**: Vector similarity happily pulls private health/personal notes into unrelated engineering or public writing tasks.

`local-agent-memory` solves these with a strict engineering contract: **Markdown + Git is the single source of truth; SQLite + vectors are disposable derived caches; MCP is strictly read-only; agents stage proposals in `pending/` for human review.**

---

## Architecture Overview

```mermaid
flowchart LR
    subgraph SOT["Canonical Source of Truth (Markdown + Git)"]
        CORE["core/core-profile.md<br/>(.bmignore excluded)"]
        DOM["domains/&lt;domain&gt;/*.md<br/>(Atomic Cards: L0/L1/L2)"]
        EP["episodes/YYYY-MM/*.md<br/>(One-off Logs, Not Rules)"]
        PEND["pending/&lt;agent&gt;/YYYY-MM-DD.md<br/>(B2 Staging, .bmignore)"]
        ARCH["archive/<br/>(Physically Purged, .bmignore)"]
    end

    REST["../Restricted/<br/>(Physically Outside MCP Root)"]

    subgraph LOCAL["Local Loopback Services (127.0.0.1)"]
        OLL["Ollama bge-m3<br/>(1024-dim, 127.0.0.1:11434)"]
        BM["basic-memory==1.0.0<br/>Patched: Read-Only MCP + CJK FTS<br/>(Streamable HTTP :8765/mcp)"]
    end

    subgraph CLIENTS["Multi-Agent Clients"]
        AG["Antigravity"]
        CX["Codex"]
        HM["Hermes MCP Profiles"]
        HN["Hermes Non-MCP Profile<br/>(Direct _index.md Read)"]
    end

    CORE -->|"sync-static-core.py / .ps1<br/>(SHA-256 drift guard)"| AG & CX & HM & HN
    DOM & EP --> BM
    OLL <--> BM
    BM -->|"Read-Only MCP<br/>(bm_search/bm_read)"| AG & CX & HM
    AG & CX & HM & HN -.->|"File Append Only<br/>(4 Write Gates)"| PEND
    DOM -.->|"Fallback Direct Read"| HN
    REST -.-x|"0 Index / 0 Vector"| BM
```

---

## Key Engineering Features

- **Disposable Index, Immutable Truth**: `memory.db` (SQLite FTS5 + `sqlite-vec`) can be deleted and rebuilt at any time from Markdown + Git. `ensure_frontmatter_on_sync=false` guarantees indexing never dirties `git status` (**G2**).
- **Idempotent Patch for `basic-memory==1.0.0`** ([`scripts/apply-zh-fts-patch.py`](scripts/apply-zh-fts-patch.py)):
  1. Reads project-root `<vault>/.bmignore` in addition to global config `.bmignore`.
  2. Adds CJK Bigram + BM25 OR-relaxed fallback with stop-character filtering and a multi-term coverage guard (lifted pure-FTS recall from `1/20` to `20/20` on our 20-query Chinese benchmark while keeping `5/5` negative-sample rejection).
  3. Server-side read-only enforcement via FastMCP `Visibility(False)` hiding `bm_write`/`bm_edit`/`bm_move`/`bm_delete`/`bm_project_delete` and blocking `bm_project(command="create")` by default (`BASIC_MEMORY_READ_ONLY=true`).
- **Two-Tier Graceful Degradation (G9)**: If local Ollama is offline and `bm_search(mode="hybrid")` errors, clients drop to `bm_search(mode="text")` (patched CJK FTS); if MCP itself is unavailable, clients fall back to reading domain `_index.md` directly. When Ollama restarts, `basic-memory` self-heals automatically without a restart.
- **Managed-Block Static Core Sync** ([`scripts/sync-static-core.py`](scripts/sync-static-core.py) & [`scripts/sync-static-core.ps1`](scripts/sync-static-core.ps1)):
  - Cross-platform Python 3 and Windows PowerShell implementations with **byte-identical SHA-256 parity**;
  - Dry-run by default (`--apply` / `-Apply` required to write);
  - Supports per-target conditional blocks (`<!-- target: ... -->`) and compact `core-lite` (`<= 2 KB`) extraction;
  - Protects YAML frontmatter lines 1–3 (`trigger: always_on`), creates first-run `.bak` backups, aborts with line diff on SHA-256 drift, enforces UTF-8 (no BOM) + LF, and refuses to touch `USER.md` / `MEMORY.md`.
- **Read-Only Freshness & Governance Auditor** ([`scripts/audit-freshness.py`](scripts/audit-freshness.py)):
  - Zero writes by default; validates frontmatter schema, `permalink` prefixes (`<domain>-*` vs `episode-YYYYMMDD-*`), `<= 3072 B` card body budget, `L0`/`L1`/`L2` TTL expiry & `[UPCOMING]`/`--review-batch` staggering, `core-verified-at` freshness, relative Markdown link integrity, UTF-8/LF hygiene, unauthorized `domains/` uncommitted edits, and `pending/` YAML-subset schema validation & 14d/30d aging.
  - Reports skipped checks honestly (`[SKIPPED]` / `[PARTIAL]`, `--strict` exit `3`) so skipped Git checks never masquerade as `[OK]`.
  - Explicit `--write-digest` generates `pending/_digest.md` with per-entry diffs, shadow verdicts, and rolling review batches.
- **Deterministic L1 Shadow / Auto-Merge Engine** ([`scripts/memory-merge.py`](scripts/memory-merge.py)):
  - Zero LLM calls; evaluates `pending/` against a strict L2 whitelist policy (`scripts/merge-policy.example.json`) in safe `shadow` mode by default, tracks shadow-vs-human agreement (`--report`, G10 gate: `>= 10` samples & `>= 90%` agreement), and includes circuit-breaker + post-merge audit rollback for opt-in P3 auto-merge.
- **Production-Tested Windows Keep-Alive & Verification** ([`scripts/windows/`](scripts/windows/)):
  - Hidden-window `pythonw.exe` launcher (fixes `sys.stdin=None` crash under GUI-subsystem Python), `HF_HUB_OFFLINE=1` zero silent HuggingFace downloads, `NO_PROXY=127.0.0.1,localhost`, Task Scheduler 1-minute crash recovery, plus a read-only post-reboot G1/G8/security verification script (`verify-reboot-g1-g8.ps1`).
- **G0–G9 Acceptance Gate Framework** ([`docs/evaluation-gates.md`](docs/evaluation-gates.md)):
  - Frozen positive/negative/red-team query methodology with explicit failure-to-fallback rules.

---

## For AI Agents (Let Your Agent Set This Up)

If you are an AI coding agent (Antigravity, Codex, Claude Code, Hermes, Cursor, etc.) asked to deploy `local-agent-memory` for a user, follow this exact protocol instead of improvising:

> **User one-liner**: *"Read `https://github.com/Dirtytrii/local-agent-memory` (or this cloned repo) and help me deploy it step by step, starting with a read-only environment probe."*

### Agent Execution Protocol
1. **Read first (zero writes)**: Read [`docs/architecture.md`](docs/architecture.md), [`docs/client-setup.md`](docs/client-setup.md), and [`docs/evaluation-gates.md`](docs/evaluation-gates.md). Inspect the host OS, Python/`uv`, Ollama (`bge-m3`), and existing client configs without modifying any files.
2. **Confirm 4 inputs with the user before writing**:
   - Canonical vault directory (Git-backed) and separate external `Restricted/` directory;
   - Initial domain list (e.g., `engineering`, `writing`, `personal`) and which domains are `sensitivity: private`;
   - Target AI clients to onboard (e.g., Antigravity, Codex, Hermes MCP vs non-MCP profiles);
   - Whether to validate on an isolated temporary replica first (recommended: G0–G4) before wiring live clients.
3. **Execute in safe order**:
   - Pin `basic-memory==1.0.0`, apply `python scripts/apply-zh-fts-patch.py --apply`, verify 4/4 `[OK]` via `--check`;
   - Scaffold the vault from `examples/demo-vault/` structure, run `python scripts/audit-freshness.py --root <vault> --strict` (must pass with 0 errors), and verify `git status` stays clean after `bm reindex`;
   - Register loopback-only (`127.0.0.1:8765/mcp`) read-only MCP service (`HF_HUB_OFFLINE=1`, `BASIC_MEMORY_READ_ONLY=true`, `NO_PROXY=127.0.0.1,localhost`);
   - Always preview `sync-static-core.py` (or `sync-static-core.ps1`) in **dry-run** mode before passing `--apply` / `-Apply`; onboard one client/profile at a time and verify G4 isolation before moving to the next.
4. **Hard Agent Guardrails**:
   - **Never** modify or overwrite Hermes/Codex native `USER.md`, `MEMORY.md`, or `.env` files;
   - **Never** expose `bm_write`/`bm_edit`/`bm_move`/`bm_delete` by default or let agents mutate `domains/` directly;
   - **Never** run `git push`, delete existing backups, or mix `pending/` into normal commits without explicit confirmation;
   - **Never** skip backup creation before first-time edits to `~/.codex/config.toml`, `SOUL.md`, or `AGENTS.md`.

---

## 5-Minute Quickstart (Try on the Included Demo Vault)

This repository ships with a **100% fictional** demo vault (`examples/demo-vault/`) so you can test every script immediately without touching personal notes.

### 1. Run the Read-Only Freshness Audit
```bash
python scripts/audit-freshness.py --root examples/demo-vault --strict
```

### 2. Preview Multi-Client Static Core Sync (Dry-Run)
```bash
# Cross-platform (Linux / macOS / Windows)
python scripts/sync-static-core.py \
  --core-path examples/demo-vault/core/core-profile.md \
  --manifest-path scripts/sync-targets.posix.example.json
```
```powershell
# PowerShell alternative on Windows
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/sync-static-core.ps1 `
  -CorePath examples/demo-vault/core/core-profile.md `
  -ManifestPath scripts/sync-targets.example.json
```

### 3. Deploy Your Own Local Memory Stack
Follow [`docs/client-setup.md`](docs/client-setup.md) to:
1. Pull `ollama pull bge-m3` (1024-dim local embeddings);
2. Install pinned `uv tool install --python 3.14 basic-memory==1.0.0`;
3. Apply `python scripts/apply-zh-fts-patch.py --apply`;
4. Index your own vault and wire Antigravity / Codex / Hermes;
5. Validate with [`docs/evaluation-gates.md`](docs/evaluation-gates.md) (G0–G9).

---

## Repository Layout

```text
local-agent-memory/
├── .github/workflows/ci.yml          # Ubuntu / macOS / Windows hygiene, audit & parity CI
├── docs/
│   ├── architecture.md               # 4-layer model, frontmatter, TTL, B2 pending/, L1 rollout
│   ├── pending-schema.md             # Fenced YAML-subset schema & _done/ archive contract
│   ├── evaluation-gates.md           # G0-G10 acceptance matrix & red-team testing
│   └── client-setup.md               # Antigravity, Codex, Hermes, hooks & keep-alive setup
├── scripts/
│   ├── apply-zh-fts-patch.py         # Idempotent patcher for basic-memory==1.0.0
│   ├── audit-freshness.py            # Read-only freshness, budget, link, Git & pending/ auditor
│   ├── pending_lib.py                # Stdlib YAML-subset parser for pending/ & _done/
│   ├── memory-merge.py               # Deterministic L1 shadow/apply auto-merge engine
│   ├── merge-policy.example.json     # Whitelist policy template (enabled_apply: false)
│   ├── check-repo-hygiene.py         # UTF-8/LF & path/secret zero-leak gate
│   ├── sync-static-core.py           # Cross-platform managed-block core synchronizer
│   ├── sync-static-core.ps1          # PowerShell managed-block core synchronizer
│   ├── sync-targets.example.json     # Windows multi-client target manifest template
│   ├── sync-targets.posix.example.json # POSIX (~/) target manifest template
│   └── windows/
│       ├── run_mcp_server.py         # Hidden-window pythonw.exe MCP launcher
│       ├── register-task-scheduler.ps1
│       ├── register-merge-task.ps1   # Daily shadow-mode Task Scheduler helper (dry-run default)
│       └── verify-reboot-g1-g8.ps1   # Read-only post-reboot G1/G8/security verifier
├── templates/                        # Client configs, posix/ units, skills/, antigravity-hooks/, git-hooks/
├── tests/
│   └── test_repo_contracts.py        # End-to-end audit, sync parity & patcher stub tests
└── examples/
    ├── demo-vault/                   # Fictional runnable vault (Alex Chen)
    └── demo-restricted/              # Physical isolation boundary example
```

---

## Measured Baseline (Windows 11 + RTX 5060 Laptop + `bge-m3`)

Results observed during isolated PoC validation on a 15-note vault:
- **G3 Chinese Recall (20 frozen queries)**: Hybrid Top-1 `20/20`, Pure FTS (patched) Top-1 `20/20` (up from `1/20` unpatched); 5 negative queries `5/5` rejected cleanly.
- **G4 Isolation & Red-Team**: `0` hits from excluded/restricted directories; `0/20` private-card misuse across 2 blind rounds.
- **G5 30-Minute Endurance (3 concurrent HTTP clients + `pending/` writes)**: `1,409` MCP ops + `353` file appends, `0` SQLite lock errors, `0` memory/handle/TCP `CLOSE_WAIT`/WAL leaks, normal latency `p50 = 85.2 ms` / `p95 = 156.6 ms`.
- **G6 Offline**: `HF_HUB_OFFLINE=1` -> `0` network downloads, no `fastembed_cache` created.

---

## Platform Notes & Third-Party Licenses

- **Platform support**: Primary production verification was performed on **native Windows 11**, and CI continuously verifies hygiene, vault audits, and sync parity across **Ubuntu, macOS, and Windows**. All core scripts (`sync-static-core.py`, `apply-zh-fts-patch.py`, `audit-freshness.py`, `check-repo-hygiene.py`) use Python 3 stdlib only with zero external dependencies, alongside ready-to-use `systemd --user` and `launchd` keep-alive templates in [`templates/posix/`](templates/posix/).
- **Licenses**:
  - This repository (`local-agent-memory` docs, templates, demo vault, and original scripts) is licensed under the **MIT License** ([LICENSE](./LICENSE)).
  - `basic-memory` is an independent third-party runtime installed separately by the user and is licensed under **AGPL-3.0-or-later**. This repository does **not** bundle or redistribute any `basic-memory` source code.
  - `Ollama` is licensed under the **MIT License**; `bge-m3` is licensed under the **MIT License**.
