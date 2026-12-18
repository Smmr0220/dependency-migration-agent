# 验证迁移 Agent

在项目根目录安装开发和服务依赖，运行回归测试。加上 `-rs` 可以查看缺少哪些本地条件。

```bash
python -m pip install -e '.[dev,service]'
python -m pytest -q -rs tests
```

常规测试不需要外部模型。缺少仓库快照、两套解释器或校准补丁时，对应的集成测试会跳过。需要这些测试时，按[GeoJSON 准备说明](../cases/geojson-pydantic/README.md)准备环境和可选校准补丁。使用 Docker 进行中断恢复测试时，请加 `--init`，使容器能回收被终止进程留下的子进程。

## 测试覆盖

| 关心的问题 | 从这里读 |
| --- | --- |
| 模型是否实际收到查到的文档 | [文档检索测试](test_migration_docs.py) |
| 输入超出上下文、日志过长时保留哪些信息 | [请求预算](test_migration_context.py)和[日志补读](test_check_logs.py) |
| 文件改版后，模型还能否用旧行号修改 | [源码版本测试](test_source_refresh.py) |
| 写入前后突然退出会不会导致重复操作 | [中断恢复测试](test_migration_recovery.py)和[故障注入进程](recovery/fault_worker.py) |
| 重复提交、并发恢复、下载产物是否符合预期 | [HTTP 接口测试](test_migration_api.py)和[后台流程验证](service/verify_tasks.py) |

## 复现一次回放

[回放代码](replay/)与[测试输入](fixtures/geojson/)分开保存。回放使用历史工具选择、报错与源码版本。输入中已替换实验机路径，`omitted` 用来保留抽取前的事件序号。校验值按公开样本计算。以下命令可在无模型的环境中比较“工具读过什么”和“模型当轮看到了什么”。

```bash
python tests/replay/context/replay.py
```

要实际测试后台恢复，先在 Linux 上准备 GeoJSON 环境。在未使用过的目录运行以下命令。

```bash
python -m tests.service.verify_tasks archived --output .tmp/service-replay-01
```

程序用已记录的模型选择驱动本机 API 和后台进程，实际修改工作副本并执行检查。它分别检查正常运行、领取任务后退出、写入后退出、完成后退出和文件内容冲突。冲突场景中，测试脚本先确认程序已停止写入，再模拟维护者核对和恢复文件。最终下载补丁，在独立副本验证新旧环境各四项行为。

这组测试衡量执行与恢复机制。模型自主处理依赖升级的成绩见[实际对照实验](../cases/phase8/verified100/RESULTS.md)。
