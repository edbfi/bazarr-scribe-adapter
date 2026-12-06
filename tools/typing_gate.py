"""Fail when the basedpyright policy is weakened or a type check is suppressed."""

import re
import sys
import tokenize
import tomllib
from pathlib import Path
from typing import TypeIs

ALLOWED_KEYS = frozenset({"pythonVersion", "typeCheckingMode", "include"})
REQUIRED_INCLUDES = ("src", "tests", "tools", "scripts")
COMPETING_FILES = ("pyrightconfig.json", "basedpyrightconfig.json")
SKIPPED_DIRS = frozenset(
    {".git", ".venv", "build", "dist", "__pycache__", ".pytest_cache", ".ruff_cache"}
)
TYPE_IGNORE = re.compile(r"type:\s*ignore\b")
PYRIGHT_DIRECTIVE = re.compile(r"(?:based)?pyright:\s*(.*)")
SCOPED_IGNORE = re.compile(r"ignore\[\s*[A-Za-z]\w*(?:\s*,\s*[A-Za-z]\w*)*\s*\]")


def _is_table(value: object) -> TypeIs[dict[str, object]]:
    # TOML table keys are always strings.
    return isinstance(value, dict)


def _is_array(value: object) -> TypeIs[list[object]]:
    return isinstance(value, list)


def check_config(root: Path) -> list[str]:
    errors: list[str] = []
    try:
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
        pyproject: dict[str, object] = tomllib.loads(text)
    except (OSError, tomllib.TOMLDecodeError) as error:
        return [f"pyproject.toml: unreadable ({error})"]
    tool = pyproject.get("tool", {})
    if not _is_table(tool):
        return ["pyproject.toml: [tool] is not a table"]
    if "pyright" in tool:
        errors.append("pyproject.toml: [tool.pyright] competes with [tool.basedpyright]")
    config = tool.get("basedpyright")
    if not _is_table(config):
        return [*errors, "pyproject.toml: [tool.basedpyright] is missing"]

    extra = sorted(set(config) - ALLOWED_KEYS)
    if extra:
        errors.append(f"[tool.basedpyright]: keys not allowed: {', '.join(extra)}")
    if config.get("typeCheckingMode") != "recommended":
        errors.append('[tool.basedpyright]: typeCheckingMode must be "recommended"')

    try:
        pinned = (root / ".python-version").read_text(encoding="utf-8").strip()
    except OSError:
        errors.append(".python-version: unreadable")
    else:
        expected = ".".join(pinned.split(".")[:2])
        if config.get("pythonVersion") != expected:
            errors.append(f'[tool.basedpyright]: pythonVersion must be "{expected}"')

    include = config.get("include")
    entries = include if _is_array(include) else []
    missing = [name for name in REQUIRED_INCLUDES if name not in entries]
    if missing:
        errors.append(f"[tool.basedpyright]: include lacks {', '.join(missing)}")

    errors.extend(f"{name}: competing config" for name in COMPETING_FILES if (root / name).exists())
    if (root / ".basedpyright").exists():
        errors.append(".basedpyright: baseline is not allowed")
    return errors


def check_comment(comment: str) -> list[str]:
    errors: list[str] = []
    for part in comment.split("#")[1:]:
        text = part.strip()
        if TYPE_IGNORE.match(text):
            errors.append("type: ignore is not allowed")
            continue
        directive = PYRIGHT_DIRECTIVE.match(text)
        if directive is None:
            continue
        rest = directive.group(1)
        if not rest.startswith("ignore"):
            errors.append("file-level pyright pragma is not allowed")
        elif not SCOPED_IGNORE.match(rest):
            errors.append("pyright: ignore needs a [ruleName]")
    return errors


def python_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for directory, dirnames, filenames in root.walk():
        dirnames[:] = sorted(name for name in dirnames if name not in SKIPPED_DIRS)
        files.extend(
            directory / name for name in sorted(filenames) if name.endswith((".py", ".pyi"))
        )
    return files


def check_sources(root: Path) -> list[str]:
    errors: list[str] = []
    for path in python_files(root):
        name = path.relative_to(root)
        try:
            with path.open("rb") as source:
                for token in tokenize.tokenize(source.readline):
                    if token.type == tokenize.COMMENT:
                        line = token.start[0]
                        errors.extend(f"{name}:{line}: {e}" for e in check_comment(token.string))
        except (OSError, SyntaxError, tokenize.TokenError) as error:
            errors.append(f"{name}: cannot tokenize ({error})")
    return errors


def check(root: Path) -> list[str]:
    return [*check_config(root), *check_sources(root)]


def main() -> int:
    errors = check(Path(__file__).resolve().parents[1])
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        return 1
    print("typing gate: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
