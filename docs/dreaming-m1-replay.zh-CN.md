# M1 离线合成回放

在仓库根目录使用 Python 3.11 或 3.12、Git 和标准库运行。完整 Hook 测试另需 Git 可执行的 POSIX shell，以及 PATH 中的 `python`。

```sh
python -B tests/test_dreaming_replay.py --report
python -B -m unittest discover -s tests -v
python -B scripts/check-repo-hygiene.py
python -B scripts/audit-freshness.py --root examples/demo-vault --today 2026-11-27 --strict
```

回放只使用 [Hermes 合成事件](../tests/fixtures/hermes.json) 和临时 Git 库。测试预置内容领域卡，调用确定性抽取替身，核对原话、公告例外和目标差异后模拟核准。共享合并底层校验原字节并提交单卡。测试在库外的临时目录保存 lineage，删除模拟客户端缓存后复查，退出即清理。无需密钥、模型服务、真实索引或 P3 配置。

读标准输出的 JSON 即可核对两类结果。两份新库各自生成相同的稳定报告，只打印一份。首次 `first` 应有 1 个候选、1 票、1 次替身调用和 1 次提交，Scope 为 `domain:content-media`。本夹具的原文切片为 93 B。原库复跑的 `repeat` 应保持候选与结果指纹不变，新增票、调用和提交均为 0。

拒绝用例由测试断言，失败时命令返回非零。输入为带本地来源标记的结构化夹具，复述、引用和过程性步骤使用合成元数据判定。结果只证明合成合同，不衡量真实抽取质量。Windows 无法创建符号链接时，别名测试用模拟解析结果覆盖准入分支。
