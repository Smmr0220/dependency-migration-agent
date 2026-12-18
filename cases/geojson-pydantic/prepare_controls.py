"""Build calibration patches outside the agent's checkout from the cached PR."""

import subprocess
import tempfile
from pathlib import Path

CACHE = Path(__file__).resolve().parents[2] / ".tmp/geojson-pydantic"
MERGED = "f704dfabf4ebc48d9581ade75d2989c64b2d7dc6"
DIFF = [
    "diff",
    "--binary",
    "--full-index",
    "--no-ext-diff",
    "--no-textconv",
    "--no-renames",
    "--src-prefix=a/",
    "--dst-prefix=b/",
]


def git(repo, *args, input_data=None):
    return subprocess.run(["git", "-C", repo, *args], input=input_data, check=True, stdout=subprocess.PIPE).stdout


def main():
    reference_repo = CACHE / "reference.git"
    base = git(reference_repo, "rev-parse", MERGED + "^1").decode().strip()
    reference = git(reference_repo, *DIFF, base, MERGED, "--", "geojson_pydantic")
    with tempfile.TemporaryDirectory(dir=CACHE) as scratch:
        tree = Path(scratch) / "checkout"
        subprocess.run(["git", "clone", "-q", "--no-checkout", "--", CACHE / "source", tree], check=True)
        git(tree, "checkout", "-q", "--detach", base)
        git(tree, "apply", "--index", "-", input_data=reference)
        if git(tree, "write-tree", "--prefix=geojson_pydantic/") != git(
            reference_repo, "rev-parse", MERGED + ":geojson_pydantic"
        ):
            raise ValueError("The reconstructed source package differs from the merged PR")

        geometry = tree / "geojson_pydantic/geometries.py"
        content = geometry.read_bytes()
        original = b"        return _position_wkt_coordinates(coordinates, force_z)\n"
        faulty = b"        return _position_wkt_coordinates((abs(coordinates[0]), *coordinates[1:]), force_z)\n"
        if content.count(original) != 1:
            raise ValueError("Expected exactly one Point WKT return statement")
        geometry.write_bytes(content.replace(original, faulty))
        lost_sign = git(tree, *DIFF, base, "--", "geojson_pydantic")

    controls = CACHE / "controls"
    controls.mkdir(exist_ok=True)
    (controls / "reference.patch").write_bytes(reference)
    (controls / "lost-sign.patch").write_bytes(lost_sign)
    print(f"Prepared reference.patch and lost-sign.patch in {controls}")


if __name__ == "__main__":
    main()
