"""Generate platform-owned, text-only canonical repair patches."""

from __future__ import annotations

import difflib
import os
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


class CanonicalPatchError(ValueError):
    """The candidate worktree cannot be represented as an allowed text patch."""


@dataclass(frozen=True)
class CanonicalPatch:
    text: str
    changed_paths: tuple[str, ...]

    @property
    def size_bytes(self) -> int:
        return len(self.text.encode("utf-8"))


def _files(root: Path, *, allow_links=False, ignored_parts=(".git", "__pycache__")) -> dict[str, Path]:
    if not root.is_dir():
        raise CanonicalPatchError("patch source must be a directory")
    found: dict[str, Path] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if any(part in ignored_parts for part in relative.parts):
            continue
        if path.is_symlink():
            if allow_links:
                found[relative.as_posix()] = path
                continue
            raise CanonicalPatchError(
                f"symbolic links are not supported: {relative.as_posix()}"
            )
        if path.is_file():
            found[relative.as_posix()] = path
        elif not path.is_dir():
            raise CanonicalPatchError(
                f"unsupported filesystem entry: {relative.as_posix()}"
            )
    return found


def _decode(path: Path | None) -> list[str]:
    if path is None:
        return []
    content = path.read_bytes()
    if b"\0" in content:
        raise CanonicalPatchError(
            f"binary changes are not supported: {path.name}"
        )
    try:
        return content.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError as error:
        raise CanonicalPatchError(
            f"changed file is not UTF-8 text: {path.name}"
        ) from error


def _git_mode(path: Path) -> str:
    mode = path.stat().st_mode
    executable = bool(
        mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    )
    return "100755" if executable else "100644"


def generate_canonical_patch(
    original: Path,
    modified: Path,
    *,
    allowed_prefixes: tuple[str, ...] = ("input/",),
    allow_unchanged_symlinks: bool = False,
    ignored_parts: tuple[str, ...] = (".git", "__pycache__"),
) -> CanonicalPatch:
    """Return the canonical diff between two Case trees.

    The platform owns this operation. Agent-provided patch files are ignored;
    only the resulting worktree is compared with the clean Case snapshot.
    """

    if not allowed_prefixes or any(
        not prefix or prefix.startswith("/") or not prefix.endswith("/")
        for prefix in allowed_prefixes
    ):
        raise CanonicalPatchError("allowed prefixes are invalid")

    original_files = _files(original, allow_links=allow_unchanged_symlinks, ignored_parts=ignored_parts)
    modified_files = _files(modified, allow_links=allow_unchanged_symlinks, ignored_parts=ignored_parts)
    paths = sorted(original_files.keys() | modified_files.keys())
    sections: list[str] = []
    changed: list[str] = []

    for relative in paths:
        old_path = original_files.get(relative)
        new_path = modified_files.get(relative)
        if (old_path is not None and old_path.is_symlink()) or (new_path is not None and new_path.is_symlink()):
            if (old_path is not None and new_path is not None and old_path.is_symlink() and new_path.is_symlink()
                    and os.readlink(old_path) == os.readlink(new_path)):
                continue
            raise CanonicalPatchError(f"changed symbolic links are not supported: {relative}")
        old_bytes = old_path.read_bytes() if old_path else b""
        new_bytes = new_path.read_bytes() if new_path else b""
        if (old_path is not None and new_path is not None and old_bytes == new_bytes
                and _git_mode(old_path) == _git_mode(new_path)):
            continue

        normalized = PurePosixPath(relative).as_posix()
        if normalized != relative or not any(
            relative.startswith(prefix) for prefix in allowed_prefixes
        ):
            raise CanonicalPatchError(
                f"change is outside allowed paths: {relative}"
            )

        changed.append(relative)
        old_name = _quoted_path(f"a/{relative}")
        new_name = _quoted_path(f"b/{relative}")
        sections.append(f"diff --git {old_name} {new_name}\n")
        if old_path is None and new_path is not None:
            sections.append(f"new file mode {_git_mode(new_path)}\n")
        elif old_path is not None and new_path is None:
            sections.append(f"deleted file mode {_git_mode(old_path)}\n")
        elif old_path is not None and new_path is not None:
            old_mode = _git_mode(old_path)
            new_mode = _git_mode(new_path)
            if old_mode != new_mode:
                sections.append(f"old mode {old_mode}\n")
                sections.append(f"new mode {new_mode}\n")
        for line in difflib.unified_diff(
                _decode(old_path),
                _decode(new_path),
                fromfile=old_name if old_path else "/dev/null",
                tofile=new_name if new_path else "/dev/null",
                lineterm="\n",
            ):
            sections.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")

    if not changed:
        raise CanonicalPatchError("Agent made no allowed textual change")
    return CanonicalPatch("".join(sections), tuple(changed))


def _quoted_path(value: str) -> str:
    """Git C-quoting for nontrivial UTF-8 names; ordinary paths stay readable."""
    if all(33 <= b < 127 and b not in (34, 92) for b in value.encode("utf-8")):
        return value
    result = []
    for b in value.encode("utf-8"):
        if b in (34, 92): result.append("\\" + chr(b))
        elif 32 <= b < 127: result.append(chr(b))
        else: result.append("\\%03o" % b)
    return '"' + "".join(result) + '"'


def write_canonical_patch(path: Path, patch: CanonicalPatch) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(patch.text)
    temporary.replace(path)
    return path
