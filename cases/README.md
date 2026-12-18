# 让一个旧的 GeoJSON 项目在 Pydantic V2 下工作

[返回首页](../README.md) · [任务单](service/geojson-submit.json) · [用其他仓库和依赖](../README_CN.md)

这里使用 Development Seed 发布的完整 Git 快照。外部项目和依赖放在本地的 `.tmp/`，本仓库提供执行入口、检查脚本、示例补丁和离线测试夹具。

## 在新工作区首次准备

从本仓库根目录执行。先按[首页](../README.md)安装 Agent，然后用 Git 和 Conda 准备目标代码和两套独立环境。下列版本与开发案例一致。

```bash
git init -q .tmp/geojson-pydantic/source
git -C .tmp/geojson-pydantic/source fetch --no-tags --depth=1 \
  https://github.com/developmentseed/geojson-pydantic.git 8a07ab86373fb289c6a4ce34c2105a777debe380
git -C .tmp/geojson-pydantic/source checkout --quiet --detach 8a07ab86373fb289c6a4ce34c2105a777debe380

conda create --no-default-packages --yes --prefix .tmp/geojson-pydantic/v1 python=3.11.18 pip
.tmp/geojson-pydantic/v1/bin/python -m pip install --only-binary=:all: \
  --index-url https://pypi.org/simple pydantic==1.10.11 typing_extensions==4.16.0

conda create --yes --clone "$PWD/.tmp/geojson-pydantic/v1" --prefix "$PWD/.tmp/geojson-pydantic/v2"
.tmp/geojson-pydantic/v2/bin/python -m pip install --only-binary=:all: \
  --index-url https://pypi.org/simple pydantic==2.0.2 pydantic-core==2.1.2 annotated-types==0.8.0 typing_extensions==4.16.0
```

## 看升级前后的差别

```bash
corecoder check-repo --task cases/service/geojson-submit.json
```

旧版 Pydantic 1.10.11 下应该通过四项检查。目标版 2.0.2 在导入时失败，终端返回 `target_failed`，退出码为 1。先看输出中的 `target.output`，可以看到程序导入 `GenericModel` 时中断。修复首个错误后，还可能暴露其他问题。

## 验证已保存的示例补丁

下面的命令无需模型。程序在临时副本应用[示例补丁](geojson-pydantic/example.patch)，旧环境仍运行未改动代码，目标环境运行修复后的代码。两边都应通过四项检查。

```bash
corecoder check-repo --task cases/service/geojson-submit.json --patch cases/geojson-pydantic/example.patch
```

| 本项目编写的检查 | 验证的行为 |
| --- | --- |
| [点坐标导出](geojson-pydantic/check_point_wkt.py) | WKT 输出按经度、纬度排序 |
| [西经坐标](geojson-pydantic/check_western_point.py) | 负经度的符号不丢失 |
| [非法几何类型](geojson-pydantic/probe_geometry_errors.py) | 类型缺失和类型未知这两种情况下，调用方仍能捕获指向 type 字段的校验错误 |

## 从原始代码重新迁移

按[运行说明](../README.md)配置模型后执行。这里不给 Agent 提供示例补丁。检查通过后再把新产出的补丁送到独立副本验证。

```bash
corecoder migrate-repo --task cases/service/geojson-submit.json --output .tmp/geojson-01
corecoder check-repo --task cases/service/geojson-submit.json --patch .tmp/geojson-01/candidate.patch
```

## 怎样读回归测试

- [文档检索](retrieve_rule.py)从 GeoJSON 已记录的错误中提取查询词，检查能否找到正确章节。
- [上下文回放](context/replay.py)比较工具读取过的代码和模型当轮实际可见的行。[文件变化测试](context/verify_source_refresh.py)在模型请求前后分别更换文件版本，检查旧编辑是否被拒绝。
- [中断恢复测试](../tests/test_migration_recovery.py)用保存的工具选择驱动真实执行进程，在写入前后终止进程，再检查恢复结果。Linux 下准备好上述 GeoJSON 环境后可运行 `python -m pytest -q tests/test_migration_recovery.py`。
- [任务接口测试](../tests/test_migration_api.py)覆盖任务提交、查询、恢复和产物校验。
- [正式对照评测](phase8/verified100/RESULTS.md)使用 100 个不同的开源仓库。以上开发示例和脚本回放不计入这批评测。

发布版只保留回归所需的测试数据。回放中用 `omitted` 占位以保持事件位置，机器路径改为固定的测试路径，相关校验值按发布内容计算。运行本地测试会产生新的临时文件。

## 可选的校准测试

额外的校准测试会在本地从外部仓库获取已合并的修复，并构建一份故意丢失负号的对照补丁。它们仅供测试程序判断验收逻辑是否生效，不会进入模型请求。准备好上面的 GeoJSON 环境后执行下列命令。

```bash
git init -q --bare .tmp/geojson-pydantic/reference.git
git -C .tmp/geojson-pydantic/reference.git fetch --no-tags --depth=2 \
  https://github.com/developmentseed/geojson-pydantic.git \
  f704dfabf4ebc48d9581ade75d2989c64b2d7dc6:refs/heads/calibration
python cases/geojson-pydantic/prepare_controls.py
python -m pytest -q tests/test_public_checks.py
```

在 Docker 内运行中断恢复测试时，建议为容器添加 `--init`，让容器及时回收测试中被中断的进程所遗留的子进程。
