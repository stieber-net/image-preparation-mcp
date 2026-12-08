"""Directories the server may write to."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from .models import WorkflowError


class AccessError(WorkflowError):
    pass


class WriteAccess:
    """Restricts writes to allowed directories. Paths are resolved, including symbolic links and "..", first."""

    def __init__(self, roots: Iterable[Path], reason: str = "") -> None:
        self.roots = tuple(dict.fromkeys(Path(root).resolve() for root in roots))
        self.reason = reason

    @classmethod
    def from_config(cls, allow: Iterable[str], cwd: Path | None = None) -> WriteAccess:
        cwd = (cwd or Path.cwd()).resolve()
        allowed = [Path(item).expanduser() for item in allow]
        if allowed:
            return cls(path if path.is_absolute() else cwd / path for path in allowed)
        if cwd == Path(cwd.anchor) or cwd == Path.home().resolve():
            return cls(
                [],
                f"No write directory is configured, and the working directory {cwd} is a home or root "
                "directory and therefore not allowed implicitly.",
            )
        return cls([cwd])

    def check(self, path: Path) -> Path:
        resolved = path.resolve()
        if any(resolved == root or root in resolved.parents for root in self.roots):
            return resolved
        if not self.roots:
            raise AccessError(f"{self.reason} Start the server with --allow <directory> to permit writing.")
        allowed = ", ".join(str(root) for root in self.roots)
        raise AccessError(
            f"Writing to {resolved} is not allowed. Allowed directories: {allowed}. "
            "Add directories with --allow <directory> in the MCP client configuration."
        )

    def describe(self) -> str:
        if not self.roots:
            return f"Writing is disabled. {self.reason}"
        return "Writable directories: " + ", ".join(str(root) for root in self.roots)
