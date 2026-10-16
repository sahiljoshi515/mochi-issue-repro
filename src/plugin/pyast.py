"""What the tools read from test source with ``ast``: its test ids, and whether a change only added
statements (the judge's rule for existing test modules)."""

from __future__ import annotations

import ast


def collect_test_ids(path: str, source: str) -> set[str]:
    """Every ``test*`` function and method in ``source`` as ``path::Class::name`` test ids (nested
    classes joined with ``::``); empty when the source does not parse."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    found: set[str] = set()

    def visit(body: list[ast.stmt], prefix: list[str]) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                found.add("::".join([path, *prefix, node.name]))
            elif isinstance(node, ast.ClassDef):
                visit(node.body, [*prefix, node.name])

    visit(tree.body, [])
    return found


def header(node: ast.ClassDef) -> str:
    """A class's dump without its body: its name, bases, keywords and decorators."""
    return ast.dump(
        ast.ClassDef(name=node.name, bases=node.bases, keywords=node.keywords, body=[], decorator_list=node.decorator_list, type_params=getattr(node, "type_params", []))
    )


def preserved(old: list[ast.stmt], new: list[ast.stmt]) -> bool:
    """Whether every statement of ``old`` appears unchanged and in order in ``new``: a module or
    class may only gain statements. A class keeps its header and, recursively, its body."""
    position = 0
    for node in old:
        wanted = ast.dump(node)
        while position < len(new):
            candidate = new[position]
            position += 1
            if isinstance(node, ast.ClassDef) and isinstance(candidate, ast.ClassDef) and candidate.name == node.name:
                if header(candidate) == header(node) and preserved(node.body, candidate.body):
                    break
            elif ast.dump(candidate) == wanted:
                break
        else:
            return False
    return True


def added_nodes(old: list[ast.stmt], new: list[ast.stmt]) -> list[ast.stmt]:
    """The statements of ``new`` that ``old`` lacks, descending into classes ``old`` also has: what a
    change added (meaningful when :func:`preserved` holds)."""
    old_dumps = {ast.dump(node) for node in old}
    old_classes = {node.name: node for node in old if isinstance(node, ast.ClassDef)}
    found: list[ast.stmt] = []
    for node in new:
        if isinstance(node, ast.ClassDef) and node.name in old_classes and header(node) == header(old_classes[node.name]):
            found += added_nodes(old_classes[node.name].body, node.body)
        elif ast.dump(node) not in old_dumps:
            found.append(node)
    return found
