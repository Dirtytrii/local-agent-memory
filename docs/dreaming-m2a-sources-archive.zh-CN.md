# M2-A 零模型来源盘点、去噪预筛与隔离 FTS5 档案库

M2-A 在不调用任何云端或本地模型、也不改动 M1 既有契约的前提下，补齐 Dreaming 2.0 的第一段数据底座：

1. **准入与隐私硬拦截**（`scripts/dreaming_m2/admission.py`）：
   - 在读取正文或查询 SQLite `messages` 前，强制阻断 `Restricted` / `AgentMemoryRestricted` / `no_dream` 路径、符号链越界、硬链别名、`sensitivity=restricted` 及未授权来源。
   - 离线档案库允许 `unscoped` 先入库检索，但明确标记 `cloud_egress_allowed=False`。
2. **多端只读适配器**（`scripts/dreaming_m2/adapters.py`）：
   - 原生端：`codex`（`state_5.sqlite` 元数据预检 + `.jsonl`/`.jsonl.gz`/`.jsonl.zst`）、`hermes`（只读 `state.db`，区分交互与 `cron`/automation，保留 `bm_read` 与 `parent_session_id`）、`antigravity`（`transcript.jsonl` / brain 目录）。
   - 官方导出与轻量输入：`chatgpt_export`（ZIP 防 zip-slip 与 200 MiB 单条目上限）、`gemini_export`、`markdown_export`、`paste`。
   - `.jsonl.zst` 自动尝试 `compression.zstd` → `zstandard` → `zstd -dc`，不可用时在预检报告 `unsupported_compression` 缺口。
3. **档案保真与模型输入去噪分离**（`scripts/dreaming_m2/prefilter.py` & `archive_store.py`）：
   - `archive.db`（置于 `AgentMemoryDreaming/`，独立于 `AgentMemory/` 与 Git）完整保留原文代码块、表格与公式，提供零扩展中文 Bigram SQLite FTS5 秒搜、`±2` 轮上下文窗口以及四类清理语义（清缓存/重建、断来源、删单次导入、彻底移除、降级 `private`）。
   - `prefilter_session()` 仅针对允许来源的清洗结果统计 `reduction_ratio`，剥离非用户轮次、`<SYSTEM_MESSAGE>`、`AGENTMEMORY:CORE:BEGIN/END`、`<user_rules>`、`<ADDITIONAL_METADATA>`、Codex/Agent 注入包装（如 `# AGENTS.md instructions for ...`、审批/评审子代理上下文提示，以及按行锚定的 `<INSTRUCTIONS>`、`<environment_context>`、`<collaboration_mode>`、`<skills_instructions>`、`<permissions instructions>`、`<app-context>`、`<turn_aborted>`、`<subagent_notification>`、`<recommended_skills>`、`<recommended_plugins>` 块）、`<USER_REQUEST>` 外层分隔符与大代码块；行内提及上述标签名不会误删或误隔离，未闭合边界整条隔离；存活片段均附带回指原文 UTF-8 字节的精确区间。

## CLI 用法示例

```sh
# 1. 元数据只读预检（不读正文）
python -B scripts/dreaming-archive.py preflight \
  --source-id hermes-demo --client hermes \
  --locator /path/to/demo/state.db --root /path/to/demo \
  --mapping domain:content-media --json

# 2. 显式授权入库并输出清洗削减报告
python -B scripts/dreaming-archive.py ingest \
  --source-id hermes-demo --client hermes \
  --locator /path/to/demo/state.db --root /path/to/demo \
  --mapping domain:content-media --authorized \
  --db /path/to/dreaming/archive.db --json

# 3. 跨平台 FTS5 检索与上下文窗口
python -B scripts/dreaming-archive.py search \
  --db /path/to/dreaming/archive.db --query "正式公告" --json

python -B scripts/dreaming-archive.py context \
  --db /path/to/dreaming/archive.db --session-uid <uid> --seq 3 --json

# 4. 四类清理语义
python -B scripts/dreaming-archive.py cleanup --db /path/to/dreaming/archive.db clear-cache --json
python -B scripts/dreaming-archive.py cleanup --db /path/to/dreaming/archive.db rebuild-cache --json
python -B scripts/dreaming-archive.py cleanup --db /path/to/dreaming/archive.db disconnect --source-id hermes-demo --json
python -B scripts/dreaming-archive.py cleanup --db /path/to/dreaming/archive.db delete-import --import-id <imp-id> --json
python -B scripts/dreaming-archive.py cleanup --db /path/to/dreaming/archive.db downgrade-private --source-id hermes-demo --json
python -B scripts/dreaming-archive.py cleanup --db /path/to/dreaming/archive.db purge-source --source-id hermes-demo --json
```

## 本地验证命令

```sh
python -B -m unittest tests.test_m2_sources_archive -v
python -B -m unittest discover -s tests -v
python -B tests/test_dreaming_replay.py --report
python -B scripts/check-repo-hygiene.py
python -B scripts/audit-freshness.py --root examples/demo-vault --today 2026-11-27 --strict
```
