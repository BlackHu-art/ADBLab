"""静态检查服务依赖、外部进程入口与主程序命令文档。"""

import ast
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _imports(node, package):
    if isinstance(node, ast.Import):
        for entry in node.names:
            yield entry.name, entry.asname or entry.name
    if isinstance(node, ast.ImportFrom):
        module = resolve_name("." * node.level + (node.module or ""), package)
        for entry in node.names:
            yield f"{module}.{entry.name}", entry.asname or entry.name


def test_runtime_layer_dependencies_and_process_entrypoints():
    """业务层不能反向依赖页面，设备服务不能依赖镜像功能；进程须由执行层启动。"""
    violations = []
    launchers = {"Popen", "run", "call", "check_call", "check_output", "getoutput",
                 "getstatusoutput"}
    for layer in ("services", "controllers", "models", "gui"):
        for path in (ROOT / layer).rglob("*.py"):
            rel = path.relative_to(ROOT)
            if "generated" in rel.parts:
                continue
            package = ".".join(rel.parent.parts)
            tree = ast.parse(path.read_text(encoding="utf-8"))
            subprocess_aliases = set()
            for node in ast.walk(tree):
                for module, alias in _imports(node, package):
                    if layer == "services" and module.split(".")[0] in {
                        "gui", "PySide6", "qfluentwidgets", "controllers", "models",
                    }:
                        violations.append((rel, node.lineno, module))
                    if (rel.parts[:2] == ("services", "devices")
                            and module.split(".")[:2] == ["services", "remote"]):
                        violations.append((rel, node.lineno, module))
                    if module == "subprocess":
                        subprocess_aliases.add(alias)
                    if module.startswith("subprocess.") and module.split(".")[-1] in launchers:
                        violations.append((rel, node.lineno, module))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                owner = node.func.value
                if (isinstance(owner, ast.Name) and owner.id in subprocess_aliases
                        and node.func.attr in launchers):
                    violations.append((rel, node.lineno, node.func.attr))
    assert not violations, violations


def test_cli_dispatch_modes_are_documented():
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    dispatch = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                    and node.name == "_dispatch_cli")
    modes = {node.value for node in ast.walk(dispatch) if isinstance(node, ast.Constant)
             and isinstance(node.value, str) and node.value.startswith("--")}
    guide = (ROOT / "docs/project-knowledge/DEPENDENCY_MAP.md").read_text(encoding="utf-8")
    assert modes
    assert not {mode for mode in modes if mode not in guide}


def test_ios_transport_compatibility_exports_use_same_implementation():
    from services.devices import ios_usbmux
    from services.remote.ios_native import usbmux

    assert usbmux is ios_usbmux
