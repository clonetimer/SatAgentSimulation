"""用途：构建 Windows x64 简版工作台便携运行包及匹配的轻量源码包。
参数：--version 指定产品版本；--output 指定新建制品目录，--v5-python 可指定独立强化学习环境的解释器。要求 Windows x64、CPython 3.12 和已安装锁定依赖的项目虚拟环境。
输出为含 SatAgentWorkbenchLite.exe、嵌入式 runtime、source 目录的运行包 ZIP、独立源码 ZIP、离线教程与 SHA256SUMS.txt。
"""
import argparse
from collections import deque
import hashlib
from importlib.metadata import distribution
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import tomllib
from zipfile import ZIP_DEFLATED, ZipFile

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[2]
WEB = Path("src/sat_sim/web")
LITE_FILES = {
    "workbench-tutorial.html", "workbench-tutorial.js", "workbench-tutorial.css",
    "tutorial-samples.js", "tutorial-lessons.js", "tutorial-guide.js", "tutorial-entry.css",
    "live-device-models.js", "live-equipment-model.js",
    "workbench-v2.html", "workbench-v2.css", "workbench-v2.js", "workspace-layout.js", "spacecraft-model-interaction.js",
    "object-creation.js", "spacecraft-studio.css", "spacecraft-studio.js",
    "spacecraft-composition.css", "spacecraft-composition.js", "mission-icons.css",
    "archive-flight.css", "archive-replay.js", "archive-scene-chart.js", "configuration-preview.css",
    "lite-archive.html", "lite-archive.js", "live-scenes.js", "live-object-view.js",
    "workbench-v5.html", "workbench-v5.js", "workbench-v5-attitude.js", "workbench-v5-momentum.js", "workbench-v5-autonomy.js", "workbench-v5.css",
    "workbench-v4.html", "workbench-v4.js", "workbench-v4.css", "formation-scene.js",
    "workbench-v3.html", "workbench-v3.js", "workbench-v3.css", "twin-analysis.js", "twin-sample.js", "twin-compare.js",
    "telemetry-twin.js", "telemetry-twin-view.js", "telemetry-twin.css",
    "propulsion-maneuver.css", "propulsion-maneuver-view.js", "transfer-view.js", "transfer-scene.js",
    "orbit-transfer.html", "orbit-transfer.css", "orbit-transfer.js",
    "live-camera-input.js", "live-attitude.js", "live-earth.js", "replay-field-roles.js",
    "adcs-studio.html", "adcs-studio.css", "adcs-studio.js", "adcs-plan.webp", "adcs-equipment.webp",
    "power-studio.html", "power-studio.css", "power-studio.js", "studio-embedded.css",
    "wheel-studio.html", "wheel-studio.js", "wheel-exploded.webp",
    "workbench-satellite.webp", "spacecraft-structure.webp", "spacecraft-equipment.webp",
    "workbench-components.webp", "satellite-inorbit-model.glb", "spacecraft-display.glb",
}


def copy_source(target):
    manifest = ROOT / "LITE-SOURCE.json"
    if manifest.is_file():
        tracked = json.loads(manifest.read_text(encoding="utf-8"))
    else:
        tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
    copied = []
    for path in (Path(name) for name in tracked if name):
        if path.is_relative_to(WEB):
            asset = path.relative_to(WEB)
            if asset.as_posix() not in LITE_FILES and asset.parts[0] not in {"vendor", "equipment-structure"}:
                continue
        elif not path.as_posix().startswith((
            "src/", "configs/parameters/", "configs/interactive/", "examples/",
            "scripts/lite_workbench/", "docs/engineering/workbench-tutorial.md",
            "tests/test_workbench_tutorial", "tests/test_formation_recapture.py",
            "tests/fixtures/v4_r1_recapture.json", "scripts/audit_v4_geometry.py",
            "scripts/audit_v4_recapture.py", "scripts/verify_v4_recapture_handover.py",
            "docs/engineering/twin-v3/", "docs/engineering/learning-v5",
            "scripts/validate_v5_", "scripts/replay_v5_", "scripts/compare_v5_cmg.py",
            "scripts/diagnose_v5_delivery.py", "scripts/calibrate_v5_opportunities.py",
            "scripts/evaluate_v5_intent.py", "tests/test_learning_",
        )) and path.as_posix() not in {"scripts/validate_twin_sensitivity.py", "pyproject.toml", "requirements-lock.txt", "requirements-api.txt", "README.md"}:
            continue
        destination = target / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / path, destination)
        copied.append(path.as_posix())
    (target / "LITE-SOURCE.json").write_text(json.dumps(sorted(copied), indent=2), encoding="utf-8")
    page = target / WEB / "workbench-v2.html"
    html = page.read_text(encoding="utf-8")
    if "data-lite-workbench" not in html:
        html = html.replace('<html lang="zh-CN">', '<html lang="zh-CN" data-lite-workbench>')
        html = html.replace('<a href="/">完整工作台 ↗</a>', '<a href="/assets/lite-archive.html">实时归档</a>')
    if "data-lite-workbench" not in html or "完整工作台" in html:
        raise ValueError("lightweight HTML entry point is inconsistent")
    page.write_text(html, encoding="utf-8")
    (target / WEB / "index.html").write_text(
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta http-equiv="refresh" content="0;url=/assets/workbench-v2.html#model">'
        '<a href="/assets/workbench-v2.html#model">打开卫星仿真工作台</a></html>',
        encoding="utf-8",
    )


