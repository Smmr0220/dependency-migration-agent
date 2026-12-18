# TimeMachine-bench Verified 对照实验

[正式结果和失败案例](RESULTS.md) · [任务清单](manifest.json) · [首次逐题核对](evidence/audit-first.json) · [运行协议](protocol-v3.json)

## 只复算成绩

在本仓库根目录运行下面的命令。它用标准库核对任务编号、仓库、难度、逐题通过情况与请求次数，并计算两组各自的统计值。

```bash
python cases/phase8/verified100/summarize.py
```

结果来自本项目使用 TimeMachine-bench Verified 的本地实验。发布版提供两组逐题结果、环境核对记录和三对中断补跑的独立统计，不随代码分发外部仓库、模型原始会话、第三方补丁或全量测试日志。复算统计不需要下载数据。要对补丁重新判分，需要在本地重新生成实验产物。

## 评测版本

已发布的 200 次首次尝试对应[原始协议](protocol-v3.json)中登记的源码。要查看与该协议一致的代码，可以在完整 Git 克隆中执行下面的命令。进入新目录后，使用独立的 Python 环境和该版本附带的复现说明。

```bash
git worktree add --detach ../migration-eval-original 2bf6460cb0ee9e4f36c00e7b4d35a8c82a7f3cac
```

下面的步骤用于复跑当前版本。源码改名后，评测程序会把新的登记文件写到 `.tmp/phase8-expanded/verified/protocol.json`，把环境记录和成绩写到同目录下的 `evidence/`。仓库内的历史协议和成绩保持不变。

## 复现要求

请在隔离的 Linux 环境运行。完整实验会下载第三方依赖、执行第三方测试，并调用本地模型。需要 Git、uv、curl、Docker、C/C++ 构建工具、Python 3.11+、`packaging` 和已安装的本项目。实验所用的模型别名为 `qwen38-flash-next`，需要兼容请求中的工具调用及推理预算。新运行的工具选择与最终结果可能变化。

[准备程序](prepare.py)固定官方数据的指纹、仓库提交和测试准备步骤。[环境检查](environment.py)在本机验证目标环境下原代码失败、参考修复通过。历史环境的通过信息沿用基准作者的记录。[任务适配](adapter.py)将同一个公开任务交给两组，隐藏参考答案。[评分程序](evaluate_verified.py)用两个干净副本检查授权范围和完整测试。[复核程序](audit.py)读取本地实验产物并调用上游改动位置评分代码。

每次新的实验使用不同的系列名称，同一实验中断后沿用原名称。`prepare_pending.py` 会等待依赖下载完毕，正式运行程序会等待所有题目完成环境校验。若进度停住，先核对缺失的包和未就绪的环境。

## 从头复现

以下命令在 Linux x86-64、本仓库根目录已安装本项目的 Python 3.11+ 环境执行。本次使用本机部署的 Qwen，兼容接口在 `127.0.0.1:8000/v1`。重做模型实验需要准备足够空间保存依赖和工作副本。

1. 取出作者发布的数据和固定版本的评分脚本。另下载实验中允许模型查询的 CPython 官方迁移说明。以下命令中的 `base` 指本机生成的缓存目录，`bench` 指本项目新增的评测代码目录。

   ```bash
   base="$PWD/.tmp/phase8-expanded/verified"
   bench="$PWD/cases/phase8/verified100"
   upstream="$PWD/.tmp/phase8-expanded/upstream"
   mkdir -p "$base/assets" "$base/packages/files" "$base/auxiliary"
   git clone https://github.com/tohoku-nlp/timemachine-bench.git "$upstream"
   git -C "$upstream" checkout 9928dbf1af1405433d2c2e40227f39fd831d3863
   git -C "$upstream" show HEAD:benchmark/data/v1/timemachine-bench-verified.jsonl > .tmp/phase8-verified.jsonl
   curl -fsSL https://raw.githubusercontent.com/python/cpython/v3.12.11/Doc/whatsnew/3.12.rst -o "$base/assets/python-3.12.11.rst"
   python "$bench/prepare.py" index
   python "$bench/prepare.py" fetch
   python "$bench/prepare.py" checkout
   python "$bench/evaluate_verified.py" freeze
   ```

   所有仓库就绪后执行一次 `freeze`，记录当前源码、评测程序和 100 个仓库的版本。续跑同一轮时沿用这份登记文件。

2. 用 uv 安装独立的目标解释器。项目本身仍在原 Anaconda 环境运行。三个构建依赖和测试所需的 Poetry 命令来自[本机实测的构建依赖锁](build-tools.lock)和[Poetry 工具锁](poetry-cli.lock)。这两个清单只用于安装工具。各仓库的业务依赖来自作者自己的锁。构建 `psycopg2` 和 `mysqlclient` 还需要本机 PostgreSQL、MySQL 或兼容客户端的开发工具。

   ```bash
   uv python install --install-dir "$base/interpreters" 3.12.11
   py="$base/interpreters/cpython-3.12.11-linux-x86_64-gnu/bin/python3.12"
   uv venv --seed --python "$py" "$base/auxiliary/poetry"
   "$base/auxiliary/poetry/bin/python" -m pip install --require-hashes --only-binary=:all: -r "$bench/poetry-cli.lock"
   "$base/auxiliary/poetry/bin/python" -m pip download --no-deps --require-hashes --only-binary=:all: -r "$bench/build-tools.lock" -d "$base/packages/files"
   python "$bench/packages.py"
   ```

   假如大文件在传输中中断，[本项目的分段下载程序](large_packages.py)能复用已下载部分，最后再核对整个文件的 SHA-256。例如可运行 `python "$bench/large_packages.py" tensorflow==2.19.0 torch==2.7.1`。

3. 第 26、51、100 题用本地套接字。评测机沙箱会拒绝这种连接，因此这三题由[本项目的测试环境适配程序](socket_test.py)在无外网的容器中运行作者的测试。需要能启动 Docker 的终端，容器使用固定镜像、只读挂载和非 root 用户。先分别启动三个服务，保持到本次环境核验及模型测试结束。

   ```bash
   docker pull python@sha256:c1a5d356638cc86bd865d9019efbc34a6b0c3ad15a21e5ab4eb57bd2d1c3f7ce
   python "$bench/socket_test.py" serve --case tm-026 &
   python "$bench/socket_test.py" serve --case tm-051 &
   python "$bench/socket_test.py" serve --case tm-100 &
   python "$bench/prepare_pending.py"
   ```

   第 23、89 题使用原有 NumPy 配置项 `NUMPY_MADVISE_HUGEPAGE=0`。这台评测机上，默认的大页内存分配使两个原始测试都超过 600 秒。第 89 题调整后原代码运行 45 项，44 项通过，失败的一项实际触发了 NumPy 2 移除的接口。参考补丁在相同配置下通过 45 项。

4. [本项目的批量运行入口](run_pending.py)按同一协议调度两组，最多同时运行两个 Agent，新的系列名用于重做实验。重新运行会在本地生成请求、补丁和验收记录。

   ```bash
   python "$bench/run_pending.py" --series reproduction-01
   python "$bench/evaluate_verified.py" report --series reproduction-01
   python "$bench/audit.py" --series reproduction-01
   ```
