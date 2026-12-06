import tempfile
import unittest
from pathlib import Path
from typing import override

from tools import typing_gate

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

    def test_repository_passes(self) -> None:
        self.assertEqual(typing_gate.check(Path(__file__).resolve().parents[1]), [])

    def test_policy_and_scoped_ignores_pass(self) -> None:
        self.write(
            "src/ok.py",
            'x = int("1")  # pyright: ignore[reportAny]  # untyped boundary\n'
            + "y = 2  # basedpyright: ignore[reportUnusedVariable, reportAny]\n",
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
            ("# pyright: basic", "file-level pyright pragma"),
            ("# basedpyright: reportAny=false", "file-level pyright pragma"),
            ("# type: ignore", "type: ignore"),
            ("# type: ignore[attr-defined]", "type: ignore"),
            ("# noqa: E501  # type:ignore", "type: ignore"),
            ("# pyright: ignore", "pyright: ignore needs a [ruleName]"),
            ("# pyright: ignore[]", "pyright: ignore needs a [ruleName]"),
        ):
            with self.subTest(comment=comment):
                self.write("src/bad.py", f"x = 1  {comment}\n")
                self.assert_fails(f"bad.py:1: {fragment}")

    def test_only_real_comments_in_scanned_files_count(self) -> None:
        self.write("tests/fixture.py", 'TEXT = "# type: ignore"\nDOC = """# pyright: basic"""\n')
        for directory in (".venv", "dist", "build", "__pycache__", ".ruff_cache"):
            self.write(f"{directory}/skipped.py", "x = 1  # type: ignore\n")
        self.assertEqual(typing_gate.check(self.root), [])
