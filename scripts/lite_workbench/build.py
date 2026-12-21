"""用途：构建 Windows x64 简版工作台便携运行包及匹配的轻量源码包。
参数：--version 指定产品版本；--output 指定新建制品目录。要求 Windows x64、CPython 3.12 和已安装锁定依赖的项目虚拟环境。
输出：含 SatAgentWorkbenchLite.exe、嵌入式 runtime、source 目录的运行包 ZIP、独立源码 ZIP 与 SHA256SUMS.txt。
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
import tomllib
from zipfile import ZIP_DEFLATED, ZipFile

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[2]
WEB = Path("src/sat_sim/web")
LITE_FILES = {
    "live-device-models.js", "live-equipment-model.js",
    "workbench-v2.html", "workbench-v2.css", "workbench-v2.js", "workspace-layout.js", "spacecraft-model-interaction.js",
    "object-creation.js", "spacecraft-studio.css", "spacecraft-studio.js",
    "spacecraft-composition.css", "spacecraft-composition.js", "mission-icons.css",
    "archive-flight.css", "archive-replay.js", "archive-scene-chart.js", "configuration-preview.css",
    "lite-archive.html", "lite-archive.js", "live-scenes.js", "live-object-view.js",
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
        # Include the V3 runtime modules in local builds before their first commit.
        tracked = sorted(set(tracked).union({
            "src/sat_sim/interactive/twin_advice.py", "src/sat_sim/interactive/twin_recovery.py",
            "src/sat_sim/interactive/twin_risk.py", "src/sat_sim/web/twin-compare.js",
            "src/sat_sim/web/twin-sample.js",
        }))
    copied = []
    for path in (Path(name) for name in tracked if name):
        if path.is_relative_to(WEB):
            asset = path.relative_to(WEB)
            if asset.as_posix() not in LITE_FILES and asset.parts[0] not in {"vendor", "equipment-structure"}:
                continue
        elif not path.as_posix().startswith((
            "src/", "configs/parameters/", "configs/interactive/", "examples/",
            "scripts/lite_workbench/",
        )) and path.as_posix() not in {"pyproject.toml", "requirements-lock.txt", "requirements-api.txt", "README.md"}:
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


def copy_runtime(target):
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
    queue = deque(project["dependencies"] + project["optional-dependencies"]["api"])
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
            source = pkg.locate_file(item)
            if source.is_file():
                output = target / "Lib" / "site-packages" / path
                output.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, output)
    (target / "DEPENDENCIES.json").write_text(json.dumps(included, indent=2, sort_keys=True), encoding="utf-8")


def zip_dir(directory, output):
    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=4) as archive:
        for file in sorted(directory.rglob("*")):
            if file.is_file() and "__pycache__" not in file.parts:
                archive.write(file, file.relative_to(directory.parent))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--version", required=True)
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
    copy_runtime(stage / "runtime")
    # Exercise Windows spawn with the deployed interpreter and isolated import path.
    subprocess.run([str(stage / "runtime/python.exe"), "-I", "-c",
                    "import sys, multiprocessing as mp; sys.path.insert(0, 'src'); "
                    "from concurrent.futures import ProcessPoolExecutor; "
                    "from sat_sim.interactive.twin_forecast import _risk_trial; "
                    "pool = ProcessPoolExecutor(1, mp_context=mp.get_context('spawn')); "
                    "pool.submit(_risk_trial, None, {}, [], None, None, None, {}).result(timeout=90); "
                    "pool.shutdown()"], cwd=source, check=True, timeout=120)
    shutil.copy2(ROOT / "scripts/lite_workbench/README.md", stage / "使用说明.md")
    (stage / "启动局域网模式.cmd").write_text(
        '@echo off\n"%~dp0SatAgentWorkbenchLite.exe" --lan\nif errorlevel 1 pause\n',
        encoding="ascii",
    )
    compiler = Path("C:/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe")
    subprocess.run([str(compiler), "/nologo", "/platform:x64", "/optimize+", "/target:exe",
                    "/out:" + str(stage / "SatAgentWorkbenchLite.exe"),
                    str(ROOT / "scripts/lite_workbench/Launcher.cs")], check=True)
    source_zip = output / (stem + "-source.zip")
    binary_zip = output / (stage.name + ".zip")
    zip_dir(source, source_zip)
    zip_dir(stage, binary_zip)
    with (output / "SHA256SUMS.txt").open("w", encoding="ascii", newline="\n") as manifest:
        for path in (binary_zip, source_zip):
            with path.open("rb") as content:
                manifest.write(f"{hashlib.file_digest(content, 'sha256').hexdigest()}  {path.name}\n")


if __name__ == "__main__":
    main()
