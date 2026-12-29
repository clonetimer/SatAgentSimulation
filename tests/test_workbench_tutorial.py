"""Reproducible checks for the self-contained course and its archived examples."""

import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
from zipfile import ZipFile

import pytest

from scripts.lite_workbench.export_tutorial import SCRIPTS, WEB, render


def test_lite_distribution_and_workspace_entries():
    build = (WEB.parents[2] / "scripts/lite_workbench/build.py").read_text(encoding="utf-8")
    for asset in (
        "workbench-tutorial.html", "workbench-tutorial.css", "workbench-satellite.webp",
        "tutorial-guide.js", "tutorial-entry.css", *SCRIPTS,
    ):
        assert (WEB / asset).is_file()
        assert f'"{asset}"' in build
    assert "export_tutorial.py" in build
    for version in range(2, 6):
        page = (WEB / f"workbench-v{version}.html").read_text(encoding="utf-8")
        assert f'href="workbench-tutorial.html#v{version}"' in page
        assert page.count('src="tutorial-guide.js"') == 1
        assert page.count('href="tutorial-entry.css"') == 1
        assert "tutorial-samples.js" not in page


def test_portable_course_has_no_external_dependencies():
    html = render()
    assert not re.search(r'<script[^>]*\bsrc=|<link[^>]*stylesheet|@import\b', html)
    assert html.count("data:image/webp;base64,") == 1
    assert html.index('id="course"') < html.index("window.SatCourseSamples =") < html.index("window.SatLessons =")
    assert 'src="tutorial-guide.js"' not in html
    for filename in (*SCRIPTS, "tutorial-guide.js"):
        code = (WEB / filename).read_text(encoding="utf-8")
        assert not re.search(r"\b(fetch|XMLHttpRequest|WebSocket|sendBeacon)\s*\(", code)


def test_lite_source_can_rebuild_the_same_offline_tutorial(tmp_path, monkeypatch):
    from scripts.lite_workbench import build

    # Simulate rebuilding from a source ZIP, without a Git repo or a Windows runtime.
    base = tmp_path / "in"
    package = tmp_path / "test-windows-x64"
    stage = package / "source"
    entries = [build.WEB / name for name in (
        "workbench-tutorial.html", "workbench-tutorial.css", "workbench-satellite.webp",
        "tutorial-guide.js", "tutorial-entry.css", *SCRIPTS,
        *(f"workbench-v{n}.html" for n in range(2, 6)),
    )]
    script = Path("scripts/lite_workbench/export_tutorial.py")
    entries.extend([script, Path("docs/engineering/workbench-tutorial.md")])
    for file in entries:
        (base / file).parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(build.ROOT / file, base / file)
    (base / "LITE-SOURCE.json").write_text(json.dumps([p.as_posix() for p in entries]), encoding="utf-8")
    monkeypatch.setattr(build, "ROOT", base)
    build.copy_source(stage)
    assert all((stage / p).is_file() for p in entries)
    portable = package / "卫星仿真交互教程.html"
    subprocess.run([build.sys.executable, stage / script, "--output", portable], check=True, timeout=15)
    assert portable.read_text(encoding="utf-8") == render()
    build.package_stage(package, "test")
    names = {"test-windows-x64.zip", "test-source.zip", "test-tutorial-zh-CN.html"}
    hashes = (tmp_path / "SHA256SUMS.txt").read_text(encoding="ascii").splitlines()
    assert sorted(hashes) == sorted(
        f"{hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()}  {name}" for name in names
    )
    published = (tmp_path / "test-tutorial-zh-CN.html").read_bytes()
    with ZipFile(tmp_path / "test-windows-x64.zip") as binary, ZipFile(tmp_path / "test-source.zip") as src:
        assert published == binary.read(f"{package.name}/{portable.name}") == portable.read_bytes()
        for path in entries:
            name = "source/" + path.as_posix()
            assert src.read(name) == binary.read(f"{package.name}/{name}")


def test_curriculum_uses_reachable_raw_measurements():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for evaluating tutorial data")
    for filename in (*SCRIPTS, "tutorial-guide.js"):
        subprocess.run([node, "--check", filename], cwd=WEB, check=True, timeout=10)
    script = """
    global.window=global;
    require('./tutorial-samples.js');
    require('./tutorial-lessons.js');
    const {lessons,labs,trace,shortcuts}=SatLessons;
    const courses=lessons.map(l=>{
      const v=trace(l.view), xs=v.rows.map(r=>r.x);
      return [l.id,l.lab, xs.indexOf(l.target),xs.indexOf(l.start??xs[0]),
        xs.every((x,i)=>Number.isFinite(x)&&(!i||x>xs[i-1])),
        v.series.every(([key])=>v.rows.some(r=>Number.isFinite(r[key])) &&
          v.rows.every(r=>r[key]===null||Number.isFinite(r[key]))),
        l.options.length===3 && new Set(l.options).size===3 && !!l.options[l.answer],
        !!(l.task && l.hint && l.why && l.locate && l.extra.length===2 && l.goal && labs[l.lab].steps.length)];
    });
    const rows=id=>trace(lessons.find(l=>l.id===id).view).rows;
    const checks={
      first:rows('first').at(-1).x, step:rows('step')[6].x,
      wheels:[...rows('wheels')].sort((a,b)=>b.wheel1-a.wheel1)[0].x,
      storage:rows('storage').find(r=>r.store>=100).x,
      calibrate:rows('calibrate').find(r=>r.applied===65).x,
      edge:rows('edge').find(r=>r.deviation>5).x,
      capture:rows('capture').find(r=>r.status==='locked').x,
      settle:rows('settle').filter(r=>r.ppoError>=0.1).at(-1).x+0.5,
      batch:[...rows('batch')].sort((a,b)=>b.refTime-a.refTime)[0].x
    };
    const actual=Object.fromEntries(lessons.filter(l=>l.id in checks).map(l=>[l.id,l.target]));
    const s=rows('drift'), twin=rows('residual').at(-1);
    console.log(JSON.stringify({courses,checks,actual,labs:Object.keys(labs),
      diff:s.at(-1).range-s[0].range, temps:[twin.baseError,twin.fitError],
      paths:shortcuts.map(([v])=>v), first:rows('first').length,
      count:Object.values(SatCourseSamples).reduce((a,d)=>a+d.points.length,0)}));
    """
    result = json.loads(subprocess.check_output([node, "-e", script], cwd=WEB, timeout=15))
    assert len({lesson[0] for lesson in result["courses"]}) == len(result["courses"]) >= 20
    assert {lesson[1] for lesson in result["courses"]} == set(result["labs"])
    assert set(result["paths"]) == {2, 3, 4, 5}
    for name, _, target, start, *valid in result["courses"]:
        assert target >= 0 and start >= 0 and all(valid), name
    assert result["checks"] == result["actual"]
    assert result["first"] == 7
    assert result["diff"] == pytest.approx(993, abs=0.5)
    assert result["temps"] == pytest.approx([0.06290, 0.01006], abs=0.00001)
    assert result["count"] >= 1106
