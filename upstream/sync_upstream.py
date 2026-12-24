"""Compares this port with the Python SDK in openai/codex.

    uv run --no-project upstream/sync_upstream.py --check                  # the pinned commit, over the network
    uv run --no-project upstream/sync_upstream.py --check --ref main       # what has changed since
    uv run --no-project upstream/sync_upstream.py --check --source PATH    # an existing checkout
    uv run --no-project upstream/sync_upstream.py --write --source PATH    # accept a new snapshot

--check exits with 1 if the source differs from contract.json, if models.blood differs from what
generate_models.py makes of it, or if exports.json or tests.json don't account for everything in it.
It exits with 2 if git can't get the source.
"""

from __future__ import annotations

import argparse
import ast
import difflib
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import generate_models  # noqa: E402

ROOT = HERE.parent
REPOSITORY = "https://github.com/openai/codex.git"
CONTRACT = HERE / "contract.json"
FILE_GROUPS = {
    "package_and_docs": ("README.md", "pyproject.toml", "docs/*.md"),
    "source": ("src/openai_codex/**/*.py",),
    "tests": ("tests/*.py",),
}
# Public names of the Blood package that stand for nothing that Python exports.
BLOOD_ONLY = {
    "Approvals": "Python takes a function as the approval handler",
    "ServerRequest": "what `Approvals` answers",
    "decision": "an answer to an approval request",
    "ExternalContent": "a union in Python",
    "Launch": "what `Config.launch` finds out before the connection opens",
    "NotificationPayload": "a union in Python",
    "RetryOptions": "keyword arguments in Python",
    "Subscription": "what `AppServer` hands out for a turn",
    "TurnInput": "what `RunInput` turns into",
    "call": "any request of the protocol",
    "next_notification": "the low-level client's in Python",
}
STATUSES = {
    "ported": "a Blood test checks the same",
    "adapted": "a Blood test checks the SDK's part; the note says what differs",
    "script": "this script checks it",
    "opt-in": "needs the real Codex; runs with RUN_REAL_CODEX_TESTS=1",
    "none": "not ported; the note says why",
}


def command(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(args, cwd=cwd, text=True, stdout=subprocess.PIPE)
    if result.returncode != 0:
        print(f"could not compare: '{' '.join(args)}' failed", file=sys.stderr)
        raise SystemExit(2)
    return result.stdout.strip()


# Finding the source


def fetch(ref: str, destination: Path) -> tuple[Path, str]:
    command("git", "clone", "--quiet", "--filter=blob:none", "--no-checkout", "--depth=1", REPOSITORY, str(destination))
    command("git", "sparse-checkout", "set", "--cone", "sdk/python", cwd=destination)
    command("git", "fetch", "--quiet", "--depth=1", "origin", ref, cwd=destination)
    command("git", "checkout", "--quiet", "FETCH_HEAD", cwd=destination)
    return destination / "sdk/python", command("git", "rev-parse", "HEAD", cwd=destination)


def open_source(path: Path) -> tuple[Path, str]:
    sdk = path / "sdk/python" if (path / "sdk/python").is_dir() else path
    if not (sdk / "src/openai_codex").is_dir():
        raise SystemExit(f"{path} is neither an openai/codex checkout nor its sdk/python")
    return sdk, command("git", "rev-parse", "HEAD", cwd=sdk)


# Reading the source


def module(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def exported(path: Path) -> list[str]:
    for node in module(path).body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
                return list(ast.literal_eval(node.value))
    raise SystemExit(f"{path} has no __all__")


def signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
    returns = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return f"{prefix}def {node.name}({ast.unparse(node.args)}){returns}"


def public_classes(package: Path, exports: set[str]) -> dict[str, Any]:
    classes = {}
    for path in sorted(package.glob("*.py")):
        for node in module(path).body:
            if not isinstance(node, ast.ClassDef) or node.name not in exports:
                continue
            fields = {
                child.target.id: ast.unparse(child.annotation) + (f" = {ast.unparse(child.value)}" if child.value else "")
                for child in node.body
                if isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name) and not child.target.id.startswith("_")
            }
            methods = {
                child.name: signature(child)
                for child in node.body
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and not child.name.startswith("_")
            }
            members = {
                child.targets[0].id: child.value.value
                for child in node.body
                if any(getattr(base, "id", "") == "Enum" for base in node.bases)
                and isinstance(child, ast.Assign)
                and isinstance(child.targets[0], ast.Name)
                and isinstance(child.value, ast.Constant)
            }
            classes[node.name] = {"defined_in": path.name, "fields": fields, "members": members, "methods": methods}
    return classes


def request_methods(package: Path) -> list[str]:
    return sorted(
        {
            node.args[0].value
            for path in package.glob("*.py")
            for node in ast.walk(module(path))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"request", "notify"}
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        }
    )


