"""Tests that modules, exported public symbols, and top-level variables include docstrings.

This test parses modules' AST to avoid executing top-level code. It enforces
that:

- Every Python module under `src/`, `tests/`, and `scripts/` contains a non-empty
  module-level docstring.
- Every exported function or class (listed in `__all__`) has a non-empty
  docstring.
- Every module-scope assignment (including nested blocks, excluding function and
  class bodies) has a string literal immediately following it (PEP 257 attribute
  docstring), so constants and configuration stay documented.
"""

import ast
from collections.abc import AsyncIterator, Iterator

import pytest
from anyio import Path

__all__ = ()
"""Public API of this test module (empty: no symbols are exported)."""

_GLOB_SPEC = """
.agents/skills/**/*.py
src/**/*.py
tests/**/*.py
scripts/**/*.py
"""
"""Glob patterns relative to the repository root. Only files matching an
include pattern and no exclude pattern are considered candidates."""


def _iter_glob_patterns(spec: str) -> Iterator[tuple[str, bool]]:
    """Parse a gitignore-style, multi-line glob specification.

    The ``spec`` string is interpreted as a sequence of lines applied from
    top to bottom. Empty lines and lines starting with ``#`` are ignored.
    Lines beginning with ``!`` are treated as exclusions.  The function
    yields ``(pattern, is_exclude)`` pairs in the original order.
    """
    for raw in spec.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        is_exclude = line.startswith("!")
        pattern = line[1:] if is_exclude else line
        if not pattern:
            continue
        yield pattern, is_exclude


async def _find_py_files() -> list[Path]:
    """Return sorted Python file paths matching ``_GLOB_SPEC``.

    The helper is intentionally very similar to ``_get_candidate_files`` in
    :mod:`tests.test_git_executable` with the only difference being that this
    function returns a list instead of yielding an iterator.  Keeping the
    implementations in each file avoids a separate shared module and is fine
    per the refactoring instructions.
    """
    root = Path(__file__).parent.parent  # repo root
    yielded: set[Path] = set()
    result: list[Path] = []

    async def _iter_files(pattern: str) -> AsyncIterator[Path]:
        """Yield all files matching the given glob pattern, relative to the repo root."""
        async for p in root.glob(pattern):
            if await p.is_file():
                yield p

    for pattern, is_exclude in _iter_glob_patterns(_GLOB_SPEC):
        if is_exclude:
            async for p in root.glob(pattern):
                yielded.discard(p)
                if p in result:
                    result.remove(p)
        else:
            async for p in _iter_files(pattern):
                if p not in yielded:
                    yielded.add(p)
                    result.append(p)
    return sorted(result)


def _extract_all_tuple(node: ast.Module) -> tuple[str, ...] | None:
    """Parse a module AST and return the `__all__` tuple of names, if present.

    Returns None if `__all__` is not present or cannot be statically determined
    as a tuple of string constants.
    """

    for stmt in node.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    val = stmt.value
                    if isinstance(val, ast.Tuple):
                        try:
                            names = tuple(
                                elt.value
                                for elt in val.elts
                                if isinstance(elt, ast.Constant)
                                and isinstance(elt.value, str)
                            )
                        except Exception:
                            return None
                        if len(names) == len(val.elts):
                            return names
        elif isinstance(stmt, ast.AnnAssign):
            target = stmt.target
            if isinstance(target, ast.Name) and target.id == "__all__":
                val = stmt.value
                if isinstance(val, ast.Tuple):
                    try:
                        names = tuple(
                            elt.value
                            for elt in val.elts
                            if isinstance(elt, ast.Constant)
                            and isinstance(elt.value, str)
                        )
                    except Exception:
                        return None
                    if len(names) == len(val.elts):
                        return names
    return None


def _find_def_node(node: ast.Module, name: str) -> ast.AST | None:
    """Find a top-level definition node (FunctionDef/ClassDef) for `name`.

    Returns None if not found or the name corresponds to an assignment.
    """

    for stmt in node.body:
        if (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and stmt.name == name
        ):
            return stmt
        if isinstance(stmt, ast.Assign):
            for targ in stmt.targets:
                if isinstance(targ, ast.Name) and targ.id == name:
                    return stmt
    return None


