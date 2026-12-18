<h1 align="center">Dependency Migration Agent</h1>

<p align="center">
  <a href="#评测结果"><img src="https://img.shields.io/badge/Evaluation-100_repos-b31b1b" alt="Evaluation: 100 repos"></a>
  <a href="https://github.com/Smmr0220/dependency-migration-agent/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/Smmr0220/dependency-migration-agent/ci.yml?branch=main&amp;label=CI" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/Smmr0220/dependency-migration-agent?label=License&amp;color=green" alt="License: MIT"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.10%2B-3776ab?logo=python&amp;logoColor=white" alt="Python: 3.10+"></a>
</p>

<p align="center">
  <strong>面向 Python 依赖迁移的 Coding Agent</strong><br>
  DepAgent 根据测试报错定位不兼容的 API 用法，在独立的 Git 副本中修改源码并复测，交付补丁和检查报告。
</p>

<p align="center">
  <a href="#核心能力">核心能力</a> ·
  <a href="#系统架构">系统架构</a> ·
  <a href="#评测结果">评测结果</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="docs/usage.md">使用指南</a>
</p>

在 [100 个开源仓库的本地对照评测](#评测结果)中，DepAgent 与通用 Agent 使用相同的模型和预算。首次通过率从 **70% 提高到 77%**，模型请求总数减少 **74.2%**。

## 核心能力

升级依赖时，一处导入错误就可能让整套测试无法运行。修好它，下一处不兼容才会暴露。随着日志不断累积，关键源码可能被挤出上下文，先前读到的行号也可能失效。为了减少反复翻查和误改，DepAgent 围绕当前错误组织信息，按调查进度开放工具。

- **测试驱动的决策循环**　模型先读取相关源码并查询目标版本资料，再选择提交修改，或说明缺少什么依据并请求补查。每次修改自动触发复测，新的报错会进入下一轮。
- **版本感知检索（RAG）**　同一任务可指定多个依赖。DepAgent 按包名和目标版本选择本地迁移指南，用 SQLite FTS5 检索、按 BM25 排序。指南未覆盖具体 API 时，还能查询目标环境中已安装包的 `.pyi` 接口声明。
- **上下文管理**　在 token 预算内优先保留报错位置、相关源码和文档片段，长日志可按行补读。文件变化后，旧片段和相关搜索结果失效，模型需重新读取。
- **受限编辑**　只允许修改授权范围内、由 Git 跟踪的已有 Python 文件。写入前核对文件版本，拒绝修改本轮请求中未展示的代码行。
- **中断恢复**　SQLite 记录任务进度、检查结果和写入前后的文件指纹。恢复时，已写入的改动不会重复执行。若文件与写入前后的记录都不匹配，系统暂停写入并保留现场，等待人工核对。
- **异步任务服务**　FastAPI 接收任务，后台 Worker 领取并执行。相同请求使用同一幂等键重试时返回原任务，客户端可查询状态、请求恢复或下载补丁和报告。

## 系统架构

模型决定查什么、怎么改。执行器（Agent Harness）控制工具权限与请求预算，在干净副本中应用候选补丁，并用指定的测试命令判断修复是否有效。

```mermaid
flowchart TD
    T["迁移任务 · CLI 或 HTTP 服务"] --> B["检出指定提交，运行旧环境测试"]
    B -->|基线通过| V{"目标环境测试"}
    V -->|通过| P["Git 补丁与检查报告"]
    V -->|失败| A["迁移 Agent<br/>分析报错，选择工具"]
    A <-->|按需补充| C["上下文管理<br/>源码 · 日志 · 版本资料"]
    A -->|提交修改| E["受限编辑<br/>校验范围、版本与可见行"]
    E -->|在干净副本中应用补丁| V
    A -.-> S[("SQLite<br/>任务进度与写入日志")]
    E -.-> S
    classDef agent fill:#10263d,stroke:#60e6bc,color:#ffffff
    class A agent
```

如果原代码在旧环境中就无法通过测试，任务会在调用模型前停止。修复过程中，若补丁重复、请求预算耗尽，或连续三轮既没有新证据也没有完成编辑，执行器会停止并记录原因。

## 评测结果

在 [TimeMachine-bench Verified](https://github.com/tohoku-nlp/timemachine-bench) 的 100 个仓库上，通用 Agent 自行安排检索、编辑和测试，DepAgent 按测试反馈推进修复。两组使用同一 Qwen 模型和相同的编辑权限。每题各尝试一次，上限均为 60 次模型请求、10 次目标环境检查和 30 分钟。

| 指标 | 通用 Agent | DepAgent | 变化 |
| --- | ---: | ---: | ---: |
| 首次通过率（pass@1） | 70% | **77%** | **+7 个百分点** |
| 模型请求总数 | 2,894 | **748** | **↓ 74.2%** |
| 单仓库请求数中位数 | 28.5 | 6 | ↓ 78.9% |
| 作答耗时中位数 | 19.46 分钟 | 5.08 分钟 | ↓ 73.9% |
| 改动位置精度（prec@1） | 54.39% | 72.25% | +17.85 个百分点 |

**只比较两组都通过的 62 个仓库**，DepAgent 在每个仓库上发出的模型请求都更少。这 62 个仓库的请求总数从 1,914 次降至 331 次（减少 **82.7%**），单仓库中位数从 29.5 次降至 4 次。

以上成绩来自[评测时冻结的版本](cases/phase8/verified100/README.md#评测版本)。按本项目的自定义协议，补丁必须包含授权范围内的源码修改，并在两个干净副本中分别通过完整目标测试。净增的 7 题均来自 Easy 组，Medium 和 Hard 组的通过数持平。

耗时中位数分别基于 98 和 99 次有计时记录的尝试。改动位置精度沿用基准作者的定义，衡量修改位置与参考补丁的重合程度。表中变化均按未舍入数据计算。

[完整结果与失败分析](cases/phase8/verified100/RESULTS.md) · [逐题记录](cases/phase8/verified100/evidence/audit-first.json) · [复现评测](cases/phase8/verified100/README.md)

## 快速开始

需要 Git、Python 3.10 及以上版本，以及支持 FTS5 的 SQLite。以下命令在 Linux 上使用 Conda 创建独立环境。

```bash
git clone https://github.com/Smmr0220/dependency-migration-agent.git
cd dependency-migration-agent
conda create -n depagent python=3.11 pip -y
conda activate depagent
python -m pip install -e .
```

### 不调用模型

安装后可直接用随仓库提供的错误记录检索迁移指南，查看匹配的文档段落和出处。无需 API Key，也无需准备外部仓库。

```bash
python cases/retrieve_rule.py
```

要验证已有补丁，先按[环境准备说明](cases/geojson-pydantic/README.md#在新工作区首次准备)下载指定的 Git 提交并安装新旧两套依赖。然后在项目根目录运行以下命令。旧环境检查原代码，目标环境检查打上补丁的副本。

```bash
depagent check-repo --task cases/service/geojson-submit.json --patch cases/geojson-pydantic/example.patch
```

### 使用模型自主迁移

准备好[仓库和新旧依赖环境](cases/geojson-pydantic/README.md#在新工作区首次准备)后，选择支持流式输出和工具调用（Tool Calling）的 OpenAI Chat Completions 兼容服务，替换以下占位符。迁移从任务指定的原始提交开始，无需先验证已有补丁。请为新任务指定尚不存在的输出目录。

```bash
export OPENAI_API_KEY="<YOUR_API_KEY>"
export OPENAI_BASE_URL="<YOUR_API_BASE_URL>"
export DEPAGENT_MODEL="<MODEL_NAME>"

depagent migrate-repo --task cases/service/geojson-submit.json --output .tmp/migration-run
```

终端显示 `checks_passed` 表示指定测试通过。打开 `.tmp/migration-run/summary.json` 查看结果，审阅同目录下的 `candidate.patch`。进程意外退出后，使用 `depagent resume-migration .tmp/migration-run` 继续。

接入自己的仓库时，复制[任务单](cases/service/geojson-submit.json)，填入仓库路径、Git 提交、新旧环境的 Python 解释器、依赖版本、可编辑范围和测试命令。将 `--task` 指向新文件即可。测试命令会在本机执行，相关源码和日志会发送给模型服务，请使用可信的仓库与服务。

[自定义迁移任务](docs/usage.md#准备一次任务) · [启动 HTTP 服务](docs/usage.md#本地任务服务) · [测试与中断恢复验证](tests/README.md)

## Citation

```bibtex
@misc{smmr0220_dependency_migration_agent_2026,
  author = {{Smmr0220}},
  title  = {Dependency Migration Agent},
  year   = {2026},
  url    = {https://github.com/Smmr0220/dependency-migration-agent}
}
```

## Acknowledgements

本项目基于 Yufeng He 的 [CoreCoder v0.13.1](https://github.com/he-yufeng/CoreCoder/tree/f5d7fb3b4076c66d723115594dce483e1d0c4598) 二次开发，复用其通用 Agent 循环、模型客户端和工具接口。DepAgent 在此基础上实现了迁移决策、版本检索、受限编辑、中断恢复和任务服务。感谢 [TimeMachine-bench](https://github.com/tohoku-nlp/timemachine-bench) 团队公开迁移任务与评测工具。

[MIT License](LICENSE) · [来源与修改说明](NOTICE.md)
