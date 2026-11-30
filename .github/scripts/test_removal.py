"""Compare static unittest identities from Git objects. Never import either tree."""

import argparse
import ast
import json
import subprocess
import sys
from datetime import datetime
from functools import cache, lru_cache


LABEL = "tests-removed-ok"
CASE_BASES = {"unittest.TestCase", "unittest.case.TestCase", "unittest.IsolatedAsyncioTestCase",
              "unittest.async_case.IsolatedAsyncioTestCase"}


class InventoryError(ValueError):
    """A fixed, safe-to-report inventory refusal."""


def git(*args):
    return subprocess.check_output(["git", *args])


@lru_cache(maxsize=512)
def declarations(module, entry):
    mode, kind, oid, size = entry.split()
    if mode not in {b"100644", b"100755"} or kind != b"blob" or int(size) > 2_000_000:
        raise InventoryError("not a bounded regular test source")
    aliases, classes = {}, {}
    for node in ast.parse(git("cat-file", "blob", oid)).body:
        if isinstance(node, ast.Import):
            for item in node.names:
                first = item.name.split(".")[0]
                aliases[item.asname or first] = item.name if item.asname else first
        elif isinstance(node, ast.ImportFrom):
            prefix = node.module or ""
            if node.level:
                prefix = ".".join([*module.split(".")[:-node.level], *filter(None, [prefix])])
            for item in node.names:
                aliases[item.asname or item.name] = f"{prefix}.{item.name}"
        elif isinstance(node, ast.ClassDef):
            bases = []
            for base in node.bases:
                if isinstance(base, (ast.Name, ast.Attribute)):
                    first, dot, rest = ast.unparse(base).partition(".")
                    bases.append(aliases.get(first, f"{module}.{first}") + dot + rest)
            methods = [m.name for m in node.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                       and m.name.startswith("test")]
            if node.name in classes or len(set(methods)) != len(methods):
                raise InventoryError("duplicate class or test declaration")
            classes[node.name] = bases, set(methods)
    return classes


def inventory(commit):
    files = {}
    for entry in git("ls-tree", "-r", "-l", "-z", commit, "--", "tests").split(b"\0")[:-1]:
        meta, path = entry.split(b"\t", 1)
        if path.endswith(b".py"):
            parts = path[:-3].decode("utf-8", "surrogateescape").split("/")
            if all(part.isidentifier() for part in parts):
                files[".".join(parts)] = meta

    @cache
    def resolve(name):
        if name in CASE_BASES:
            return True, set()
        mod, _, cls = name.rpartition(".")
        if mod not in files and f"tests.{mod}" in files:
            mod = f"tests.{mod}"  # bare imports from unittest's discovery root
        if mod not in files or cls not in declarations(mod, files[mod]):
            return False, set()
        bases, own = declarations(mod, files[mod])[cls]
        is_case, methods = False, own.copy()
        for base in bases:
            ancestor_case, inherited = resolve(base)
            is_case |= ancestor_case
            methods.update(inherited)
        return is_case, methods

    ids = set()
    for module, entry in files.items():
        if module.count(".") != 1 or not module.startswith("tests.test_"):
            continue
        for cls in declarations(module, entry):
            is_case, methods = resolve(f"{module}.{cls}")
            if is_case:
                ids.update(f"{module.removeprefix('tests.')}.{cls}.{m}" for m in methods)
    return ids


def api(*args):
    return json.loads(subprocess.check_output(["gh", "api", *args]))


def fresh_approval(repo, number, head):
    """Use server-recorded ref activity, never a commit's author/committer clock."""
    pr = api(f"repos/{repo}/pulls/{number}")
    if pr["head"]["sha"] != head or not any(label["name"] == LABEL for label in pr["labels"]):
        return False
    pages = api(f"repos/{repo}/issues/{number}/events?per_page=100", "--paginate", "--slurp")
    changes = [(datetime.fromisoformat(e["created_at"]), e["event"] == "unlabeled") for page in pages for e in page
               if e["event"] in {"labeled", "unlabeled"} and e["label"]["name"] == LABEL]
    if not changes:
        return False
    # If two changes share the latest second, an unlabel cannot prove approval.
    applied, revoked = max(changes)
    if revoked:
        return False
    ref = "refs/heads/" + pr["head"]["ref"]
    activity = api(f"repos/{pr['head']['repo']['full_name']}/activity", "--method", "GET",
                   "-f", f"ref={ref}", "-f", "direction=desc", "-F", "per_page=1")
    return bool(activity and activity[0]["ref"] == ref and activity[0]["after"] == head
                and applied > datetime.fromisoformat(activity[0]["timestamp"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("merge")
    parser.add_argument("head")
    parser.add_argument("--repo")
    parser.add_argument("--pr", type=int)
    args = parser.parse_args()
    parents = git("rev-list", "--parents", "-1", args.merge, "--").decode().split()
    if len(parents) != 3 or parents[2] != args.head:
        sys.exit("comparison refused: merge second parent is not the event head")
    merge, base, _ = parents
    try:
        removed = inventory(base) - inventory(merge)
    except InventoryError as error:
        sys.exit(str(error))
    except (SyntaxError, ValueError, RecursionError) as error:
        # Parser messages can include candidate source. Report the category only.
        sys.exit("cannot read static test identities: " + type(error).__name__)
    if not removed:
        return 0
    print(json.dumps({"removed": sorted(removed)}, ensure_ascii=True))
    if args.repo and args.pr and fresh_approval(args.repo, args.pr, args.head):
        return 0
    sys.exit(f"Removal requires {LABEL} applied after the latest push to this head.")


if __name__ == "__main__":
    sys.exit(main())