def copy_runtime(target, requirements=None):
    base = Path(sys.base_prefix)
    target.mkdir()
    for path in base.iterdir():
        if path.name == "python.exe" or path.suffix.lower() == ".dll" or path.name.startswith("LICENSE"):
            if path.is_file():
                shutil.copy2(path, target / path.name)
    ignored = shutil.ignore_patterns("__pycache__", "site-packages", "test", "tests", "ensurepip", "idlelib", "tkinter")
    for name in ("Lib", "DLLs"):
        shutil.copytree(base / name, target / name, ignore=ignored)

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    queue = deque(requirements or project["dependencies"] + project["optional-dependencies"]["api"])
    included = {}
    while queue:
        req = Requirement(queue.popleft())
        if req.marker and not req.marker.evaluate():
            continue
        key = canonicalize_name(req.name)
        pkg = distribution(req.name)
        if not req.specifier.contains(pkg.version, prereleases=True):
            raise ValueError(f"{req} does not match installed {pkg.version}")
        if key in included:
            continue
        included[key] = pkg.version
        queue.extend(pkg.requires or ())
        for item in pkg.files or ():
            path = Path(str(item))
            if path.is_absolute() or ".." in path.parts or "__pycache__" in path.parts:
                continue
            if path.name == "direct_url.json":
                continue  # Installation paths and local wheel URLs are build-host metadata.
            if key == "torch" and (path.suffix == ".lib" or path.parts[:2] == ("torch", "include")):
                continue  # The CPU inference/training worker never compiles native extensions.
            source = pkg.locate_file(item)
            if source.is_file():
                output = target / "Lib" / "site-packages" / path
                output.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, output)
    (target / "DEPENDENCIES.json").write_text(json.dumps(included, indent=2, sort_keys=True), encoding="utf-8")


def copy_v5_runtime(target):
    """Run only inside the isolated V5 environment so bsk never crosses runtimes."""
    if sys.version_info[:2] != (3, 12) or sys.maxsize <= 2**32:
        raise RuntimeError("V5 requires 64-bit CPython 3.12")
    copy_runtime(target, [
        "bsk-rl==1.4.0", "bsk==2.12.2", "gymnasium==1.4.0",
        "torch==2.16.0", "stable-baselines3==2.9.2", "sb3-contrib==2.9.2", "scipy>=1.9",
    ])
    from Basilisk.utilities.supportDataTools.dataFetcher import DataFile, get_path, relpath

    kernels = DataFile.EphemerisData
    support = {}
    for entry in (DataFile.LocalGravData.GGM03S, kernels.de430, kernels.de_403_masses,
                  kernels.naif0012, kernels.pck00010):
        name = relpath(entry)
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(get_path(entry), destination)
        with destination.open("rb") as f:
            support[name] = hashlib.file_digest(f, "sha256").hexdigest()
    (target / "SUPPORT-DATA.json").write_text(json.dumps(support, indent=2), encoding="utf-8")


def configure_v5_spice(target):
    # Basilisk passes UTF-8 filenames to the Windows CRT. Python UTF-8 mode
    # alone does not change how CSPICE opens those files. Only the isolated
    # V5 interpreter (including spawned workers) should change LC_CTYPE.
    (target / "Lib" / "sitecustomize.py").write_text(
        '# Read UTF-8 paths passed by Basilisk to CSPICE on Windows.\n'
        'import locale\n'
        'locale.setlocale(locale.LC_CTYPE, ".UTF8")\n',
        encoding="ascii",
    )
    # Test a real native read even when the build directory is ASCII-only.
    kernel = target / "supportData" / "EphemerisData" / "naif0012.tls"
    with tempfile.TemporaryDirectory(prefix="星历 校验 ") as folder:
        shutil.copy2(kernel, folder)
        subprocess.run([
            str(target / "python.exe"), "-I", "-c",
            "import os, sys; from Basilisk.simulation import spiceInterface; "
            "spice = spiceInterface.SpiceInterface(); "
            "sys.exit(spice.loadSpiceKernel(sys.argv[2], sys.argv[1] + os.sep))",
            folder, kernel.name,
        ], check=True, cwd=target, timeout=120)


