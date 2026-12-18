"""Resolve the frozen task inputs; only the public command is passed to either Agent."""

import json
import os
import shutil
import subprocess
import sys
from hashlib import sha256

from fetch_sources import CACHE, GUIDES, ROOT
from prepare_envs import PROFILES
from screen import HERE, PYTEST

sys.path.insert(0, str(ROOT / "cases"))
from verify import CASES, REGISTRY

from corecoder.migration.submission import TaskSubmission

PUBLIC_EXAMPLES = {
    "account-profile": "from types import SimpleNamespace; from app import read_profile; x=read_profile(SimpleNamespace(user_id=17,name='Li')); assert (x.user_id,x.name)==(17,'Li')",
    "inventory-balance": "from app import Stock; assert Stock(total=9,reserved=2).reserved==2",
    "invoice-json": "import json; from app import invoice_json; x=json.loads(invoice_json('12.75'))['amount']; assert isinstance(x,(int,float)) and x==12.75, (type(x).__name__,x)",
}
SYNTHETIC = json.loads(REGISTRY.read_text())


def synthetic_repo(name):
    source = CASES / name / "base/app.py"
    if sha256(source.read_bytes()).hexdigest() != SYNTHETIC["cases"][name]["source_sha256"]:
        raise ValueError(f"Changed fixture: {name}")
    path = CACHE / "fixtures" / name
    if not (path / ".git").is_dir():
        path.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, path / "app.py")
        subprocess.run(["git", "init", "-q", path], check=True)
        subprocess.run(["git", "-C", path, "add", "app.py"], check=True)
        env = os.environ | {"GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"}
        subprocess.run(
            [
                "git",
                "-C",
                path,
                "-c",
                "user.name=CoreCoder Evaluation",
                "-c",
                "user.email=eval@localhost",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                name,
            ],
            env=env,
            check=True,
        )
    return path


def task_for(row):
    name = row["id"]
    if name in PUBLIC_EXAMPLES:
        case = SYNTHETIC["cases"][name]
        repo = synthetic_repo(name)
        old, target = [ROOT / f".tmp/geojson-pydantic/{x}/bin/python" for x in ("v1", "v2")]
        upgrade = {"package": "pydantic", "old_version": "1.10.11", "target_version": "2.0.2"}
        goal = case["task"] + " 使用原生 Pydantic V2，不能通过 pydantic.v1 保留旧行为。"
        return TaskSubmission(
            repository=repo,
            ref=row["commit"],
            editable="app.py",
            goal=goal,
            old_python=old,
            target_python=target,
            upgrades=[upgrade],
            check=["python", "-c", PUBLIC_EXAMPLES[name] + "; print('1 public example passed')"],
            timeout_seconds=30,
            max_calls=20,
            repeatable_check=True,
        ).prepare()
    profile = row["profile"]
    _, package, (v1, v2), _ = PROFILES[profile]
    guide_key = "marshmallow" if profile == "rice" else profile
    upgrade = {"package": package, "old_version": v1, "target_version": v2}
    if row.get("guide_sha256"):
        repo_name, tag, path = GUIDES[guide_key]
        guide = CACHE / "guides" / (guide_key + (".rst" if path.endswith(".rst") else ".txt"))
        upgrade.update(
            guide=guide, guide_url=f"https://github.com/{repo_name}/blob/{tag}/{path}", guide_sha256=row["guide_sha256"]
        )
    return TaskSubmission(
        repository=CACHE / "repos" / row["repo"].replace("/", "__"),
        ref=row["commit"],
        editable=row["editable"],
        goal=row["goal"],
        old_python=CACHE / "envs" / profile / "old/bin/python",
        target_python=CACHE / "envs" / profile / "target/bin/python",
        upgrades=[upgrade],
        check=["python", *PYTEST, *row["public"]],
        timeout_seconds=60,
        max_calls=60,
        repeatable_check=True,
    ).prepare()


def load_tasks():
    return json.loads((HERE / "frozen.json").read_bytes())["tasks"]