def _iter_assignments_in_body(
    body: list[ast.stmt],
) -> Iterator[tuple[str, list[ast.stmt], int]]:
    """Yield (variable name, body, index) for assignments in a statement body.

    Nested blocks (``if``/``for``/``while``/``with``/``try``/``match``) are
    visited recursively so constants declared inside them are held to the same
    documentation rule. Function and class bodies are not visited; their
    members are not module-level state.
    """
    for idx, stmt in enumerate(body):
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    yield target.id, body, idx
        elif isinstance(stmt, ast.AnnAssign):
            target = stmt.target
            if isinstance(target, ast.Name):
                yield target.id, body, idx
        elif isinstance(stmt, ast.If):
            yield from _iter_assignments_in_body(stmt.body)
            if stmt.orelse:
                yield from _iter_assignments_in_body(stmt.orelse)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            yield from _iter_assignments_in_body(stmt.body)
            if stmt.orelse:
                yield from _iter_assignments_in_body(stmt.orelse)
        elif isinstance(stmt, ast.While):
            yield from _iter_assignments_in_body(stmt.body)
            if stmt.orelse:
                yield from _iter_assignments_in_body(stmt.orelse)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            yield from _iter_assignments_in_body(stmt.body)
        elif isinstance(stmt, ast.Try):
            yield from _iter_assignments_in_body(stmt.body)
            for handler in stmt.handlers:
                yield from _iter_assignments_in_body(handler.body)
            if stmt.orelse:
                yield from _iter_assignments_in_body(stmt.orelse)
            if stmt.finalbody:
                yield from _iter_assignments_in_body(stmt.finalbody)
        elif isinstance(stmt, ast.Match):
            for case in stmt.cases:
                yield from _iter_assignments_in_body(case.body)
        # Do not recurse into FunctionDef, AsyncFunctionDef, ClassDef


def _iter_assignments(
    node: ast.Module,
) -> Iterator[tuple[str, list[ast.stmt], int]]:
    """Yield (variable name, body, index) for every assignment in a module."""
    yield from _iter_assignments_in_body(node.body)


def _get_assignment_docstring(body: list[ast.stmt], stmt_index: int) -> str | None:
    """Return the PEP 257 attribute docstring of an assignment, if present.

    An attribute docstring is a string literal that immediately follows a
    simple assignment. ``ast.get_docstring`` reads only the leading string of a
    module, class, or function, so the sibling statement after the assignment
    is inspected here. A blank string does not count as documentation.
    """
    next_index = stmt_index + 1
    if next_index >= len(body):
        return None
    next_stmt = body[next_index]
    if not isinstance(next_stmt, ast.Expr):
        return None
    value = next_stmt.value
    if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
        return None
    doc = value.value
    if not doc.strip():
        return None
    return doc


def test_attribute_docstring_follows_assignment() -> None:
    """A string literal immediately after an assignment documents it."""
    src = '"""module doc"""\n\n__all__ = ()\n"""Public API."""\n'
    node = ast.parse(src)
    assert list(_iter_assignments(node)) == [("__all__", node.body, 1)]
    assert _get_assignment_docstring(node.body, 1) == "Public API."


def test_module_docstring_does_not_document_the_next_assignment() -> None:
    """The module docstring documents the module, not the first assignment."""
    src = '"""module doc"""\nFOO = 1\n'
    node = ast.parse(src)
    assert list(_iter_assignments(node)) == [("FOO", node.body, 1)]
    assert _get_assignment_docstring(node.body, 1) is None


def test_assignment_needs_a_following_string() -> None:
    """An assignment with no following string literal is undocumented."""
    src = "FOO = 1\nBAR = 2\n"
    node = ast.parse(src)
    assert _get_assignment_docstring(node.body, 0) is None


def test_blank_attribute_docstring_is_rejected() -> None:
    """A whitespace-only string literal does not count as a docstring."""
    src = 'FOO = 1\n"""   """\n'
    node = ast.parse(src)
    assert _get_assignment_docstring(node.body, 0) is None


def test_nested_assignment_uses_the_same_rule() -> None:
    """Assignments inside nested blocks are documented by a following string."""
    src = 'if True:\n    FOO = 1\n    """FOO doc."""\n'
    node = ast.parse(src)
    assignments = list(_iter_assignments(node))
    assert len(assignments) == 1
    name, body, stmt_index = assignments[0]
    assert name == "FOO"
    assert _get_assignment_docstring(body, stmt_index) == "FOO doc."


def test_def_immediately_after_module_docstring_is_flagged() -> None:
    """Ensure a function defined right after the module docstring is *not*
    treated as having that docstring.

    The tests above covered assignments; this one verifies that the same
    problematic layout doesn't trick the function-checking logic.  Future
    refactors should keep this behaviour.
    """
    src = '"""module doc"""\ndef foo():\n    pass\n'
    node = ast.parse(src)
    # foo should be the second statement; ast.get_docstring must return None
    func = node.body[1]
    assert isinstance(func, ast.FunctionDef)
    assert ast.get_docstring(func) is None

    # also verify the exported-object path behaves correctly
    src2 = '"""module doc"""\ndef foo():\n    pass\n__all__ = ("foo",)\n'
    node2 = ast.parse(src2)
    def_node = _find_def_node(node2, "foo")
    assert isinstance(def_node, ast.FunctionDef)
    assert ast.get_docstring(def_node) is None


def test_shebang_and_assignment_are_ignored() -> None:
    """A shebang line before the module docstring should not affect detection.

    There used to be a bug where the shebang counted as a statement and the
    docstring was mis-attributed to subsequent variables.
    """
    src = '#!/usr/bin/env python\n"""module doc"""\nFOO = 1\n'
    node = ast.parse(src)
    assert list(_iter_assignments(node)) == [("FOO", node.body, 1)]
    assert _get_assignment_docstring(node.body, 1) is None


