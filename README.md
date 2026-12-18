# Dependency Migration Agent

一个根据测试结果修复 Python 依赖升级问题的 Coding Agent。给它一个 Git 提交、新旧依赖环境、一条测试命令和允许修改的源码范围，拿到一份可以审查的 Git 补丁和复测报告。

基于 [CoreCoder v0.13.1](https://github.com/he-yufeng/CoreCoder/tree/f5d7fb3b4076c66d723115594dce483e1d0c4598) 二次开发。沿用上游的模型客户端、工具接口和命令行框架。本项目增加了迁移决策、按版本检索、源码版本校验、独立复测、断点恢复、任务服务和对照评测。保留上游的 `corecoder` 命令。

[运行示例](cases/README.md) · [换用自己的仓库](README_CN.md) · [评测结果与失败案例](cases/phase8/verified100/RESULTS.md) · [代码与许可证来源](NOTICE.md)

## 一个具体例子

GeoJSON 项目升级 Pydantic 后，在导入 `GenericModel` 时就失败了。解决这处导入问题，下一次运行又遇到 `ErrorWrapper` 被移除。只检查坐标导出还会漏掉另一个问题：无效几何类型可能抛出调用方无法捕获的异常。

[示例任务](cases/service/geojson-submit.json)要求保留经纬度顺序、西经负号，以及类型缺失和类型未知时的校验行为。程序在原始提交的独立副本应用补丁并执行检查。模型负责提出修改，测试结果决定能否交付。可以直接查看[这次修复的三个文件](cases/geojson-pydantic/example.patch)。

## 先离线看结果

克隆后进入仓库根目录。下面的命令用 Python 标准库核对两份逐题记录，计算首次通过率、请求量和分难度结果。无需模型、GPU 或第三方 Python 包。

```bash
python cases/phase8/verified100/summarize.py
```

| TimeMachine-bench Verified 上的本地对照 | 通用 CoreCoder 基线 | 迁移 Agent |
| --- | ---: | ---: |
| 首次通过目标测试 | 70 / 100 | **77 / 100** |
| 模型请求总数 | 2,894 | **748** |
| 每仓库请求数中位数 | 28.5 | 6 |
| 作答耗时中位数 | 19.5 分钟（98 条） | 5.1 分钟（99 条） |

100 个不同仓库，两组各尝试一次，使用同一台本地 Qwen 服务、权限和预算。每份补丁须包含授权源码改动，且在两个干净副本中分别通过完整目标测试。首次结果保留中断和超时。净增的 7 题都来自 Easy 组，Medium 和 Hard 两组的通过数持平。项目使用自定义评测协议，分数仅用于此处的组间对照。[逐题记录与评测边界](cases/phase8/verified100/RESULTS.md) · [从头复现实验](cases/phase8/verified100/README.md)

## 运行一次迁移

建议使用 Linux、Git、独立的 Python 3.11+ 环境和带 FTS5 的 SQLite。安装时请使用本仓库源码，避免与上游命令重名。

```bash
python -m pip install -e '.[service,dev]'
python cases/retrieve_rule.py
python -m pytest -q tests
```

第二条命令从保存的导入错误检索 Pydantic 2.0.2 官方指南。未准备外部仓库和依赖环境时，部分集成测试会跳过。

按[示例准备说明](cases/README.md)下载 GeoJSON 的固定提交并安装两套依赖。先用已保存的补丁做一次不调用模型的验证。

```bash
corecoder check-repo --task cases/service/geojson-submit.json --patch cases/geojson-pydantic/example.patch
```

要让模型从原始代码重新修复，请配置支持工具调用的 OpenAI 兼容服务。下面使用本地实验的模型别名。请按实际服务调整地址、模型名和窗口。

```bash
export OPENAI_BASE_URL=http://127.0.0.1:8000/v1
export CORECODER_MODEL=qwen38-flash-next
export CORECODER_MAX_CONTEXT=16384 CORECODER_MAX_TOKENS=3072
corecoder migrate-repo --task cases/service/geojson-submit.json --output .tmp/geojson-run
```

成功时终端显示 `checks_passed`。打开 `.tmp/geojson-run/summary.json` 查看检查结果，审阅同目录的 `candidate.patch`。执行进程意外退出后，运行 `corecoder resume-migration .tmp/geojson-run`。重新开始一次实验应指定新的输出目录。

## 决策和执行如何分工

| 环节 | 模型决定什么 | 程序负责什么 |
| --- | --- | --- |
| [排查与编辑](corecoder/migration/agent.py) | 根据异常选择查源码、查手册、补证据或编辑 | 识别当前故障，限定每轮可用工具和调用预算 |
| [上下文](corecoder/migration/context.py) | 指明还缺哪段源码或日志 | 保留当前错误、关联源码和文档，校验编辑依据是否过期 |
| [受限写入](corecoder/tools/scoped_source.py) | 指定文件、行号和替换内容 | 核对授权范围、已展示行和版本，拒绝过期修改 |
| [写入恢复](corecoder/migration/journal.py) | 无需模型猜测上次写入是否成功 | 比对修改前后哈希，按磁盘状态补写、跳过或交给人工核对 |
| [检查与交付](corecoder/migration/checks.py) | 根据新报错继续修复 | 在干净副本复测，记录真实结果，保留补丁与执行日志 |

[命令行参数和服务接口](README_CN.md)还提供 Jinja 升级 MarkupSafe 的第二个例子。任务需要预先准备好依赖环境和可信的验收命令。测试能覆盖的行为取决于用例。仓库代码和检查命令会在本机执行，请在隔离环境中处理不受信任的项目。任务 API 适合受信任的本地用户。

## 许可

上游 CoreCoder 和本项目新增代码采用 [MIT 许可](LICENSE)。随附的官方指南、测试夹具和基准元数据见[来源与修改说明](NOTICE.md)。

<!-- Upstream size consistency check: engine-2186_LoC | 54 files | 6,598 physical lines | 5,613 net -->
