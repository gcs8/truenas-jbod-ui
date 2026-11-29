"""Prove existing test declarations survived, without importing either tree."""

import argparse
import ast
import json
import subprocess
import sys


FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)


def git(*args):
    return subprocess.check_output(["git", *args])


def plain_test(node):
    """Adding a plain method binds a name but runs no decorator/default expression."""
    return (isinstance(node, FUNCTION) and node.name.startswith("test") and not node.decorator_list
            and not getattr(node, "type_params", []) and ast.unparse(node.args) == "self"
            and (node.returns is None or ast.unparse(node.returns) == "None"))


def simple_case(node):
    return (isinstance(node, ast.ClassDef) and not node.decorator_list and not node.keywords
            and not getattr(node, "type_params", []) and len(node.bases) == 1
            and ast.unparse(node.bases[0]) in {"unittest.TestCase", "unittest.IsolatedAsyncioTestCase"}
            and all(plain_test(method) for method in node.body))


def compare_sources(old, new):
    """Preserve class bases, bindings and hooks, including ones we cannot resolve.

    A changed mixin, class header or module-level statement can remove inherited
    or generated identities elsewhere. Do not guess what executing it would do.
    """
    before, after = ast.parse(old), ast.parse(new)
    if not old and after.body and ast.dump(after.body[0]) == ast.dump(ast.parse("import unittest").body[0]):
        if all(simple_case(node) for node in after.body[1:]):
            return []
    old_names = {n.id for n in ast.walk(before) if isinstance(n, ast.Name)}
    old_names.update(n.name for n in before.body if isinstance(n, (ast.ClassDef, *FUNCTION)))
    old_names.update(n.asname or n.name.split(".")[0] for n in ast.walk(before) if isinstance(n, ast.alias))
    declared = []
    for tree in (before, after):
        methods = set()
        classes = set()
        for cls in list(tree.body):
            if not isinstance(cls, ast.ClassDef):
                continue
            if cls.name in classes:
                return ["ambiguous duplicate class declaration"]
            classes.add(cls.name)
            for method in list(cls.body):
                if isinstance(method, FUNCTION) and method.name.startswith("test"):
                    key = f"{cls.name}.{method.name}"
                    if key in methods:
                        return ["ambiguous duplicate test declaration"]
                    methods.add(key)
                    method.body = [ast.Pass()]
                    if tree is after and key not in declared[0] and plain_test(method):
                        cls.body.remove(method)
            if tree is after and cls.name not in old_names and simple_case(cls):
                tree.body.remove(cls)
        declared.append(methods)
    problems = sorted(declared[0] - declared[1])
    if ast.dump(before) != ast.dump(after):
        problems.append("discovery structure changed; identities need review")
    return problems


def sources(commit):
    files = {}
    for entry in git("ls-tree", "-r", "-l", "-z", commit, "--", "tests").split(b"\0")[:-1]:
        meta, path = entry.split(b"\t", 1)
        if path.endswith(b".py"):
            files[path] = meta.split()
    return files


def source(entry):
    if entry is None:
        return b""
    mode, kind, oid, size = entry
    if kind != b"blob" or mode not in {b"100644", b"100755"} or int(size) > 2_000_000:
        raise ValueError("not a bounded regular test source")
    return git("cat-file", "blob", oid)


def dynamic_discovery(node):
    # An unchanged generator may depend on changed data outside the test tree.
    # Inspect definitions and import-time expressions, not strings or test bodies.
    if isinstance(node, FUNCTION):
        return node.name == "load_tests" or any(dynamic_discovery(d) for d in node.decorator_list)
    if isinstance(node, ast.Name) and node.id == "load_tests":
        return True
    if isinstance(node, ast.ClassDef) and node.keywords:
        return True
    if isinstance(node, ast.Call):
        name = ast.unparse(node.func).split(".")[-1]
        if (name in {"setattr", "delattr", "exec", "eval", "parameterized", "expand"}
                or (name == "type" and len(node.args) >= 3)):
            return True
    return any(dynamic_discovery(child) for child in ast.iter_child_nodes(node))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("merge")
    parser.add_argument("head")
    parser.add_argument("--approved", action="store_true")
    args = parser.parse_args()
    parents = git("rev-list", "--parents", "-1", args.merge, "--").decode().split()
    if len(parents) != 3 or parents[2] != args.head:
        sys.exit("comparison refused: merge second parent is not the event head")
    merge, base, _ = parents
    before, after = sources(base), sources(merge)
    needs_review = False
    for raw_path in sorted(before.keys() | after.keys()):
        path = raw_path.decode("utf-8", "surrogateescape")
        try:
            new = source(after.get(raw_path))
            problems = []
            if before.get(raw_path) != after.get(raw_path):
                problems = compare_sources(source(before.get(raw_path)), new)
            if dynamic_discovery(ast.parse(new)):
                problems.append("dynamic test discovery; identities need review")
        except (SyntaxError, ValueError, RecursionError):
            problems = ["cannot statically determine test identities"]
        if problems:
            needs_review = True
            print(json.dumps({"file": str(path), "needs_review": problems}, ensure_ascii=True))
    if needs_review:
        print("Maintainer label tests-removed-ok:", "present" if args.approved else "required")
    return int(needs_review and not args.approved)


if __name__ == "__main__":
    sys.exit(main())