def test_shebang_and_def_are_flagged() -> None:
    """Function after a shebang+module docstring should still have no doc."""
    src = '#!/usr/bin/env python\n"""module doc"""\ndef foo():\n    pass\n'
    node = ast.parse(src)
    func = node.body[1]
    assert isinstance(func, ast.FunctionDef)
    assert ast.get_docstring(func) is None


@pytest.mark.anyio
async def test_modules_and_exported_objects_have_docstrings() -> None:
    """Assert each module and its exported/top-level objects have docstrings.

    In addition to checking module-level and exported function/class docstrings,
    this test asserts that every assignment has an attribute docstring: a string
    literal immediately following the assignment.
    """

    failures: list[str] = []

    for path in await _find_py_files():
        text = await path.read_text(encoding="utf-8")
        try:
            node = ast.parse(text, filename=path)
        except SyntaxError as exc:
            failures.append(f"{path}: SyntaxError: {exc}")
            continue

        # module docstring
        mod_doc = ast.get_docstring(node)
        if not (isinstance(mod_doc, str) and mod_doc.strip()):
            failures.append(f"{path}: missing module-level docstring")
            continue

        # ensure that every tracked assignment has an attribute docstring:
        # a string literal immediately following the assignment
        for var_name, body, stmt_index in _iter_assignments(node):
            doc = _get_assignment_docstring(body, stmt_index)
            if doc is None:
                failures.append(
                    f"{path}: variable {var_name!r} is missing an attribute docstring"
                )

        exported = _extract_all_tuple(node)
        if not exported:
            # no explicit exports — nothing to check for individual docstrings
            continue

        for name in exported:
            def_node = _find_def_node(node, name)
            if def_node is None:
                # exported name may be a re-export or constant; skip
                continue
            if isinstance(
                def_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                if not ast.get_docstring(def_node):
                    failures.append(f"{path}: exported {name!r} is missing a docstring")

    if failures:
        raise AssertionError("Docstring compliance failures:\n" + "\n".join(failures))


@pytest.mark.anyio
async def test_all_top_level_definitions_have_docstrings() -> None:
    """Assert every top-level API surface is documented.

    This enforces that all top-level `def`/`class` objects in modules under
    `src/`, `tests/`, and `scripts/` include non-empty docstrings — private and public
    symbols alike — and that every module-scope assignment (excluding function and
    class bodies) is followed by an attribute docstring string literal.
    """

    failures: list[str] = []

    for path in await _find_py_files():
        text = await path.read_text(encoding="utf-8")
        try:
            node = ast.parse(text, filename=path)
        except SyntaxError as exc:
            failures.append(f"{path}: SyntaxError: {exc}")
            continue

        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = getattr(stmt, "name", "<unknown>")
                doc = ast.get_docstring(stmt)
                if not (isinstance(doc, str) and doc.strip()):
                    failures.append(
                        f"{path}: top-level {name!r} is missing a docstring"
                    )

        # ensure that every tracked assignment has an attribute docstring:
        # a string literal immediately following the assignment
        for var_name, body, stmt_index in _iter_assignments(node):
            doc = _get_assignment_docstring(body, stmt_index)
            if doc is None:
                failures.append(
                    f"{path}: variable {var_name!r} is missing an attribute docstring"
                )

    if failures:
        raise AssertionError("Top-level docstring failures:\n" + "\n".join(failures))


def _iter_function_and_class_nodes(
    node: ast.AST,
) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef]:
    """Yield every FunctionDef/AsyncFunctionDef/ClassDef node at any depth.

    This walks the AST recursively to find nested functions, methods, and
    nested classes so tests can assert docstrings for non-top-level defs.
    """

    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield child
            # recurse into the child to find nested defs inside it
            yield from _iter_function_and_class_nodes(child)
        else:
            yield from _iter_function_and_class_nodes(child)


@pytest.mark.anyio
async def test_all_defs_at_any_depth_have_docstrings() -> None:
    """Assert every function/class (at any nesting level) has a docstring.

    This enforces docstrings for class methods, nested (inner) functions,
    and nested classes across `src/`, `tests/`, and `scripts/`. It applies to private and
    dunder names as well (per current request).
    """

    failures: list[str] = []

    for path in await _find_py_files():
        text = await path.read_text(encoding="utf-8")
        try:
            node = ast.parse(text, filename=path)
        except SyntaxError as exc:
            failures.append(f"{path}: SyntaxError: {exc}")
            continue

        for def_node in _iter_function_and_class_nodes(node):
            if isinstance(def_node, ast.ClassDef):
                name = def_node.name
                doc = ast.get_docstring(def_node)
                if not (isinstance(doc, str) and doc.strip()):
                    failures.append(f"{path}: class {name!r} is missing a docstring")
            else:
                # FunctionDef or AsyncFunctionDef (methods and nested functions)
                name = getattr(def_node, "name", "<unknown>")
                doc = ast.get_docstring(def_node)
                if not (isinstance(doc, str) and doc.strip()):
                    failures.append(
                        f"{path}: function {name!r} (nested/method) is missing a docstring"
                    )

    if failures:
        raise AssertionError(
            "Nested-definition docstring failures:\n" + "\n".join(failures)
        )
