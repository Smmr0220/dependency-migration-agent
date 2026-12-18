"""Look up exact Python symbols in the selected environment's installed, versioned type declarations."""

import ast
import base64
import json
import re
import subprocess
from functools import cached_property
from hashlib import sha256
from importlib.metadata import Distribution
from pathlib import Path


def target_library_paths(python):
    # -I -S excludes the checkout, user packages and site startup hooks. On older Python,
    # -S can hide a venv's prefix, so use the registered launcher's pyvenv.cfg when present.
    probe = """
import json, sys, sysconfig
from pathlib import Path
bin_dir = Path(sys.executable).parent
venv = next((p for p in (bin_dir, bin_dir.parent) if (p / 'pyvenv.cfg').is_file()), None)
paths = sysconfig.get_paths(vars={'base': str(venv), 'platbase': str(venv)} if venv else {})
print(json.dumps(list(dict.fromkeys([paths['purelib'], paths['platlib']]))))
"""
    result = subprocess.run([python, "-I", "-S", "-c", probe], capture_output=True, text=True, timeout=10, check=True)
    return json.loads(result.stdout)


def definitions(nodes, lines, parent=""):
    for node in nodes:
        if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        name = f"{parent}.{node.name}" if parent else node.name
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        body = node.body[0]
        end = body.lineno
        decorators = getattr(body, "decorator_list", ())
        if decorators:
            end = decorators[0].lineno - 1
        elif not lines[end - 1][:body.col_offset].strip():
            end -= 1
        yield name, start, end
        if isinstance(node, ast.ClassDef):
            yield from definitions(node.body, lines, name)


class InstalledDeclarations:
    def __init__(self, python, package, version):
        self.python, self.package, self.version = python, package, version

    @cached_property
    def sections(self):
        paths = target_library_paths(self.python)

        def installed(name, version):
            dist = next(Distribution.discover(name=name, path=paths), None)
            if dist is None or dist.version != version:
                found = dist.version if dist else "missing"
                raise ValueError(f"Expected installed declarations for {name}=={version}, found {found}")
            return dist

        root = installed(self.package, self.version)
        packages = [root]
        for requirement in root.requires or ():
            # Only unconditional, exact direct pins belong to this task's dependency set.
            pin = re.fullmatch(r"([\w.-]+)\s*(?:==\s*([\w.+!-]+)|\(\s*==\s*([\w.+!-]+)\s*\))", requirement.strip())
            if pin:
                packages.append(installed(pin[1], pin[2] or pin[3]))
        sections = []
        for dist in packages:
            package = re.sub(r"[-_.]+", "-", dist.metadata["Name"]).lower()
            for item in sorted(dist.files or ()):
                if item.suffix != ".pyi" or item.is_absolute() or ".." in item.parts:
                    continue
                base = Path(dist.locate_file("")).resolve()
                path = Path(dist.locate_file(item)).resolve()
                if not path.is_relative_to(base) or not item.hash or item.hash.mode != "sha256":
                    continue
                data = path.read_bytes()
                if base64.urlsafe_b64encode(sha256(data).digest()).decode().rstrip("=") != item.hash.value:
                    raise ValueError(f"Installed declaration differs from the package RECORD: {item}")
                lines = data.decode("utf-8").splitlines()
                for symbol, first, last in definitions(ast.parse(data).body, lines):
                    sections.append({
                        "chunk_id": f"{package}/{dist.version}/{item}:L{first}", "title": symbol,
                        "source_kind": "installed_stub", "package": package, "package_version": dist.version,
                        "path": item.as_posix(), "first_line": first, "last_line": last,
                        "source_url": f"{path.as_uri()}#L{first}-L{last}", "text": "\n".join(lines[first - 1:last]),
                    })
        return sections

    def search(self, names):
        hits = []
        for section in self.sections:
            symbol = section["title"]
            module = section["path"].removesuffix(".pyi").replace("/", ".").removesuffix(".__init__")
            if any(name in (symbol, f"{module}.{symbol}", symbol.rsplit(".", 1)[-1]) for name in names):
                hits.append(dict(section, rank=len(hits) + 1))
                if len(hits) == 3:
                    break
        return hits
