"""Read-only Qt architecture checks; AST parse only, never import application code."""
from __future__ import annotations

import argparse
import ast
import re
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 private runtime
    tomllib = None
from pathlib import Path

MAPS = ("README.md", "SYSTEM-MAP.md", "MODULE-MAP.md", "DEPENDENCY-MAP.md",
        "DATA-FLOW.md", "BUILD-TEST-MAP.md", "AUDIT-WORKFLOW.md", "VALIDATION.md")
ROOTS = ("backend", "streamnexa_ui", "tests", "build", "devtools")


def validate(root: Path) -> list[str]:
    root = root.resolve()
    context = root / "docs/ai-context"
    errors = []

    def require(condition, message):
        if not condition:
            errors.append(message)

    def read(relative):
        return (root / relative).read_text(encoding="utf-8-sig")

    documents = {name: read(f"docs/ai-context/{name}") for name in MAPS}
    documents["AGENTS.md"] = read("AGENTS.md")
    path_count = 0
    for name, content in documents.items():
        base = root if name == "AGENTS.md" else context
        for link in re.findall(r"\[[^\]]*\]\(([^)]+)\)", content):
            if "://" in link or link.startswith("#"):
                continue
            target = (base / link.split("#", 1)[0]).resolve()
            require(target.is_relative_to(root) and target.exists(), f"{name}: broken local link {link}")
        for token in re.findall(r"`([^`\n]+)`", content):
            token = token.split(":", 1)[0]
            if not re.fullmatch(r"[\w./-]+\.(?:py|ps1|wxs|md|toml|bat|vbs|txt)", token):
                continue
            candidates = [root / token] if "/" in token else [base / token, context / token, root / token,
                         *(root / folder / token for folder in ROOTS), root / "backend/tests" / token]
            require(any(path.is_file() for path in candidates), f"{name}: missing source/document path {token}")
            path_count += 1

    # Use bounded live roots so pre-refresh validation can inspect added files
    # and a topology migration can validate before accepting its new manifest.
    trees = {}
    paths = list(root.glob("*.py"))
    for source_root in ROOTS:
        paths.extend(path for path in (root / source_root).rglob("*.py")
                     if not any(part == "__pycache__" or part.endswith(".egg-info") for part in path.parts))
    for path in paths:
        relative = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=relative)
        trees[relative] = tree
        production_backend = relative.startswith("backend/") and not relative.startswith("backend/tests/")
        production_ui = relative.startswith("streamnexa_ui/")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [node.module or ""]
            else:
                continue
            for module in modules:
                require(not production_backend or not module.startswith(("streamnexa_ui", "PySide", "tkinter")), f"Backend imports UI: {relative} -> {module}")
                require(not production_ui or not module.startswith("backend"), f"UI imports business layer: {relative} -> {module}")
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level:
                    parts = relative.removesuffix(".py").split("/")[:-node.level]
                    target = root.joinpath(*parts, *module.split("."))
                elif module.startswith(tuple(name + "." for name in ROOTS)):
                    target = root.joinpath(*module.split("."))
                else:
                    continue
                require(target.with_suffix(".py").is_file() or (target / "__init__.py").is_file(), f"Unresolved internal import: {relative} -> {module}")

    def assignment(relative, name):
        for node in trees[relative].body:
            if isinstance(node, ast.Assign) and any(isinstance(item, ast.Name) and item.id == name for item in node.targets):
                return ast.literal_eval(node.value)
        raise ValueError(f"Cannot extract {relative}:{name}; inspect source contract")

    engine = next(node for node in trees["backend/engine.py"].body if isinstance(node, ast.ClassDef) and node.name == "StreamingEngine")
    execute = next(node for node in engine.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "execute")
    commands = {node.comparators[0].value for node in ast.walk(execute)
                if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == "command"
                and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq)
                and isinstance(node.comparators[0], ast.Constant) and isinstance(node.comparators[0].value, str)}
    allowed = set(assignment("streamnexa_ui/bridge.py", "UI_COMMANDS"))
    require(bool(commands) and commands == allowed, f"Engine/Qt command mismatch: {sorted(commands ^ allowed)}")
    require("shutdown-engine" not in allowed and '"shutdown-engine"' in read("backend/daemon.py"), "Daemon shutdown boundary changed")
    flow = documents["DATA-FLOW.md"]
    table = flow.split("## Command map", 1)[1].split("## Event map", 1)[0]
    documented = set(re.findall(r"`([a-z][a-z-]*)`", table)) - {"shutdown-engine"}
    require(commands == documented, f"Documented commands differ: {sorted(commands ^ documented)}")
    protocol = assignment("backend/daemon.py", "ENGINE_PROTOCOL_VERSION")
    require(protocol == assignment("streamnexa_ui/client.py", "ENGINE_PROTOCOL_VERSION"), "Protocol mismatch")
    require(f"Current protocol version is `{protocol}`" in flow, "Documented protocol mismatch")
    require(set(assignment("streamnexa_ui/client.py", "REQUIRED_CAPABILITIES")) <= set(assignment("backend/daemon.py", "ENGINE_CAPABILITIES")), "Qt requires unsupported capability")
    for relative in ("streamnexa_ui/app.py", "streamnexa_ui/dialogs.py"):
        for node in ast.walk(trees[relative]):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "request" and node.args:
                if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    require(node.args[0].value in allowed, f"Unknown literal UI request: {relative}:{node.args[0].value}")

    pyproject = read("pyproject.toml")
    if tomllib is not None:
        version = tomllib.loads(pyproject)["project"]["version"]
    else:
        version = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.M)[1]
    require(f"**{version}**" in documents["README.md"], "README version mismatch")
    require("PySide2==5.15.2.1" in read("requirements-ui.txt"), "Legacy Qt requirement changed; re-audit compatibility")
    for retired in ("package.json", "package-lock.json", "src", "electron", "node_modules", "dist-electron", "streamnexa_tk"):
        require(not (root / retired).exists(), f"Retired frontend remains in active checkout: {retired}")
    for entry in ("manage.py", "dev.py", "run.bat", "build/build_ui.py", "build/build_engine.py", "build/build_msi.py", "build/test_artifact.py", "devtools/background.py", "docs/ai-context/check_map.py"):
        require((root / entry).is_file(), f"Missing build/launch entry: {entry}")
    for parent in (root, *(root / name for name in ROOTS), context):
        for pattern in ("*.ps1", "*.vbs"):
            require(not list(parent.glob(pattern)), f"Retired scripting language remains: {parent.relative_to(root)} {pattern}")
    require({p.name for p in root.glob("*.bat")} == {"run.bat"}, "Only the requested thin run.bat entry may remain")
    for relative, tree in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
                name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
                if name in {"run", "Popen", "hidden_run", "check_call", "check_output"}:
                    literals = {str(n.value).lower() for arg in node.args for n in ast.walk(arg) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
                    require(not literals & {"powershell.exe", "wscript.exe", "cscript.exe"}, f"Non-Python script host invocation: {relative}")
    if not errors:
        print(f"ARCHITECTURE_VALIDATION_GREEN paths={path_count} pythonFiles={len(trees)} commands={len(commands)} protocol={protocol} ui=Qt5")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    args = parser.parse_args()
    try:
        errors = validate(args.root)
    except (OSError, ValueError, KeyError, IndexError, StopIteration, SyntaxError) as exc:
        print(f"ARCHITECTURE_VALIDATION_FAILED: {type(exc).__name__}: {exc}")
        return 1
    if errors:
        print("ARCHITECTURE_VALIDATION_FAILED")
        for error in errors:
            print(error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
