# 用同一个 Agent 迁移 Jinja 和 GeoJSON

[Jinja 任务单](jinja-submit.json)由本项目编写。Jinja 2.11.3 调用 MarkupSafe 处理模板中的文本和安全 HTML。业务代码和过滤器测试来自 [Jinja 的固定提交](https://github.com/pallets/jinja/tree/cf215390d4a4d6f0a4de27e2687eed176878f13d)。本项目还编写了[调用方测试](checks/check_jinja_compat.py)，检验旧的公开辅助函数返回的安全 HTML 会不会被重复转义。旧环境指定 MarkupSafe 1.1.1，目标环境指定 2.1.5。

## 准备开发案例

在本仓库根目录执行。Git 下载两个官方仓库，Python 3.11 创建两个独立环境。文档只需下载一次。任务单固定了 Jinja 提交和 MarkupSafe 官方变更记录的 SHA-256。

```bash
git clone --depth 1 --branch 2.11.3 https://github.com/pallets/jinja.git .tmp/cross-jinja-source
git clone --depth 1 --branch 2.1.5 https://github.com/pallets/markupsafe.git .tmp/jinja-markupsafe/upstream-guide
python3.11 -m venv .tmp/jinja-markupsafe/old
python3.11 -m venv .tmp/jinja-markupsafe/target
.tmp/jinja-markupsafe/old/bin/python -m pip install 'MarkupSafe==1.1.1' 'pytest==7.4.4' 'pluggy==1.7.0' 'packaging==26.4' 'iniconfig==2.3.1'
.tmp/jinja-markupsafe/target/bin/python -m pip install 'MarkupSafe==2.1.5' 'pytest==7.4.4' 'pluggy==1.7.0' 'packaging==26.4' 'iniconfig==2.3.1'
```

第一个命令检查原始提交，预期旧环境通过，目标环境导入失败。第二个命令启动本地模型，输出目录须用新名称。第三个命令取这次的补丁，在另外的干净副本重验。

```bash
corecoder check-repo --task cases/cross-dependency/jinja-submit.json
export OPENAI_BASE_URL=http://127.0.0.1:8000/v1 CORECODER_MODEL=qwen38-flash-next
export CORECODER_MAX_CONTEXT=16384 CORECODER_MAX_TOKENS=3072
corecoder migrate-repo --task cases/cross-dependency/jinja-submit.json --output .tmp/my-jinja-run
corecoder check-repo --task cases/cross-dependency/jinja-submit.json --patch .tmp/my-jinja-run/candidate.patch
```

换成[本项目的 GeoJSON 任务单](../service/geojson-submit.json)，同一入口会使用 Pydantic 的版本、文档和业务检查。[GeoJSON 环境准备步骤](../geojson-pydantic/README.md#在新工作区首次准备)
