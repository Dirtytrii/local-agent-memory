# M2-C 统一批量应用底座、五态队列、零模型带走与本地 API

M2-C 在不破坏 M1 / M2-A / M2-B 既有契约的前提下，打通 Dreaming 2.0 面向本地 Dashboard 的全部后端接口：

1. **统一批量应用底座**（`scripts/dreaming_m2/batch_apply.py`）：
   - 直接复用 `scripts/memory-merge.py` 的单写者锁、小节定位、合并校验与原子替换（零第二套写入栈）。
   - 满足 **D9 批原子语义**：同卡多条变更聚合为 1 次原子写入、每张改动卡片生成 1 个细颗粒独立 Git 提交（绝不 stage `pending/`，提交信息不含原话证据）、批末仅触发 **1 次 `reindex`**；纯状态变更（拒绝/搁置）0 写、0 提交、0 重建。
   - 若批末 `reindex` 失败则保持 `reindex_pending`，通过 `recover_reindex()` 仅重试索引且不重复提交；`revert_candidate()` 在目标 SHA-256 不一致或工作树脏时返回 `status="conflict"`，绝不静默覆盖。
2. **统一五态队列与零模型带走**（`scripts/dreaming_m2/queue_view.py`）：
   - 合并夜间候选与白天 `pending/`（标明 `[交互直写 · 仅含条目引文]`），清缓存导致夜间原始切片缺失时自动置 `can_apply=False`，白天交互条目不受影响。
   - 形态 A 开场胶囊与形态 C 直接接力包均为零模型确定性输出，默认跳过 `health` / 非 `normal` 内容、强制过 `check_export_egress()` 并自动注册反向回声指纹；提供 `capsule_version_diff()` 对比上次复制后的卡片变更。
3. **本机 `127.0.0.1` HTTP JSON API**（`scripts/dreaming_m2/http_api.py` & `scripts/dreaming-server.py`）：
   - 强制仅允许绑定 `127.0.0.1`；全部请求校验 `Host` 并拒绝 URL query 传 token；所有 `POST` 强制校验同源 `Origin`（若有）与 `X-Dreaming-Session-Token` 请求头（常量时间比对）。

## 主要端点

- `GET`: `/api/health`、`/api/queue`、`/api/profile`、`/api/archive/search`、`/api/archive/context`、`/api/budget`
- `POST`（需 `X-Dreaming-Session-Token`）: `/api/queue/state`、`/api/queue/apply`、`/api/queue/revert`、`/api/export/capsule`、`/api/export/handoff`

## 本地验证命令

```sh
python -B -m unittest tests.test_m2c_queue_api -v
python -B -m unittest discover -s tests -v
python -B tests/test_dreaming_replay.py --report
python -B scripts/check-repo-hygiene.py
python -B scripts/audit-freshness.py --root examples/demo-vault --today 2026-11-27 --strict
```