def build_v5(stage, python):
    target = stage / "v5"
    subprocess.run([
        str(python.resolve()), "-I", "-c",
        "import runpy, sys; from pathlib import Path; "
        "runpy.run_path(sys.argv[1])['copy_v5_runtime'](Path(sys.argv[2]))",
        str(Path(__file__).resolve()), str(target),
    ], check=True)
    configure_v5_spice(target)
    # Verify the deployed interpreter sees its own runtime, with no activated venv.
    subprocess.run([
        str(target / "python.exe"), "-I", "-c",
        "import bsk_rl, sb3_contrib, torch; from scipy.optimize import milp; "
        "assert milp([-1], integrality=1, bounds=(0, 1.5)).fun == -1; "
        "from scipy.integrate import DOP853; "
        "from Basilisk.simulation.svIntegrators import svIntegratorRungeKutta; "
        "assert DOP853.A.shape == (12, 12) and DOP853.B.shape == DOP853.C.shape == (12,); "
        "from importlib.metadata import version; "
        "assert version('bsk') == '2.12.2' and version('bsk-rl') == '1.4.0'",
    ], check=True, cwd=target, timeout=120)
    (stage / "启动V5强化学习.cmd").write_text(
        '@echo off\n"%~dp0SatAgentWorkbenchLite.exe" --v5\nif errorlevel 1 pause\n',
        encoding="ascii",
    )


def zip_dir(directory, output):
    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=4) as archive:
        for file in sorted(directory.rglob("*")):
            if file.is_file() and "__pycache__" not in file.parts:
                archive.write(file, file.relative_to(directory.parent))


def package_stage(stage, stem):
    """Publish exactly the source tree and offline lesson used by the EXE."""
    output = stage.parent
    source_zip = output / (stem + "-source.zip")
    binary_zip = output / (stage.name + ".zip")
    tutorial = output / (stem + "-tutorial-zh-CN.html")
    shutil.copyfile(stage / "卫星仿真交互教程.html", tutorial)
    zip_dir(stage / "source", source_zip)
    zip_dir(stage, binary_zip)
    with (output / "SHA256SUMS.txt").open("w", encoding="ascii", newline="\n") as manifest:
        for path in (binary_zip, source_zip, tutorial):
            with path.open("rb") as content:
                manifest.write(f"{hashlib.file_digest(content, 'sha256').hexdigest()}  {path.name}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--v5-python", type=Path, help="Isolated BSK-RL Python 3.12 executable")
    args = parser.parse_args()
    if sys.platform != "win32" or platform.machine().upper() not in {"AMD64", "X86_64"} or sys.version_info[:2] != (3, 12):
        parser.error("build with the project CPython 3.12 Windows x64 environment")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    stem = f"SatAgent-Workbench-Lite-{args.version}"
    stage = output / (stem + "-windows-x64")
    stage.mkdir()
    source = stage / "source"
    copy_source(source)
    subprocess.run([sys.executable, "-X", "utf8", str(source / "scripts/lite_workbench/export_tutorial.py"),
                    "--output", str(stage / "卫星仿真交互教程.html")], check=True)
    copy_runtime(stage / "runtime")
    if args.v5_python:
        build_v5(stage, args.v5_python)
    # Exercise Windows spawn with the deployed interpreter and isolated import path.
    subprocess.run([str(stage / "runtime/python.exe"), "-I", "-c",
                    "import sys, multiprocessing as mp; sys.path.insert(0, 'src'); "
                    "from concurrent.futures import ProcessPoolExecutor; "
                    "from sat_sim.interactive.twin_forecast import _risk_trial; "
                    "pool = ProcessPoolExecutor(1, mp_context=mp.get_context('spawn')); "
                    "pool.submit(_risk_trial, None, {}, [], None, None, None, {}).result(timeout=90); "
                    "pool.shutdown()"], cwd=source, check=True, timeout=120)
    guide = (ROOT / "scripts/lite_workbench/README.md").read_text(encoding="utf-8")
    (stage / "使用说明.md").write_text(guide.replace("../../docs/", "source/docs/"), encoding="utf-8")
    (stage / "启动局域网模式.cmd").write_text(
        '@echo off\n"%~dp0SatAgentWorkbenchLite.exe" --lan\nif errorlevel 1 pause\n',
        encoding="ascii",
    )
    compiler = Path("C:/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe")
    subprocess.run([str(compiler), "/nologo", "/platform:x64", "/optimize+", "/target:exe",
                    "/out:" + str(stage / "SatAgentWorkbenchLite.exe"),
                    str(ROOT / "scripts/lite_workbench/Launcher.cs")], check=True)
    package_stage(stage, stem)


if __name__ == "__main__":
    main()
