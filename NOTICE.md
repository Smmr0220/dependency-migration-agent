# 来源与修改说明

## CoreCoder

本项目从 Yufeng He 的 [CoreCoder v0.13.1](https://github.com/he-yufeng/CoreCoder/tree/f5d7fb3b4076c66d723115594dce483e1d0c4598) 继续开发，保留原有 Git 历史和 [MIT 许可](LICENSE)。上游提供了通用 Agent 循环、模型适配、工具定义、会话、权限和 CLI。上游的[源码教程](https://github.com/he-yufeng/CoreCoder/blob/f5d7fb3b4076c66d723115594dce483e1d0c4598/article/00-index.md)和[通用示例](https://github.com/he-yufeng/CoreCoder/tree/f5d7fb3b4076c66d723115594dce483e1d0c4598/examples)可在原仓库查阅。

本项目扩展了模型请求、命令行和工具权限处理，增加了[迁移决策、上下文管理、写入恢复与任务服务](depagent/migration/)、[迁移工具](depagent/tools/)、[回归测试](tests/)和[公开案例与对照实验](cases/)。[通用示例](examples/)已调整为本项目的调用方式。

发行包名为 `dependency-migration-agent`，命令和 Python 模块名为 `depagent`，版本从 `0.1.0` 开始独立编号。配置变量前缀为 `DEPAGENT_`，本地配置、会话和默认服务状态位于 `~/.depagent/`。安装本项目无需另行安装上游发行包。

[历史评测](cases/phase8/verified100/RESULTS.md)中的通用基线使用 CoreCoder 的 Agent 循环并接入同一套受限工具。实验原始协议、历史回放输入和 Git 历史保留了当时的命名。对应的[版本与复现说明](cases/phase8/verified100/README.md#评测版本)区分了已发布成绩与当前代码的复跑。

## 官方材料和外部案例

- 随包的 [Pydantic 迁移指南](depagent/migration/data/pydantic/2.0.2/migration.md) 取自 [Pydantic 2.0.2](https://github.com/pydantic/pydantic/blob/00dc93f33a10253f53bcec1c8dd5f4292fe0d731/docs/migration.md)，保留[原 MIT 许可](depagent/migration/data/pydantic/2.0.2/LICENSE)。
- GeoJSON 补丁与回放夹具中的业务源码片段取自 [Development Seed 的 geojson-pydantic](https://github.com/developmentseed/geojson-pydantic/tree/8a07ab86373fb289c6a4ce34c2105a777debe380)，保留[原 MIT 许可](cases/geojson-pydantic/LICENSE)。补丁展示本项目运行产生的修改。回放夹具仅保留回归测试需要的记录，替换了实验机路径并重新计算了对应夹具的校验值。
- [评测清单](cases/phase8/verified100/manifest.json) 根据 [TimeMachine-bench Verified](https://github.com/tohoku-nlp/timemachine-bench/tree/9928dbf1af1405433d2c2e40227f39fd831d3863) 提取仓库、版本、难度等元数据，增加内部编号和指纹，保留[上游 Apache 2.0 许可](cases/phase8/verified100/LICENSE-TimeMachine-bench)。本项目编写了适配、复验、结果核对和汇总脚本。评测所用的外部仓库、官方完整数据集、参考补丁和上游评分代码按需从原始来源获取，各自遵循原许可。

TimeMachine-bench 论文由 Ryo Fujii、Makoto Morishita、Kazuki Yano 和 Jun Suzuki 撰写，题为 *TimeMachine-bench: A Benchmark for Evaluating Model Capabilities in Repository-Level Migration Tasks*，发表于 EACL 2026。
