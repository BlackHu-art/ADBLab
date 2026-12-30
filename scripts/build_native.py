"""用当前解释器构建、预检、安装和复核 ADBLab 的本地 Rust 扩展。"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parents[1]
CRATE = Path("native/crates/adblab-python")
BACKEND = Path("core/native_backend.py")
RUST = "1.91.1"


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sources(root: Path):
    """仅复制原生工作区的构建输入，排除本地 target、缓存与编辑器文件。"""
    yield Path("native/Cargo.lock")
    yield Path("native/Cargo.toml")
    for crate in ("adblab-core", "adblab-python"):
        base = Path("native/crates") / crate
        yield base / "Cargo.toml"
        if (root / base / "build.rs").is_file():
            yield base / "build.rs"
        for path in sorted((root / base / "src").rglob("*.rs")):
            yield path.relative_to(root)
    yield CRATE / "pyproject.toml"
    yield CRATE / "THIRD_PARTY_LICENSES.txt"


def snapshot(directory: Path) -> None:
    for name in [*sources(ROOT), BACKEND]:
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)


def rust_target() -> str:
    machine = platform.machine().lower()
    arch = {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)
    hosts = {"darwin": "apple-darwin", "win32": "pc-windows-msvc", "linux": "unknown-linux-gnu"}
    if (sys.platform not in hosts or arch not in ("aarch64", "x86_64")
            or sys.maxsize <= 2**32 or sys.implementation.name != "cpython"
            or sysconfig.get_config_var("Py_GIL_DISABLED")):
        raise ValueError("需要支持 abi3 的 64 位 CPython 和匹配架构的本机工具链")
    return f"{arch}-{hosts[sys.platform]}"


def identity(root: Path) -> dict:
    """构建身份仅依赖快照及目标。验证已安装版本无需 Git、Cargo 或 maturin。"""
    tree = ast.parse((root / BACKEND).read_bytes())
    versions = [
        ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "API_VERSION" for t in node.targets)
    ]
    if len(versions) != 1 or type(versions[0]) is not int:
        raise ValueError("core/native_backend.py 缺少唯一的 API_VERSION 整数常量")
    inputs = {p.as_posix(): sha256(root / p) for p in sources(root)}
    project = tomllib.loads((root / CRATE / "pyproject.toml").read_text(encoding="utf-8"))
    requirement, = project["build-system"]["requires"]
    if not requirement.startswith("maturin=="):
        raise ValueError("pyproject.toml 必须锁定 maturin 版本")
    data = {
        "api": versions[0], "target": rust_target(), "abi": "cp311-abi3",
        "rust": RUST, "maturin": requirement.removeprefix("maturin=="),
        "lock_sha256": inputs["native/Cargo.lock"], "sources": inputs,
    }
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return {**data, "build_id": digest}


def maturin_command() -> str:
    """PyCharm 直接调用虚拟环境解释器时，PATH 可能没有相应的脚本目录。"""
    name = "maturin.exe" if sys.platform == "win32" else "maturin"
    path = Path(sysconfig.get_path("scripts")) / name
    return str(path) if path.is_file() else "maturin"


def check_tools(info: dict, scratch: Path) -> tuple[Path, dict[str, str]]:
    """rustup 可按目录选择工具链，探测与实际编译必须共用快照目录和环境。"""
    source = scratch / "source"
    snapshot(source)
    if identity(source) != info:
        raise ValueError("创建快照期间源码变化，请重试")
    cwd = source / CRATE
    env = {**os.environ, "PYO3_PYTHON": sys.executable,
           "ADBLAB_NATIVE_BUILD_ID": info["build_id"]}

    def version(*cmd: str) -> str:
        return subprocess.check_output(cmd, cwd=cwd, env=env, text=True, timeout=15)

    try:
        compiler = version("rustc", "-vV").splitlines()
        cargo = version("cargo", "-V").split()
        maturin = version(maturin_command(), "-V").strip()
        if (f"host: {info['target']}" in compiler and f"release: {RUST}" in compiler
                and cargo[:2] == ["cargo", RUST] and maturin == f"maturin {info['maturin']}"):
            return cwd, env
    except (OSError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
    raise ValueError(
        f"请选用 Rust {RUST}-{info['target']}，并将 maturin 加入 PATH。"
        f"可在当前构建环境运行 python -m pip install maturin=={info['maturin']}"
    )


def git_state() -> dict:
    def git(*args: str) -> bytes:
        return subprocess.check_output(
            ["git", *args], cwd=ROOT, stderr=subprocess.DEVNULL, timeout=15,
        )

    try:
        return {"commit": git("rev-parse", "HEAD").decode().strip(),
                "dirty": bool(git("status", "--porcelain"))}
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "dirty": None}


def pip_install(wheel: Path, target: Path | None = None) -> None:
    options = ["--target", str(target), "--ignore-installed"] if target else ["--force-reinstall"]
    subprocess.run(
        [sys.executable, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
         "install", "--no-index", "--no-deps", "--no-cache-dir", "--no-compile", "--no-user",
         *options, str(wheel)],
        check=True, timeout=120, env={**os.environ, "PIP_CONFIG_FILE": os.devnull},
    )


def _probe(site: Path, expected: str, wheel: Path | None) -> None:
    """仅在独立子进程执行，隔离其他环境的扩展和项目目录内的同名模块。"""
    from importlib import import_module
    from importlib.machinery import EXTENSION_SUFFIXES

    import check_build_artifacts as checks

    site = site.resolve()
    package = site / "_adblab_native"
    init = package / "__init__.py"
    binaries = [p for ext in EXTENSION_SUFFIXES
                if (p := package / ("_adblab_native" + ext)).is_file()]
    if not init.is_file() or not binaries:
        raise SystemExit("当前解释器缺少原生扩展，请运行 --build --install --verify")
    if init.resolve() != init or any(p.resolve() != p for p in binaries):
        raise SystemExit("扩展真实路径与指定解释器不符")
    # 先定位本仓库的轻量加载器，避免同名第三方 core 包替换自检实现。
    sys.path.insert(0, str(ROOT))
    import_module("core.native_backend")
    sys.path.insert(0, str(site))
    try:
        if wheel:
            checks.check_native(wheel, module_root=site)
        else:
            checks.check_native_runtime(module_root=site)
    except checks.CheckError as error:
        raise SystemExit(str(error)) from error
    native = sys.modules.get("_adblab_native._adblab_native")
    if not native or not native.__file__ or Path(native.__file__).resolve() not in binaries:
        raise SystemExit("扩展加载位置与指定解释器不符")
    if getattr(native, "BUILD_ID", None) != expected:
        raise SystemExit("Rust BUILD_ID 与当前源码不符，请运行 --build --install --verify")
    if not wheel:
        print(json.dumps({"module_sha256": sha256(Path(native.__file__))}))


def probe(site: Path, info: dict, wheel: Path | None = None) -> dict:
    # -S 不加载 site 和 .pth。由父进程传入虚拟环境的 platlib，避免 Python 3.11 退回系统路径。
    output = subprocess.check_output(
        [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c",
         "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
         "from build_native import _probe; "
         "_probe(Path(sys.argv[2]),sys.argv[3],Path(sys.argv[4]) if sys.argv[4] else None)",
         str(ROOT / "scripts"), str(site), info["build_id"], str(wheel or "")],
        timeout=60, env={**os.environ, "ADBLAB_NATIVE_BACKEND": "rust"},
    )
    return json.loads(output)


def preflight(wheel: Path, info: dict, scratch: Path) -> dict:
    site = scratch / "site"
    pip_install(wheel, site)
    return probe(site, info, wheel)


def build(out: Path, info: dict, scratch: Path) -> Path:
    cwd, env = check_tools(info, scratch)
    revision = git_state()
    wheels = scratch / "wheels"
    subprocess.run(
        [maturin_command(), "build", "--release", "--locked", "--target", info["target"],
         "--interpreter", sys.executable, "--out", str(wheels)],
        cwd=cwd, check=True, timeout=1200, env=env,
    )
    results = list(wheels.glob("adblab_native-*.whl"))
    if len(results) != 1 or len(list(wheels.glob("*.whl"))) != 1:
        raise ValueError("当前构建未产生唯一的 adblab_native wheel")
    result = results[0]
    report = preflight(result, info, scratch)
    if identity(ROOT) != info:
        raise ValueError("编译期间源码变化，请重新构建")
    out.mkdir(parents=True, exist_ok=True)
    # 保留此前通过自检的 wheel 和清单，即使本次文件名相同也不覆盖。
    directory = Path(tempfile.mkdtemp(prefix=info["build_id"][:12] + "-", dir=out))
    wheel = directory / result.name
    shutil.copyfile(result, wheel)
    wheel.with_suffix(".whl.json").write_text(
        json.dumps({**report, **info, "git": revision}, indent=2) + "\n", encoding="utf-8",
    )
    print(f"wheel: {wheel}", flush=True)
    return wheel


def validated_copy(path: Path, info: dict, scratch: Path) -> tuple[Path, dict]:
    """仅使用本地可信构建目录内的制品。摘要用于检测混用或损坏，不是数字签名。"""
    if not path.match("adblab_native-*.whl"):
        raise ValueError("请选择 adblab_native 的本地 wheel")
    manifest = json.loads(path.with_suffix(".whl.json").read_bytes())
    wheel = scratch / path.name
    shutil.copyfile(path, wheel)
    expected = {**info, "wheel": path.name, "wheel_sha256": sha256(wheel)}
    if not isinstance(manifest, dict) or any(manifest.get(k) != v for k, v in expected.items()):
        raise ValueError("wheel 或清单与当前源码、架构或 API 不符，请重新构建")
    return wheel, manifest


def ensure_install_target(site: Path) -> None:
    """只向当前虚拟环境或工作流选定的 setup-python 解释器安装。"""
    prefix = Path(sys.prefix).resolve()
    location = os.environ.get("pythonLocation")
    ci = (os.environ.get("GITHUB_ACTIONS") == "true" and location
          and Path(location).resolve() == prefix)
    if (prefix == Path(sys.base_prefix).resolve() and not ci) or not site.is_relative_to(prefix):
        raise ValueError("请用项目虚拟环境的 Python 执行 --install，避免改动系统或用户目录")


def ensure_not_in_use(site: Path) -> None:
    if sys.platform == "win32":
        for path in (site / "_adblab_native").glob("*.pyd"):
            try:
                with path.open("r+b"):
                    pass
            except OSError as error:
                raise ValueError("请关闭正在使用 Rust 扩展的应用和 Python 进程后重试") from error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="检查解释器和编译工具链")
    parser.add_argument("--build", action="store_true", help="从当前源码快照构建并预检 wheel")
    parser.add_argument("--out", type=Path, help="保留每次构建的目录，默认 build/native")
    parser.add_argument("--install", action="store_true", help="将已预检的 wheel 安装到当前解释器")
    parser.add_argument("--wheel", type=Path, help="可信本地 wheel，须附同名 .whl.json 清单")
    parser.add_argument("--verify", action="store_true", help="独立进程复核已安装扩展，无需 Rust")
    args = parser.parse_args(argv)
    if not (args.check or args.build or args.install or args.verify):
        parser.error("请指定 --check、--build、--install 或 --verify")
    if args.install and not (args.build or args.wheel):
        parser.error("--install 需要 --build 或 --wheel")
    if args.wheel and (args.build or not (args.install or args.verify)):
        parser.error("--wheel 仅用于单独安装或验证指定制品")
    if args.out and not args.build:
        parser.error("--out 需要 --build")
    try:
        mode = os.environ.get("ADBLAB_NATIVE_BACKEND", "auto").strip().lower()
        if args.verify and mode not in ("auto", "rust"):
            raise ValueError("请移除 ADBLAB_NATIVE_BACKEND 环境变量后重试")
        info = identity(ROOT)
        print(f"Python {platform.python_version()} {sys.executable} / {info['target']} "
              f"API {info['api']} BUILD_ID {info['build_id']}", flush=True)
        site = Path(sysconfig.get_path("platlib")).resolve()
        if args.install:
            ensure_install_target(site)
        with tempfile.TemporaryDirectory(prefix="adblab-") as temp:
            scratch = Path(temp)
            if args.check and not args.build:
                check_tools(info, scratch)
            wheel = None
            manifest = None
            if args.build:
                saved = build((args.out or ROOT / "build/native").resolve(), info, scratch)
                # 组合命令只安装本进程刚预检的快照，不从可能被并发修改的输出目录读回。
                wheel = scratch / "wheels" / saved.name
            elif args.wheel:
                wheel, manifest = validated_copy(args.wheel, info, scratch)
            if args.install and wheel:
                if manifest:
                    report = preflight(wheel, info, scratch)
                    if report["module_sha256"] != manifest.get("module_sha256"):
                        raise ValueError("扩展摘要与构建清单不符")
                ensure_not_in_use(site)
                pip_install(wheel)
            if args.verify:
                report = probe(site, info, wheel)
                if manifest and report["module_sha256"] != manifest.get("module_sha256"):
                    raise ValueError("已安装扩展摘要与构建清单不符")
                print("PASS", report["module_sha256"])
    except subprocess.CalledProcessError as error:
        print(f"原生扩展处理失败，子进程退出码 {error.returncode}", file=sys.stderr)
        return 1
    except (ValueError, OSError, SyntaxError, subprocess.SubprocessError) as error:
        print(f"Rust 扩展检查失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