def notification_models(path: Path) -> dict[str, str]:
    for node in module(path).body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "NOTIFICATION_MODELS":
            return {ast.literal_eval(key): value.id for key, value in zip(node.value.keys, node.value.values)}
    raise SystemExit(f"{path} has no NOTIFICATION_MODELS")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def group_sha256(sdk: Path, patterns: Iterable[str]) -> str:
    digest = hashlib.sha256()
    for path in sorted({p for pattern in patterns for p in sdk.glob(pattern) if p.is_file()}):
        digest.update(str(path.relative_to(sdk)).encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def tests(sdk: Path) -> dict[str, str]:
    """Each test, with a hash of its text, so that a changed test can be told from a moved one."""
    found = {}
    for path in sorted((sdk / "tests").glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                found[f"{path.name}::{node.name}"] = sha256("\n".join(text.splitlines()[start - 1 : node.end_lineno]).encode())[:16]
    return dict(sorted(found.items()))


def contract_of(sdk: Path, revision: str) -> dict[str, Any]:
    package = sdk / "src/openai_codex"
    root, types = exported(package / "__init__.py"), exported(package / "types.py")
    pyproject = (sdk / "pyproject.toml").read_text(encoding="utf-8")
    runtime = re.search(r'"openai-codex-cli-bin==([^"]+)"', pyproject)
    generated = package / "generated/v2_all.py"
    return {
        "upstream": {"repository": REPOSITORY, "revision": revision, "path": "sdk/python", "codex_cli": runtime[1] if runtime else None},
        "root_exports": root,
        "type_exports": types,
        "public_classes": public_classes(package, {*root, *types}),
        "rpc_methods": request_methods(package),
        "notification_models": notification_models(package / "generated/notification_registry.py"),
        "generated_protocol": {
            "classes": sum(isinstance(node, ast.ClassDef) for node in module(generated).body),
            "sha256": sha256(generated.read_bytes()),
        },
        "file_groups": {group: group_sha256(sdk, patterns) for group, patterns in FILE_GROUPS.items()},
        "tests": tests(sdk),
    }


def as_text(contract: dict[str, Any]) -> str:
    return json.dumps(contract, indent=2, sort_keys=True) + "\n"


# Checking the port


def blood_sources() -> dict[str, str]:
    return {path.name: path.read_text(encoding="utf-8") for path in sorted(ROOT.glob("*.blood")) if path.is_file()}


def declared(sources: dict[str, str]) -> set[str]:
    """What the package makes public, with the fields of its structs and the variants of its enums."""
    names = set()
    for file, text in sources.items():
        if file.endswith("_tests.blood"):
            continue
        for kind, name, head in re.findall(r"^pub (?:linear |shareable )*(fn|struct|enum|trait|service|layer|const) ([\w.#]+)(.*)$", text, re.M):
            names.add(name)
            if kind == "struct" and head.rstrip().endswith("}"):
                names |= {f"{name}.{field}" for field in re.findall(r"pub (\w+):", head)}
            elif kind in ("struct", "enum") and head.rstrip().endswith("{"):
                body = text[text.index(f"{kind} {name}{head}") :].split("\n}", 1)[0]
                for member, fields in re.findall(r"^    (?:@\S+\(.*?\) )?(?:pub )?(?!priv |pub )(\w+)(?: \{ (.*) \})?", body, re.M):
                    names |= {f"{name}.{member}", *(f"{name}.{member}.{field}" for field in re.findall(r"(\w+):", fields))}
    return names


def undocumented(sources: dict[str, str]) -> list[str]:
    return [
        f"{file}: {name} has no doc comment"
        for file, text in sources.items()
        if not file.endswith("_tests.blood") and file != "models.blood"
        for before, name in re.findall(r"^(.*)\n(?:@.*\n)*pub (?:linear |shareable )*(?:fn|struct|enum|trait|service|layer|const) ([\w.]+)", text, re.M)
        if not before.startswith("///")
    ]


def names_wanted(contract: dict[str, Any]) -> set[str]:
    wanted = {*contract["root_exports"], *(f"types.{name}" for name in contract["type_exports"])}
    for name, shape in contract["public_classes"].items():
        if name in contract["root_exports"]:
            wanted |= {f"{name}.{member}" for member in (*shape["methods"], *shape["fields"], *shape["members"])}
    for name in ("thread_start", "thread_resume", "thread_fork", "thread_list"):
        wanted |= {f"Codex.{name}({option})" for option in options_in(contract["public_classes"]["Codex"]["methods"][name])}
    wanted |= {f"Thread.turn({option})" for option in options_in(contract["public_classes"]["Thread"]["methods"]["turn"])}
    return wanted


def options_in(text: str) -> list[str]:
    function = ast.parse(f"{text}: ...").body[0]
    return [argument.arg for argument in function.args.kwonlyargs]


def problems_with_exports(contract: dict[str, Any]) -> list[str]:
    known = json.loads((HERE / "exports.json").read_text(encoding="utf-8"))
    sources = blood_sources()
    have, wanted = declared(sources), names_wanted(contract)
    problems = [f"exports.json doesn't mention {name}" for name in sorted(wanted - known.keys())]
    problems += [f"exports.json mentions {name}, which is gone" for name in sorted(known.keys() - wanted)]
    for name, entry in sorted(known.items()):
        if ("blood" in entry) == ("reason" in entry):
            problems.append(f"exports.json: {name} needs either a Blood name or a reason")
        elif "blood" in entry and entry["blood"] not in have:
            problems.append(f"exports.json: {name} is said to be {entry['blood']}, which isn't declared")
    problems += names_too_many(contract, known, sources)
    problems += [f"Thread.{word} should be a function of the package" for word in ("resume", "fork", "archive", "unarchive") if f"Thread.{word}" in have]
    return problems + undocumented(sources)


def names_too_many(contract: dict[str, Any], known: dict[str, Any], sources: dict[str, str]) -> list[str]:
    """Public names that nothing accounts for: a helper that should be `priv`, or an extra enum variant."""
    mapped = {entry["blood"] for entry in known.values() if "blood" in entry}
    owners = {name.split(".")[0] for name in mapped}
    ours = declared({file: text for file, text in sources.items() if file != "models.blood"})
    enums = {name for name, shape in contract["public_classes"].items() if shape["members"] and name in ours}
    extra = {name for name in ours if "." not in name} - owners - BLOOD_ONLY.keys()
    extra |= {name for name in ours - mapped if "." in name and name.split(".")[0] in enums}
    return [f"{name} is public, and nothing in exports.json or BLOOD_ONLY accounts for it" for name in sorted(extra)]


def problems_with_tests(contract: dict[str, Any]) -> list[str]:
    known = json.loads((HERE / "tests.json").read_text(encoding="utf-8"))
    written = {name for file, text in blood_sources().items() if file.endswith("_tests.blood") for name in re.findall(r'^test "(.*?)"', text, re.M)}
    problems = [f"tests.json doesn't mention {name}" for name in sorted(contract["tests"].keys() - known.keys())]
    problems += [f"tests.json mentions {name}, which is gone" for name in sorted(known.keys() - contract["tests"].keys())]
    for name, entry in sorted(known.items()):
        status, blood = entry["status"], entry.get("blood", [])
        if status not in STATUSES:
            problems.append(f"tests.json: {name} has the unknown status {status}")
        if (status in ("ported", "adapted", "opt-in")) != bool(blood):
            problems.append(f"tests.json: {name} is {status}, so it should {'name' if not blood else 'not name'} a Blood test")
        if status in ("adapted", "script", "none") and not entry.get("note"):
            problems.append(f"tests.json: {name} is {status} and needs a note")
        problems += [f"tests.json: {name} names the Blood test '{test}', which isn't there" for test in blood if test not in written]
    return problems


def summary_of_tests() -> str:
    known = json.loads((HERE / "tests.json").read_text(encoding="utf-8"))
    counts = {status: sum(entry["status"] == status for entry in known.values()) for status in STATUSES}
    return f"{len(known)} upstream tests: " + ", ".join(f"{count} {status}" for status, count in counts.items())


def check(sdk: Path, contract: dict[str, Any]) -> int:
    revision = contract["upstream"]["revision"]
    expected, actual = CONTRACT.read_text(encoding="utf-8"), as_text(contract)
    problems = []
    if expected != actual:
        diff = difflib.unified_diff(expected.splitlines(True), actual.splitlines(True), "upstream/contract.json", f"openai/codex@{revision}")
        print("".join(diff))
        problems.append("the source differs from contract.json")
    if generate_models.generate(sdk.parents[1]) != (ROOT / "models.blood").read_text(encoding="utf-8"):
        problems.append("models.blood differs from what generate_models.py makes of the source")
    problems += problems_with_exports(contract) + problems_with_tests(contract)
    for problem in problems:
        print(f"- {problem}")
    if problems:
        print(f"drift: {len(problems)} problems against openai/codex@{revision}")
        return 1
    print(f"ok: the port matches openai/codex@{revision}. {summary_of_tests()}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    place = parser.add_mutually_exclusive_group()
    place.add_argument("--ref", help="a branch, tag or commit of openai/codex; the pinned commit if left out")
    place.add_argument("--source", type=Path, help="a checkout of openai/codex, or its sdk/python")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--write", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="codex-sdk-upstream-") as temporary:
        if args.source is not None:
            sdk, revision = open_source(args.source.resolve())
        else:
            pinned = json.loads(CONTRACT.read_text(encoding="utf-8"))["upstream"]["revision"] if CONTRACT.exists() else "main"
            sdk, revision = fetch(args.ref or pinned, Path(temporary) / "codex")
        contract = contract_of(sdk, revision)
        if args.check:
            return check(sdk, contract)
        CONTRACT.write_text(as_text(contract), encoding="utf-8")
        print(f"wrote {CONTRACT.relative_to(ROOT)} for openai/codex@{revision}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
