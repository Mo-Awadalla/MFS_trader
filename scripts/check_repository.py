"""Check reviewable changes against a trusted Git base without printing source lines."""
from __future__ import annotations

import argparse
import ast
import re
from pathlib import Path, PurePosixPath

from scripts.inspect_release import PACKAGES, git, is_env, secret_classes

ARCHIVE = re.compile(r"^experiments/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/")
PRIVATE_SUFFIXES = {".sqlite", ".sqlite3", ".db", ".parquet", ".pem", ".bundle", ".pkl"}


def public_api(tree: ast.Module) -> dict[str, set[str]]:
    missing = {}
    owners = [("", tree.body)] + [
        (n.name + ".", n.body) for n in tree.body if isinstance(n, ast.ClassDef) and not n.name.startswith("_")
    ]
    for prefix, body in owners:
        for node in body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name.startswith("_"):
                continue
            args = node.args
            params = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
            gaps = {p.arg for p in params if p and p.arg not in {"self", "cls"} and p.annotation is None}
            if node.returns is None:
                gaps.add("return")
            missing[prefix + node.name] = gaps
    return missing


def violations(name: str, previous: bytes | None, current: bytes | None) -> list[str]:
    path = PurePosixPath(name)
    if ARCHIVE.match(name) and previous is not None and previous != current:
        return ["committed experiment evidence is immutable"]
    if current is None:
        return []
    if ((is_env(name) and path.name != '.env.example') or path.suffix in PRIVATE_SUFFIXES
            or path.parts[0] in {'runs', '.audit', 'graphify-out'} or name.startswith('data/parquet/')):
        return ["private or generated file"]
    issues = sorted(set(secret_classes(current)) - {'apca_header_reference'})
    if path.suffix != '.py':
        return issues
    tree = ast.parse(current)
    if path.parts[0] in PACKAGES:
        old = public_api(ast.parse(previous or b''))
        for function, missing in public_api(tree).items():
            for field in sorted(missing - old.get(function, set())):
                issues.append(f"{function}: untyped public {field}")
    for node in ast.walk(tree):
        if name == 'experiments/artifacts.py' and isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom):
                modules = [node.module or ''] if node.module != 'experiments' else [a.name for a in node.names]
            else:
                modules = [a.name for a in node.names]
            if any(m.split('.')[-1] in {'registry', 'storage', 'sqlite3'} for m in modules):
                issues.append(f"line {node.lineno}: artifact storage may not resolve identity or runtime state")
        if path.parts[0] == 'tests' and isinstance(node, ast.Call) and node.args:
            if ast.unparse(node.func).split('.')[-1] in {'patch', 'setattr'}:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and arg.value in {'sqlite3.connect', 'sqlite3.Connection'}:
                    issues.append(f"line {node.lineno}: use a temporary real SQLite database")
    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    base = git(root, 'rev-parse', '--verify', '--end-of-options', f'{args.base}^{{commit}}').decode().strip()
    paths = git(root, 'diff', '--no-renames', '--name-only', '-z', base, 'HEAD').decode().split('\0')
    old_paths = set(git(root, 'ls-tree', '-rz', '--name-only', base).decode().split('\0'))
    new_paths = set(git(root, 'ls-tree', '-rz', '--name-only', 'HEAD').decode().split('\0'))
    errors = 0
    for name in filter(None, paths):
        old = git(root, 'show', f'{base}:{name}') if name in old_paths else None
        new = git(root, 'show', f'HEAD:{name}') if name in new_paths else None
        for issue in violations(name, old, new):
            print(f'{name}: {issue}')
            errors += 1
    return int(errors > 0)


if __name__ == '__main__':
    raise SystemExit(main())
