"""Run the registered, external unittest methods inside the pinned interpreter."""

import ast
import importlib.util
import json
import platform
import sys
import traceback
import unittest
from importlib.metadata import version
from pathlib import Path


class BehaviorResult(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.passed = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed.append(test.id())


def compatibility_import(path):
    nodes = list(ast.walk(ast.parse(path.read_bytes(), filename=str(path))))
    aliases = {
        a.asname or "pydantic" for node in nodes if isinstance(node, ast.Import) for a in node.names if a.name == "pydantic"
    }
    for node in nodes:
        if isinstance(node, ast.Import):
            imports = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            imports = [f"{node.module}.{a.name}" for a in node.names]
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in aliases:
            imports = [f"pydantic.{node.attr}"]
        else:
            continue
        if any(s == "pydantic.v1" or s.startswith("pydantic.v1.") for s in imports):
            return node.lineno
    return None


def run(request):
    tests = {name: {"status": "not_run"} for name in request["tests"]}
    report = {"status": "error", "stage": "environment", "tests_run": 0, "tests": tests}
    try:
        if request["extra_dir"]:
            sys.path.insert(0, request["extra_dir"])
        expected = request["environment"]
        actual = {k: platform.python_version() if k == "python" else version(k) for k in expected}
        report["environment"] = actual
        if actual != expected:
            raise ValueError(f"Expected {expected}, found {actual}")

        checkout = Path.cwd()
        report["stage"] = "policy"
        for name in request["native_sources"]:
            line = compatibility_import(Path(name))
            if line is not None:
                report.update(status="rejected", detail=f"Explicit Pydantic V1 compatibility import in {name}:{line}")
                return report
        report["stage"] = "environment"
        sys.path.insert(0, str(checkout))
        spec = importlib.util.find_spec(request["module"])
        if not spec or not spec.origin:
            raise ValueError(f"Missing application module {request['module']}")
        report["module_origin"] = str(Path(spec.origin).resolve().relative_to(checkout))

        # Import the protected checks by absolute path. A broken application import
        # must not be counted as an executed test method.
        suite = unittest.TestSuite()
        modules = {}
        for test_id in tests:
            mod, cls, method = test_id.split(".")
            if mod not in modules:
                path = Path(request["case_dir"]) / (mod + ".py")
                spec = importlib.util.spec_from_file_location(mod, path)
                module = importlib.util.module_from_spec(spec)
                sys.modules[mod] = module
                report["stage"] = "import"
                spec.loader.exec_module(module)
                modules[mod] = module
            report["stage"] = "suite"
            suite.addTest(getattr(modules[mod], cls)(method))

        report["stage"] = "tests"
        result = BehaviorResult()
        suite.run(result)
        report["tests_run"] = result.testsRun
        for test_id in result.passed:
            tests[test_id] = {"status": "passed"}
        for status, outcomes in (
            ("failed", result.failures),
            ("error", result.errors),
            ("skipped", result.skipped),
            ("expected_failure", result.expectedFailures),
        ):
            for test, detail in outcomes:
                tests[test.id()] = {"status": status, "detail": detail}
        for test in result.unexpectedSuccesses:
            tests[test.id()] = {"status": "unexpected_success"}
        passed_all = bool(tests) and set(result.passed) == set(request["tests"])
        report["status"] = "passed" if passed_all and result.wasSuccessful() and result.testsRun == len(tests) else "failed"
    except SyntaxError:
        report.update(status="failed", stage="syntax", detail=traceback.format_exc())
    except Exception:  # noqa: BLE001 -- retain the actual import or runner traceback in the verdict.
        report["status"] = "failed" if report["stage"] == "import" else "error"
        report["detail"] = traceback.format_exc()
    return report


if __name__ == "__main__":
    result = run(json.load(sys.stdin))
    Path(sys.argv[1]).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
