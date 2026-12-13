import tempfile
import unittest
from pathlib import Path
from typing import override

from tools import typing_gate

# Build suppression samples at runtime so line-based gates don't read them as directives.
COMMENT = "#"
POLICY = """[tool.basedpyright]
pythonVersion = "3.15"
typeCheckingMode = "recommended"
include = ["src", "tests", "tools", "scripts"]
"""


class TypingGateTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.write("pyproject.toml", POLICY)
        self.write(".python-version", "3.15.2\n")

    def write(self, name: str, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")

    def assert_fails(self, fragment: str) -> None:
        errors = typing_gate.check(self.root)
        self.assertTrue(any(fragment in error for error in errors), errors)

    def test_policy_and_scoped_ignores_pass(self) -> None:
        self.write(
            "src/ok.py",
            f'x = int("1")  {COMMENT} pyright: ignore[reportAny]  # untyped boundary\n'
            + f"y = 2  {COMMENT} basedpyright: ignore[reportUnusedVariable, reportAny]\n",
        )
        self.assertEqual(typing_gate.check(self.root), [])

    def test_config_rules(self) -> None:
        for policy, fragment in (
            (POLICY + "failOnWarnings = false\n", "keys not allowed: failOnWarnings"),
            (POLICY.replace('"recommended"', '"standard"'), "typeCheckingMode"),
            (POLICY.replace('"3.15"', '"3.14"'), 'pythonVersion must be "3.15"'),
            (POLICY.replace(', "scripts"', ""), "include lacks scripts"),
            (POLICY + '\n[tool.pyright]\ntypeCheckingMode = "basic"\n', "[tool.pyright]"),
            ("[project]\n", "[tool.basedpyright] is missing"),
        ):
            with self.subTest(fragment=fragment):
                self.write("pyproject.toml", policy)
                self.assert_fails(fragment)

    def test_competing_config_files(self) -> None:
        for name in (
            "pyrightconfig.json",
            "basedpyrightconfig.json",
            ".basedpyright/baseline.json",
        ):
            with self.subTest(name=name):
                self.write(name, "{}\n")
                self.assert_fails(name.split("/")[0])
                (self.root / name).unlink()

    def test_suppression_comments(self) -> None:
        for comment, fragment in (
            (f"{COMMENT} pyright: basic", "file-level pyright pragma"),
            (f"{COMMENT} basedpyright: reportAny=false", "file-level pyright pragma"),
            (f"{COMMENT} type: ignore", "type: ignore"),
            (f"{COMMENT} type: ignore[attr-defined]", "type: ignore"),
            (f"# noqa: E501  {COMMENT} type:ignore", "type: ignore"),
            (f"{COMMENT} pyright: ignore", "pyright: ignore needs a [ruleName]"),
            (f"{COMMENT} pyright: ignore[]", "pyright: ignore needs a [ruleName]"),
        ):
            with self.subTest(comment=comment):
                self.write("src/bad.py", f"x = 1  {comment}\n")
                self.assert_fails(f"bad.py:1: {fragment}")

    def test_only_real_comments_in_scanned_files_count(self) -> None:
        self.write(
            "tests/fixture.py",
            f'TEXT = "{COMMENT} type: ignore"\nDOC = """{COMMENT} pyright: basic"""\n',
        )
        for directory in (".venv", "dist", "build", "__pycache__", ".ruff_cache"):
            self.write(f"{directory}/skipped.py", f"x = 1  {COMMENT} type: ignore\n")
        self.assertEqual(typing_gate.check(self.root), [])
