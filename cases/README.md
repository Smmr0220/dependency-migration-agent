# 迁移案例与评测

运行新任务使用 `depagent migrate-repo --task <任务单> --output <新目录>`。两个例子都需要准备仓库快照和新旧环境，命令从项目根目录运行。

| 要运行的案例 | 任务输入 | 准备和验收 |
| --- | --- | --- |
| GeoJSON 升级 Pydantic 1.10.11 → 2.0.2 | [GeoJSON 任务单](service/geojson-submit.json) | [环境准备与四项行为检查](geojson-pydantic/README.md) |
| Jinja 升级 MarkupSafe 1.1.1 → 2.1.5 | [Jinja 任务单](cross-dependency/jinja-submit.json) | [环境准备、变更文档与模板检查](cross-dependency/README.md) |

GeoJSON 的任务单也可以原样提交给 HTTP 服务。换用自己的项目时，按[使用指南](../docs/usage.md)调整仓库、版本、可写范围和检查命令。

## 三种不同的验证

| 目的 | 命令 | 前提 |
| --- | --- | --- |
| 查一条错误对应的官方迁移指南 | `python cases/retrieve_rule.py` | 已安装本项目，使用[保存的导入错误](retrieval/import-error.jsonl) |
| 验证一份已有补丁 | `depagent check-repo --task cases/service/geojson-submit.json --patch cases/geojson-pydantic/example.patch` | 已准备 GeoJSON 的仓库和两个环境 |
| 复算首次对照结果 | `python cases/phase8/verified100/summarize.py` | 只需 Python 标准库和仓库内的逐题记录 |

这三条命令都不会调用模型。要让模型生成新补丁，请按[项目首页](../README.md)启动迁移。

## 实验文件的用途

- [评测代码与结果](phase8/verified100/README.md)复现 TimeMachine-bench Verified 的 100 题对照。发布的成绩对应改名前的冻结版本。复跑当前版本时，程序会在本地单独登记源码和成绩。
- [通用基线](run_baseline.py)提供对照组的进程管理与事件读取逻辑。[早期开发案例登记表](evaluation.json)和[验收程序](verify.py)用于小规模回归，其中两项坐标检查与正式 GeoJSON 示例的四项检查用途不同。
- [测试目录](../tests/README.md)收纳离线回放、故障注入、服务测试及其输入数据。
