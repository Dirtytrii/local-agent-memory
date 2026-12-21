# M2-B 学习引擎：出境安检、双预算硬熔断、防回声与倒序折叠

M2-B 在 M2-A 隔离档案库之上补齐 Dreaming 2.0 的提炼引擎底座（全部通过纯离线合成替身验证，不调用真实云端模型或读取个人会话）：

1. **Codex `.zst` 路径回退**（`scripts/dreaming_m2/adapters.py`）：
   - `resolve_codex_rollout_path()` 在声明根边界内安全尝试 `.jsonl` → `.jsonl.zst` → `.jsonl.gz`，拦截 `Restricted` / `AgentMemoryRestricted` / `no_dream` 及越界路径。
2. **统一出境安检**（`scripts/dreaming_m2/egress.py`）：
   - 发起预算预占与网络调用前强制拦截密钥、真实宿主机路径、受限标记、`unscoped` / `local_only` / `private` 外发与未授权云调用。
   - 同时提供 `check_export_egress()` 供胶囊、接力包和分享卡复用。
3. **单日 Token + USD 费用双硬熔断账本**（`scripts/dreaming_m2/budget.py`）：
   - 基于 SQLite `BEGIN IMMEDIATE` 事务跨重启保留预占；计价未知拒绝发起；超时保留最坏预占防透支；正常结算释放差额；本地 Ollama 按 0 美元计入 Token 额度。
4. **可插拔抽取器与双向防回声**（`scripts/dreaming_m2/extractors.py`）：
   - 支持 `DeterministicStubExtractor`、仅限回环地址的 `OllamaExtractor` 与显式配置的 `CloudExtractor`（可挂接升级模型，绝不静默切换供应方）。
   - `verify_proposals()` 逐字节核验用户原话与 Scope，拒绝永久 `workaround`，并对 `bm_read` 正向回声和已导出胶囊指纹反向回声计 0 票。
5. **30/180 天倒序回溯与折叠**（`scripts/dreaming_m2/scheduler.py`）：
   - 严格生成 6 片左开右闭 `(start, end]` 时间窗（`baseline_30d` → `hist_151_180d`），按水位幂等续跑；预算/超时暂停不推进游标；基线候选推翻旧规自动折叠（保留明确例外），拒绝基线时自动展开被折叠旧项；坚持严格五态枚举（`pending|applied|rejected|snoozed|reverted`）。

## CLI 用法示例

```sh
python -B scripts/dreaming-engine.py plan-backfill \
  --state-db /path/to/dreaming/state.db --run-id demo-r1 \
  --cutoff 2026-12-21T00:00:00+00:00 --json

python -B scripts/dreaming-engine.py run-backfill \
  --archive-db /path/to/dreaming/archive.db \
  --state-db /path/to/dreaming/state.db \
  --budget-db /path/to/dreaming/budget.db \
  --run-id demo-r1 --source-id demo-src --client hermes \
  --locator /path/to/demo/state.db --root /path/to/demo \
  --mapping domain:content-media --authorized --provider stub --json

python -B scripts/dreaming-engine.py budget-status \
  --budget-db /path/to/dreaming/budget.db --day-key 2026-12-21 --json

python -B scripts/dreaming-engine.py candidates \
  --state-db /path/to/dreaming/state.db --json
```

## 本地验证命令

```sh
python -B -m unittest tests.test_m2b_learning_engine -v
python -B -m unittest discover -s tests -v
python -B tests/test_dreaming_replay.py --report
python -B scripts/check-repo-hygiene.py
python -B scripts/audit-freshness.py --root examples/demo-vault --today 2026-11-27 --strict
```
