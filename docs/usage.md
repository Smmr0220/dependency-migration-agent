# 把迁移 Agent 用在自己的仓库

[项目首页](../README.md) · [先试 GeoJSON](../cases/geojson-pydantic/README.md) · [Jinja 和 MarkupSafe](../cases/cross-dependency/README.md)

## 准备一次任务

先确定要保住的行为。例如“模板渲染后，已标为安全的 HTML 不会被重复转义”。选择包含这种行为的测试，准备同一份仓库代码能够使用的两套 Python 环境。仅升级依赖时，尽量固定 Python 版本和无关包。

以[示例任务](../cases/service/geojson-submit.json)为起点另存一份。字段定义见[任务解析代码](../corecoder/migration/submission.py)。

| 字段 | 填写方式 |
| --- | --- |
| `repository`、`ref` | 本地 Git 仓库和提交。建议用完整提交哈希，工作区未提交修改不会带入。 |
| `editable` | 相对于该仓库的生产代码目录或单个文件。仅修改获准的已有 Python 文件。 |
| `old_python`、`target_python` | 已装好依赖的两个解释器路径。Agent 不代替用户安装或升级环境。 |
| `upgrades` | 每项写明 `package`、`old_version` 和 `target_version`。可附本地 `guide`、出处 `guide_url` 与内容指纹 `guide_sha256`。 |
| `goal` | 指定要保留的行为、兼容性约束和验收标准。 |
| `check` | 以参数数组给出测试命令，例如 `["python","-m","pytest","-q"]`。在独立副本中执行。 |
| `dependency_paths` | 可选，列出额外的依赖或外部测试所在目录。 |
| `timeout_seconds`、`max_calls` | 单次检查的超时时间和整个任务的模型请求上限。 |
| `repeatable_check` | 只在明确测试可以重复执行时设为 `true`。 |
| `completion_review` | 默认关闭。开启后，首次通过时保留补丁，在剩余预算内最多再请求模型四次寻找同类遗漏。补改通过复测后才替换交付版本。 |

除 `editable` 外，任务中的相对路径按启动命令所在的目录解析。使用服务时，从同一目录启动 API 和 worker。文档检索使用固定版本的本地指南或目标环境的接口声明。仓库附带 Pydantic 2.0.2 指南，其他依赖可以按 Jinja 示例提供资料。

## 检查、修复和复验

安装和模型配置见[首页](../README.md)。将 `task` 换成你的任务单，将 `run` 设为新目录。分步运行，第一步在升级后复现失败会返回非零退出码。

```bash
task=cases/service/geojson-submit.json
run=.tmp/try-01
corecoder check-repo --task "$task"
corecoder migrate-repo --task "$task" --output "$run"
corecoder check-repo --task "$task" --patch "$run/candidate.patch"
```

- `target_failed` 说明旧环境检查成功、目标环境失败，可以查看报错并开始迁移。
- `checks_passed` 说明指定检查通过。审查补丁并根据需要执行更完整的回归测试。
- `no_new_evidence` 说明连续多轮没有取得新证据或完成编辑。查看任务目录的 `summary.json` 和 `trace.jsonl` 了解停止原因。
- 执行进程中断时运行 `corecoder resume-migration "$run"`。程序核对工作副本和写入记录。若文件内容与写入前后版本均不符，保留工作目录供人工处理。

任务目录中的补丁、检查日志、模型消息、源码与机器路径可能涉及私有信息。请在本地保存，分享前单独审查。使用外部模型服务时，请先确认有权将任务涉及的源码和日志发给该服务。

## 本地任务服务

安装 `python -m pip install -e '.[service]'`。API 接受本机仓库路径和测试命令，请仅在受信任的环境中运行。两个终端使用相同的状态目录。第一条启动 FastAPI，第二条启动后台执行进程。

```bash
corecoder serve-migrations --state-dir .tmp/service
corecoder migration-worker --state-dir .tmp/service
```

第三个终端提交任务。重复发送同一份请求和幂等键会取回原任务。复用该键却改变请求内容时返回 HTTP 409。

```bash
curl -sS http://127.0.0.1:8001/tasks \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: geojson-upgrade-01' \
  --data-binary @cases/service/geojson-submit.json
task_id='将这里换成响应中的 task_id'
curl -sS "http://127.0.0.1:8001/tasks/$task_id"
curl -fS "http://127.0.0.1:8001/tasks/$task_id/artifacts/patch" -o .tmp/review.patch
```

任务完成后才能下载产物。将 `patch` 换成 `report` 可以下载检查报告。如需恢复中断任务，向 `POST /tasks/{task_id}/resume` 发送含当前 `attempt` 的 JSON 对象，按响应判断是否重新排队。

[请求接口](../corecoder/migration/service/api.py) · [任务登记与幂等](../corecoder/migration/service/registry.py) · [领取和执行](../corecoder/migration/service/worker.py) · [服务测试](../tests/test_migration_api.py)
