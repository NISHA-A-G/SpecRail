"""Lexical checks only. Workspace operations must also check resolved paths."""

from pathlib import PurePosixPath


def relative_path(path: str) -> str:
    parts = path.split("/")
    if (
        not path.strip()
        or path.startswith(("-", "@"))
        or any(not part or part in {".", "..", ".git"} for part in parts)
        or any(c in path for c in "\\:*?[]")
        or not path.isprintable()
    ):
        raise ValueError(f"Expected a clean relative POSIX path: {path!r}")
    return path


def under(path: str, roots: tuple[str, ...]) -> bool:
    return any(PurePosixPath(path).is_relative_to(root) for root in roots)
