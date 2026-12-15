"""用途：构建 SatAgentSimulation R1.3 Windows x64 便携运行包（EXE 启动器 + CPython/Basilisk 运行时）。
参数：--output 输出目录；--version 产品版本。
输出：含 SatAgentSimulation.exe、source/、runtime/ 的 ZIP、SHA256SUMS.txt。
"""
from __future__ import annotations
import argparse, hashlib, json, os, platform, shutil, subprocess, sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]

def copy_runtime(target: Path) -> None:
    base = Path(sys.base_prefix)
    target.mkdir(parents=True, exist_ok=True)
    for item in base.iterdir():
        if item.is_file() and (item.name.lower() == "python.exe" or item.suffix.lower() == ".dll" or item.name.startswith("LICENSE")):
            shutil.copy2(item, target / item.name)
    for name in ("Lib", "DLLs"):
        src = base / name
        if src.is_dir():
            shutil.copytree(src, target / name, dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "test", "tests", "ensurepip", "idlelib", "tkinter"))
    site = ROOT / ".venv" / "Lib" / "site-packages"
    if not site.is_dir():
        raise RuntimeError(f"locked Windows site-packages missing: {site}")
    shutil.copytree(site, target / "Lib" / "site-packages", dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    # Editable-install .pth files point at the CI checkout. The launcher supplies
    # PYTHONPATH=source/src, so discard only path-injection files from the venv.
    sp = target / "Lib" / "site-packages"
    for pth in sp.glob("*.pth"):
        if pth.name.startswith(("__editable__", "setuptools")):
            pth.unlink()

def main() -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--version",default="1.3.0")
    parser.add_argument("--source-ref",default="ce341699427bd576f5145f14f36064358a328294")
    args=parser.parse_args()
    if sys.platform!="win32" or platform.machine().upper() not in {"AMD64","X86_64"} or sys.version_info[:2]!=(3,12):
        parser.error("build requires Windows x64 CPython 3.12")
    out=args.output.resolve()
    if out.exists(): shutil.rmtree(out)
    stage=out/f"SatAgentSimulation-R{args.version}-windows-x64"
    stage.mkdir(parents=True)
    source=stage/"source"
    source.mkdir()
    archive=subprocess.run(["git","archive","--format=tar",args.source_ref],cwd=ROOT,check=True,stdout=subprocess.PIPE).stdout
    import tarfile, io
    with tarfile.open(fileobj=io.BytesIO(archive),mode="r:") as tar: tar.extractall(source)
    # vendor_scene_assets.py materializes pinned browser assets into the working
    # tree; include those generated assets even when they are git-ignored.
    web = ROOT / "src" / "sat_sim" / "web"
    for relative in ("vendor", "equipment-structure"):
        generated = web / relative
        if generated.is_dir():
            shutil.copytree(generated, source / "src" / "sat_sim" / "web" / relative, dirs_exist_ok=True)
    for relative in ("satellite-inorbit-model.glb", "spacecraft-structure.webp", "spacecraft-equipment.webp"):
        generated = web / relative
        if generated.is_file():
            shutil.copy2(generated, source / "src" / "sat_sim" / "web" / relative)
    third_party = ROOT / "third_party"
    if third_party.is_dir():
        shutil.copytree(third_party, source / "third_party", dirs_exist_ok=True)
    copy_runtime(stage/"runtime")
    launcher=ROOT/"scripts"/"r1_3_portable"/"SatAgentLauncher.cs"
    exe=stage/"SatAgentSimulation.exe"
    compiler=Path("C:/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe")
    subprocess.run([str(compiler),"/nologo","/platform:x64","/optimize+","/target:exe","/out:"+str(exe),str(launcher)],check=True)
    (stage/"本地验收说明.txt").write_text(
        "SatAgentSimulation R1.3 Windows x64 portable package\n"
        "Start: double-click SatAgentSimulation.exe\n"
        "Default URL: http://127.0.0.1:8000/\n"
        "Stop: close the launcher console window or press Ctrl+C.\n"
        "All runtime files must remain beside the EXE. First launch requires bundled scene assets.\n"
        "This is an engineering simulation package, not flight-qualified software.\n",encoding="utf-8")
    zip_path=out/f"SatAgentSimulation-R{args.version}-windows-x64-portable.zip"
    with ZipFile(zip_path,"w",ZIP_DEFLATED,compresslevel=4) as z:
        for file in sorted(stage.rglob("*")):
            if file.is_file(): z.write(file,file.relative_to(stage.parent))
    digest=hashlib.sha256(zip_path.read_bytes()).hexdigest()
    (out/"SHA256SUMS.txt").write_text(f"{digest}  {zip_path.name}\n",encoding="ascii")
    print(json.dumps({"package":str(zip_path),"sha256":digest,"bytes":zip_path.stat().st_size,"stage":str(stage)},indent=2))
    return 0

if __name__=="__main__": raise SystemExit(main())
