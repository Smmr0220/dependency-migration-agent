"""The distributions, versions and optional guide supplied with one migration task."""

import re
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path


@dataclass(frozen=True)
class DependencyUpgrade:
    package: str
    old_version: str
    target_version: str
    guide: Path | None = None
    guide_url: str | None = None
    guide_sha256: str | None = None

    def bind(self):
        if not re.fullmatch(r"[A-Za-z0-9]+(?:[-_.]+[A-Za-z0-9]+)*", self.package):
            raise ValueError(f"Invalid distribution name: {self.package!r}")
        if not self.old_version.strip() or not self.target_version.strip():
            raise ValueError(f"Supply old_version and target_version for {self.package}")
        package = re.sub(r"[-_.]+", "-", self.package).lower()
        if self.guide is None:
            if self.guide_url or self.guide_sha256:
                raise ValueError("A guide URL or digest requires a local guide file")
            return replace(self, package=package)
        path = self.guide.expanduser().resolve(strict=True)
        checksum = sha256(path.read_bytes()).hexdigest()
        if self.guide_sha256 and checksum != self.guide_sha256:
            raise ValueError(f"Guide checksum mismatch: {path}")
        return replace(self, package=package, guide=path, guide_url=self.guide_url or path.as_uri(), guide_sha256=checksum)

    def versions(self):
        return {"package": self.package, "old_version": self.old_version, "target_version": self.target_version}


def legacy_upgrade(target_version=None):
    """Adapt the original, Pydantic-only task format at its input boundary."""
    return DependencyUpgrade("pydantic", "1.x", target_version or "2.x")
