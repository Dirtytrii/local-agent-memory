# M2-D 单端口只读 MCP Scope Filter 与 Form B 直连配置

M2-D 完成 Dreaming 2.0 后端引擎的最后一块拼图——在单一回环只读 MCP 端口上落实 **D1 Scope 硬隔离**：

1. **前置 Scope 解析与隔离检索引擎**（`scripts/dreaming_m2/scope_filter.py`）：
   - 同时兼容 URL 参数预绑（`?profile=<name>` / `?scope=<s1,s2>`，面向 Hermes 多 Profile）与工具调用显式 `scope` / `cwd`（面向全局共用 `mcp_config` 的 Codex / Antigravity）。
   - 工具参数只能**收窄** URL 预绑上限，严禁越权扩容（`scope_escalation_forbidden`）。
   - 硬拒 `all_projects=true`、通配符、`unscoped` 盲扫、路径穿越、`Restricted`/`archive`/`pending` 及全部写工具（仅暴露 `bm_search`/`bm_read`/`bm_context`/`bm_list`/`bm_find`）。
   - 先确定允许文件集合再检索，内存缓存按 `frozenset(scopes)` 隔离，`bm_context` 屏蔽跨 Scope 链接，离线 `_index.md` 兜底严格限定在当前 Scope 内。
2. **回环只读 MCP 服务与 Dashboard 接口**（`scripts/dreaming_m2/mcp_proxy.py` & `http_api.py`）：
   - `ScopedMcpServer` 强制仅绑定 `127.0.0.1`，校验 `Host` 与 `Origin`；JSON-RPC 越界或写操作统一返回 `-32001` 安全错误码（不泄漏越界路径或正文）。
   - `DreamingApiServer` 新增可选 `scope_registry` 与 `GET /api/mcp/config`，直接为前端 Form B 卡片生成可复制配置与实时可见卡片清单。

## CLI 用法示例

```sh
python -B scripts/dreaming-mcp-proxy.py serve --registry /path/to/scope-registry.json --port 8765
python -B scripts/dreaming-mcp-proxy.py inspect --registry /path/to/scope-registry.json --profile media
python -B scripts/dreaming-mcp-proxy.py client-config --registry /path/to/scope-registry.json --client hermes --profile media
```

## 本地验证命令

```sh
python -B -m unittest tests.test_m2d_scope_filter -v
python -B -m unittest discover -s tests -v
python -B tests/test_dreaming_replay.py --report
python -B scripts/check-repo-hygiene.py
python -B scripts/audit-freshness.py --root examples/demo-vault --today 2026-11-27 --strict
```
