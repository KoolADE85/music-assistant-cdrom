"""Project-wide bans that ruff and ty cannot enforce on their own.

- No comments that silence a linter: ``noqa`` (also as ``ruff: noqa`` or ``flake8: noqa``) and
  ruff's ``ruff: disable`` ranges.
- No comments that silence a type checker: ``ty: ignore``, ``type: ignore``, ``pyright: ignore``,
  ``pyrefly: ignore``, ``pyre-ignore``/``pyre-fixme`` and mypy's ``ignore-errors`` and
  ``disable-error-code``.
- No ``@no_type_check`` decorator, which silences a type checker for a whole function or class.
- No cast to ``Any``: ``cast(Any, x)``, ``cast("Any", x)``, ``typing.cast(typing.Any, x)``, and the
  same through ``typing_extensions`` or renamed imports.
"""

import ast
import io
import re
import tokenize
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CHECKED_FOLDERS = ("cdrom", "tests")
TYPING_MODULES = frozenset({"typing", "typing_extensions"})

SUPPRESSION_COMMENT = re.compile(
    r"#\s*(?:(?:(?:ruff|flake8)\s*:\s*)?noqa\b"
    r"|ruff\s*:\s*disable"
    r"|(?:ty|type|pyright|pyrefly)\s*:\s*ignore"
    r"|mypy\s*:\s*(?:ignore-errors|disable-error-code)"
    r"|pyre-(?:ignore|fixme))",
    re.IGNORECASE,
)


def _python_files() -> list[Path]:
    """Return every Python file in the checked folders."""
    return sorted(
        path for folder in CHECKED_FOLDERS for path in (PROJECT_ROOT / folder).rglob("*.py")
    )


def suppression_comments(source: str) -> list[int]:
    """Return the line numbers of comments that silence a linter or type checker."""
    return [
        token.start[0]
        for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type == tokenize.COMMENT and SUPPRESSION_COMMENT.search(token.string)
    ]


class _TypingNames:
    """The local names that refer to typing's ``cast``, ``Any`` and ``no_type_check``."""

    def __init__(self, tree: ast.Module) -> None:
        self.modules: set[str] = set()
        self.names: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.modules.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name in TYPING_MODULES
                )
            elif isinstance(node, ast.ImportFrom) and node.module in TYPING_MODULES:
                self.names.update({alias.asname or alias.name: alias.name for alias in node.names})

    def refers_to(self, node: ast.expr, name: str) -> bool:
        """Return whether the expression is typing's ``name``."""
        if isinstance(node, ast.Name):
            return self.names.get(node.id) == name
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            return node.attr == name and node.value.id in self.modules
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value.strip() in {name, *(f"{module}.{name}" for module in TYPING_MODULES)}
        return False


def banned_constructs(source: str) -> list[int]:
    """Return the line numbers of casts to Any and ``@no_type_check`` decorators."""
    tree = ast.parse(source)
    typing_names = _TypingNames(tree)
    lines: list[int] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and typing_names.refers_to(node.func, "cast")
            and node.args
            and typing_names.refers_to(node.args[0], "Any")
        ):
            lines.append(node.lineno)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            lines.extend(
                decorator.lineno
                for decorator in node.decorator_list
                if typing_names.refers_to(decorator, "no_type_check")
            )
    return lines


@pytest.mark.parametrize(
    "path", _python_files(), ids=lambda path: str(path.relative_to(PROJECT_ROOT))
)
def test_no_suppressions(path: Path) -> None:
    """No file silences a linter or type checker, or casts to Any."""
    source = path.read_text()

    assert suppression_comments(source) == [], "comments that silence a linter or type checker"
    assert banned_constructs(source) == [], "casts to Any or @no_type_check"


def test_files_are_found() -> None:
    """The checks above see the provider and the tests."""
    names = {path.name for path in _python_files()}

    assert {"provider.py", "conftest.py", "test_code_rules.py"} <= names


@pytest.mark.parametrize(
    "comment",
    [
        "# ty: ignore",
        "# ty: ignore[unresolved-attribute]",
        "# type: ignore",
        "# type:ignore[attr-defined]",
        "# noqa: E501  # type: ignore",
        "# pyright: ignore[reportGeneralTypeIssues]",
        "# pyrefly: ignore",
        "# pyre-ignore[16]",
        "# pyre-fixme",
        "# mypy: ignore-errors",
        "# mypy: disable-error-code=attr-defined",
        "# TY: IGNORE",
        "# noqa",
        "# noqa: PLR2004",
        "#noqa:E501",
        "# explained  # noqa: ARG001",
        "# ruff: noqa",
        "# ruff: noqa: D100",
        "# flake8: noqa",
        "# ruff: disable[E501]",
        "# NOQA",
    ],
)
def test_finds_suppression_comments(comment: str) -> None:
    """Every way of silencing a linter or type checker in a comment is found."""
    assert suppression_comments(f"value = 1  {comment}\n") == [1]


def test_suppression_text_outside_comments_is_allowed() -> None:
    """Strings and plain comments that mention the words are not suppressions."""
    source = 'text = "# type: ignore  # noqa"\n# the type is ignored, noqa is not needed\n'

    assert suppression_comments(source) == []


@pytest.mark.parametrize(
    "source",
    [
        "from typing import Any, cast\nvalue = cast(Any, 1)\n",
        'from typing import cast\nvalue = cast("Any", 1)\n',
        'from typing import cast\nvalue = cast("typing.Any", 1)\n',
        "import typing\nvalue = typing.cast(typing.Any, 1)\n",
        "import typing as t\nvalue = t.cast(t.Any, 1)\n",
        "from typing import Any as A, cast as c\nvalue = c(A, 1)\n",
        "from typing_extensions import Any, cast\nvalue = cast(Any, 1)\n",
        "from typing import no_type_check\n@no_type_check\ndef f(): ...\n",
        "import typing\n@typing.no_type_check\nclass C: ...\n",
    ],
)
def test_finds_banned_constructs(source: str) -> None:
    """Casts to Any and @no_type_check are found however typing is imported."""
    assert len(banned_constructs(source)) == 1


@pytest.mark.parametrize(
    "source",
    [
        'from typing import cast\nvalue = cast("dict[str, object]", 1)\n',
        "import ctypes\nfrom typing import Any\nvalue = ctypes.cast(Any, 1)\n",
        "from typing import Any\ndef cast(kind, value): ...\nvalue = cast(Any, 1)\n",
        "from typing import Any\nvalue: Any = 1\n",
    ],
)
def test_allows_other_casts(source: str) -> None:
    """Casts to other types, other functions called cast, and Any annotations are allowed."""
    assert banned_constructs(source) == []
