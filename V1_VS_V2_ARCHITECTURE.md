# Module Agent v1 与 v2 架构对比

对比基于 WSL 中的两个实际工作树。v1 为 `/usr/agent/module-agent`，当时的 `HEAD` 为 `c4154a0`。v2 为 `/usr/agent/module-agent-v2`，当时的 `HEAD` 为 `81812a9`，验证包含此前迁移及 Sprint 3 的工作树变更。

| 维度 | v1 · LangGraph | v2 · Python 状态机与 PostgreSQL |
| --- | --- | --- |
| 工作流编排 | 模块构建和文献处理使用 LangGraph `StateGraph`。模块构建通过 `CompiledStateGraph` 等待和恢复。 | 模块构建用 Python 显式推进节点。文献完成、论文选择和代码完成有各自的等待状态及恢复入口。文献处理使用顺序调用。 |
| 状态持久化 | `AsyncPostgresSaver` 保存 LangGraph 检查点。 | `module_workflow_states` 保存当前节点、JSONB 状态和已接受的 Code Run ID。PostgreSQL advisory lock 按 run 串行化写入，单元测试使用同一端口的内存实现。 |
| `src` 静态导入 | `langgraph` 14 处，`langchain_core` 3 处 | 两者均为 0 |
| `src`、`tests`、`scripts`、`migrations` 静态导入 | `langgraph` 29 处，`langchain_core` 3 处 | 两者均为 0 |
| OpenAPI | 35 个路径，37 个 HTTP 操作 | 35 个路径，37 个 HTTP 操作。37/37 的方法、路径及请求与响应操作定义匹配。 |
| 默认 WSL 测试 | 1,419 通过，9 跳过，合计 1,428 | 1,422 通过，11 跳过，合计 1,433 |

状态定义、生产存储和数据库表分别见 [WorkflowStateStore](src/module_agent/workflow/state_store.py)、[PostgresWorkflowStateStore](src/module_agent/workflow/adapters/database/state_store.py) 和 [迁移 `2a1e78204e6b`](migrations/versions/2a1e78204e6b_create_module_workflow_states.py)。

## OpenAPI 兼容性

分别在两个工作树中生成 `create_app().openapi()`，按 `(HTTP 方法, 路径)` 比较操作，再比对组件 schema。37 个操作中，36 个操作定义完全相等，剩余 1 个操作仅变更 `GET /api/workflow/runs/{run_id}/resources` 的说明文字。原有 78 个组件均保留，唯一的字段变化是 `CodeArtifact` 增加了可选数组 `evidence_harness_trace`。该数组的元素类型 `HarnessStepRecord` 是第 79 个组件，旧产物缺少该字段时读取为空列表。

## 故障注入验证

v2 的以下 **7 个用例全部通过**。测试使用内存状态存储、模拟消息和重建工作流实例验证故障后的行为。默认测试中，3 个需要 PostgreSQL 的工作流恢复用例被跳过。[故障注入用例](tests/workflow/test_v2_engine_fault_injection.py) · [PostgreSQL 恢复用例](tests/integration/test_postgres_workflow_resume.py)

- 选论文记录已保存、工作流推进前进程退出。重启后重新提交选择只派发一次代码任务。
- 代码完成事件已被处理、ACK 前进程退出。重投完成 ACK，状态保持已完成，代码只入队一次，验证只记录一次。
- 取消后或超时后的迟到回调（2 个用例）保持终止状态。超时任务可以通过显式恢复继续处理。
- 旧代码尝试的完成回调保持当前等待状态，新尝试的回调可以推进工作流。
- 旧文献任务回调保持当前等待状态，当前任务的回调可以推进工作流。
- 代码完成回调读取过程中发生取消，保留等待快照并且未开始验证。

## 有界循环

- **沙箱修复**。两个工作树都具备 `ValidationRepairLoop`。它只处理沙箱验证失败且已有生成实现的复现产物，修补实现并重新执行既定验收测试。`max_repair_rounds` 默认 `0`，可设为 `0–5`。验证结果达到 `passed` 或 `partial`、连续出现相同的失败签名、修复异常、工作流要求停止或预算用完时结束。[修复实现](src/module_agent/workflow/repair.py) · [验证策略](src/module_agent/validation/domain/request.py)
- **仓库证据补查**。Sprint 3 在 v2 的 Code Agent 工厂中启用。只有初始候选都低于置信度门槛（默认 `0.7`）时才发起只读查询。查询基于作者与标题缩写、DOI、方法名及标题词等线索，默认最多 `3` 步，可设为 `1–5`。每步按规范化仓库键去重，使用原有确定性评分器重新评分。达到门槛、连续两步无新增仓库、查询耗尽、步数用完或查询失败时停止。每步记录动作、查询、新增数、最高分及停止原因，随产物持久化并在 Markdown 报告中展示。[补查实现](src/module_agent/code/application/harness.py) · [报告实现](src/module_agent/workflow/report.py)

## WSL 验证

```powershell
wsl --cd /usr/agent/module-agent-v2 -- .venv/bin/pytest -q
wsl --cd /usr/agent/module-agent-v2 -- .venv/bin/ruff check src tests scripts
wsl --cd /usr/agent/module-agent-v2 -- .venv/bin/basedpyright src --level error
```

v2 的 1,422 个通过用例中包含 Sprint 3 新增的 11 个补查用例及 7 个故障注入用例。跳过的 11 个用例包括 10 个需要 PostgreSQL 或 RabbitMQ 环境的集成测试和 1 个缺少本地试点数据的测试。Ruff 全部通过，BasedPyright 报告 0 个错误、0 个警告、0 条备注。
