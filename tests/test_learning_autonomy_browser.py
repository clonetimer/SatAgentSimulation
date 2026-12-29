"""Read-only Playwright checks against a running V5 with native archives.

Set SAT_SIM_AUTONOMY_URL to a V5 replay with ?archive=... . For a matrix,
supply comma-separated IDs in SAT_SIM_AUTONOMY_ARCHIVES and the V5 URL.
"""

import json
import os
import re
from urllib.parse import parse_qs, urlparse
from zipfile import ZipFile

import pytest

from sat_sim import learning_autonomy as task

URL = os.environ.get("SAT_SIM_AUTONOMY_URL", "")
IDS = [
    item for item in os.environ.get("SAT_SIM_AUTONOMY_ARCHIVES", "").split(",") if item
]
if not IDS:
    IDS = parse_qs(urlparse(URL).query).get("archive", [])
pytestmark = pytest.mark.skipif(
    not URL or not IDS, reason="needs a running V5 and autonomous control archive"
)


def fit(page):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), page.url
    # Catch collisions and off-screen controls even where a container clips overflow.
    problems = page.evaluate("""() => {
      const buttons=[...document.querySelectorAll('#archiveTools button,#library :is(select,input,button),#vaScope,#vaMore,#setup :is(select,input,button),.vaFields :is(select,input,button),#vaReplay :is(select,input,button), #repeat :is(select,input,button)')];
      const visible=buttons.filter(el=>el.checkVisibility() && !el.closest("details:not([open])") && el.offsetWidth && el.offsetHeight);
      const faults=[];
      visible.forEach((el,i)=>{
        const a=el.getBoundingClientRect();
        if(a.left<-.5||a.right>innerWidth+.5)faults.push(el.id+' out of bounds');
        for(const other of visible.slice(i+1)){
          const b=other.getBoundingClientRect();
          if(Math.min(a.right,b.right)-Math.max(a.left,b.left)>1 && Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top)>1)
            faults.push(el.id+' overlaps '+other.id);
        }
      });
      for(const c of document.querySelectorAll('#vaReport :is(th,td),#vaTrack :is(th,td),#vaDetail :is(th,td)')){
        if(c.offsetWidth && c.scrollWidth>c.clientWidth+1)faults.push(c.innerText+' exceeds cell');
      }
      return faults;
    }""")
    assert not problems, problems


def check_frame(page, trace, stage, index):
    el = page.locator
    frame = trace["frames"][index]
    assert el("#vaSeek").input_value() == str(index)
    assert el("#vaNow").inner_text() == f"{frame['seconds']:g} s"
    reading = el("#vaNumbers span").last.inner_text().split(" · ")[-1]
    signal = el("#vaSeries").input_value()
    if el("#vaSeries option:checked").inner_text() == "累计调姿（s）":
        expected = sum(
            f["error_deg"] > 3 or f["rate_dps"] > 0.5
            for f in trace["frames"][1 : index + 1]
        )
        tolerance = 0
    elif signal == "2":
        expected = frame["thrust_n"] if stage in "EF" else frame["attitude_w"]
        tolerance = 0.000501 if stage in "EF" else 0.00501
    else:
        assert signal == "0"
        expected = frame["axis_error_m"] if stage in "EF" else frame["error_deg"]
        tolerance = 0.00501 if stage in "EF" else 0.000051
    assert float(reading.split()[0]) == pytest.approx(expected, abs=tolerance)
    cells = el("#vaActions tbody tr td:last-child").all_inner_texts()
    if index:
        action = trace["actions"][frame["decision"]]
        assert float(cells[-1]) == pytest.approx(action["cumulative"], abs=0.00051)
        assert float(cells[-2]) == pytest.approx(action["reward"], abs=0.00051)
    if stage in "ABCD":
        assert cells[1].startswith("CMG" if frame["cmg_active"] else "反作用轮")
    elif frame["thrust_n"]:
        assert cells[1] == ("顺推" if frame["thrust_n"] > 0 else "逆推") + " 0.45 N"
    if stage == "D":
        assert cells[2] == (
            str(frame["offline_wheel"]) + " 号失效"
            if frame["offline_wheel"]
            else "正常"
        )
    if stage == "F":
        assert cells[2] == f"{frame['full_deliveries']} / {len(frame['image_mb'])} 项"
        if frame["service_w"]:
            assert cells[1] == (
                "正在成像" if frame["executed"] == "observe" else "正在下传"
            )
    fit(page)


@pytest.mark.parametrize("ident", IDS)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_training_and_replay(ident, width, tmp_path):
    from playwright.sync_api import expect, sync_playwright

    base = URL.split("?")[0]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=920))
        page.set_default_timeout(30000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on(
            "request",
            lambda req: errors.append(req.url) if req.method == "POST" else None,
        )
        page.on(
            "response",
            lambda res: (
                errors.append((res.url, res.status)) if res.status >= 400 else None
            ),
        )
        el = page.locator
        page.goto(base + "?archive=" + ident)
        el("#vaTrack").wait_for()
        expect(el("#history")).to_have_value(ident)
        expect(el("#task")).to_have_value("autonomy")
        stage = el("#vaStage").input_value()
        expect(el("#vaTitle")).to_contain_text("RL-" + stage)
        assert el("#acReplay").is_hidden() and el("#missionReplay").is_hidden()
        expect(el("#trainingPanel")).to_be_hidden()
        assert el("#vaToReport").is_visible() == (width <= 900)
        if width <= 900:
            el("#vaToReport").click()
            expect(el("#vaSummary")).to_be_in_viewport()
            expect(el("#vaSummary")).to_be_focused()
        if stage == "F":
            here = page.url
            el("#goRepeat").click()
            expect(el("#vaRepeatTitle h2")).to_be_in_viewport()
            el("#vaToReplay").click()
            expect(el("#vaTitle")).to_be_focused()
            assert page.url == here
            expect(el("#vaMetrics .vaSecondary").first).to_be_hidden()
            el("#vaMore").click()
            expect(el("#vaMetrics .vaSecondary").first).to_be_visible()
            expect(el("#vaMore")).to_have_attribute("aria-expanded", "true")
            fit(page)
            el("#vaMore").click()
        el("#acExpand").click()
        expect(el("#task")).to_be_visible()
        fit(page)
        el("#acExpand").click()
        expect(el("#task")).to_be_hidden()
        fit(page)
        count = el("#history option").count()
        el("#toggleSearch").click()
        el("#findArchive").fill("没有对应归档的测试名称")
        expect(el("#matchCount")).to_have_text("0 条")
        assert el("#history").input_value() == ""
        expect(el("#vaTitle")).to_contain_text("RL-" + stage)
        el("#findArchive").fill(f"rl{stage.lower()} {ident}")
        expect(el("#matchCount")).to_have_text("1 条")
        expect(el("#history")).to_have_value(ident)
        fit(page)
        el("#findArchive").press("Escape")
        assert el("#history option").count() == count
        expect(el("#history")).to_have_value(ident)
        with page.expect_download() as save:
            el("#download").click()
        file = tmp_path / save.value.suggested_filename
        save.value.save_as(file)
        assert file.name == "v5-autonomy-" + ident + ".zip"
        with ZipFile(file) as bundle:
            d = json.loads(bundle.read("summary.json"))
            assert d["stage"] == stage and d["id"] == ident
            if d.get("energy"):
                check_energy(page, file, d)
                assert not errors
                browser.close()
                return
            sample = str(d["cases"][-1]["seed"])
            team = bool(d.get("hierarchy"))
            main, baseline = ("hierarchy", "ppo") if team else ("ppo", "rule")
            if d.get("joint"):
                main, baseline = "joint", "hierarchy"
            data = json.loads(bundle.read(f"{sample}/{main}.json"))
            reference = json.loads(bundle.read(f"{sample}/{baseline}.json"))
        multi = len(d["cases"]) > 1
        if d.get("joint"):
            expect(el("#vaSeries option:checked")).to_have_text("累计调姿（s）")
            expect(el("#hint")).to_contain_text(
                "对照原分层 · " + ("本批平均" if multi else "当前样本") + "调姿时间"
            )
        assert el("#vaScope").is_visible() == (multi or stage in "ABCD")
        if multi:
            expect(el("#vaScope")).to_have_value("batch")
            batch_score = float(
                el("#vaMetrics tbody tr")
                .filter(has_text="累计奖励")
                .locator("td")
                .last.inner_text()
            )
            assert batch_score == pytest.approx(
                d["evaluation"][main]["score"], abs=0.00501
            )
            if d.get("joint"):
                minimum = el("#vaReport tbody tr").filter(has_text="全批最低电量")
                for i, arm in enumerate((baseline, main)):
                    expected_min = min(c[arm]["min_soc"] for c in d["cases"])
                    value = minimum.locator("td").nth(i).inner_text()
                    assert float(value.rstrip("%")) == pytest.approx(
                        expected_min * 100, abs=0.00501
                    )
            el("#vaScope").select_option("case")
            expect(el("#vaSummary")).to_contain_text(str(d["cases"][0]["seed"]))
        if sample != el("#vaSeed").input_value():
            el("#vaSeed").select_option(sample)
            el("#vaTrack").wait_for()
        if multi:
            expect(el("#vaSummary")).to_contain_text(sample)
            if stage == "F":
                el("#vaMore").click()
                expect(el("#vaMetrics tr").filter(has_text="稳定入轨")).to_be_visible()
            case = d["cases"][-1]
            current = {
                r[0]: r[1:]
                for r in el("#vaReport tbody").evaluate(
                    "element=>[...element.rows].map(r=>[...r.cells].map(c=>c.innerText))"
                )
            }
            for i, arm in enumerate((baseline, main)):
                metrics = case[arm]
                assert float(current["累计奖励"][i]) == pytest.approx(
                    metrics["score"], abs=0.00501
                )
                if stage in "EF":
                    when = metrics["captured_s"]
                    if when is None:
                        assert current["稳定入轨 (s)"][i] == "—"
                    else:
                        assert float(current["稳定入轨 (s)"][i]) == when
                else:
                    complete = [
                        group[i * 2]["settled_s"]
                        for group in zip(
                            case["rule"]["legs"],
                            case["prior"]["legs"],
                            case["ppo"]["legs"],
                        )
                        if all(m["settled_s"] is not None for m in group)
                    ]
                    if complete:
                        assert float(current["收敛 (s)¹"][i]) == pytest.approx(
                            sum(complete) / len(complete), abs=0.00501
                        )
                    else:
                        assert current["收敛 (s)¹"][i] == "—"
                    if stage == "C":
                        net = (metrics["final_soc"] - d["settings"]["initial_soc"]) * 80
                        assert float(current["电池净变化 (Wh)"][i]) == pytest.approx(
                            net, abs=0.000051
                        )
        frames = data["frames"]
        if stage in "ABCD":
            el("#vaScope").select_option("leg")
            for j, leg in enumerate(d["cases"][-1]["ppo"]["legs"]):
                end = int(leg["end_s"] * 2)
                begin = int(leg["start_s"] * 2)
                el("#vaSeek").fill(str(end))
                expect(el("#vaSummary")).to_contain_text(f"第 {j + 1} 段")
                columns = {
                    r[0]: r[-1]
                    for r in el("#vaReport tbody").evaluate(
                        "t=>[...t.rows].map(r=>[...r.cells].map(c=>c.innerText))"
                    )
                }
                assert float(columns["连续精稳 (s)"]) == leg["hold_s"]
                assert (columns["段末判定"] == "达标") == (leg["settled_s"] is not None)
                assert float(columns["姿控合计 (Wh)"]) == pytest.approx(
                    frames[end]["total_wh"] - frames[begin]["total_wh"], abs=5.1e-6
                )
                assert int(columns["交接次数"]) == sum(
                    bool(f["cmg_switch"]) for f in frames[begin + 1 : end + 1]
                )
                assert (
                    float(columns["增益降低 (s)"])
                    == sum(
                        f["rate_scale"] < 1 - 1e-10 for f in frames[begin + 1 : end + 1]
                    )
                    / 2
                )
                fit(page)
                if end < len(frames) - 1:
                    el("#vaNext").click()
                    expect(el("#vaSummary")).to_contain_text(f"第 {j + 2} 段")
            expect(el("#vaScope")).to_have_value("leg")
            assert parse_qs(urlparse(page.url).query)["scope"] == ["leg"]
            el("#vaScope").select_option("case")
            el("#vaSeek").fill("0")
        check_frame(page, data, stage, 0)
        assert el(
            "#vaPlot"
        ).evaluate("""c=>c.width>200 && c.height>100 &&
            c.getContext('2d').getImageData(0,0,c.width,c.height).data.some((v,i)=>i%4===3&&v)""")
        el("#vaNext").click()
        check_frame(page, data, stage, 1)
        el("#vaBack").click()
        el("#vaEvent").click()
        assert int(el("#vaSeek").input_value()) > 0
        if el("#vaJump").is_visible():
            el("#vaJump").click()
            mark = int(el("#vaSeek").input_value())
            check_frame(page, data, stage, mark)

            def state(frame):
                if stage in "EF":
                    return frame["executed"], frame["service_w"]
                active = frame["cmg_active"]
                return (
                    active,
                    frame["phase"],
                    frame["share_request"] if active else None,
                    frame["repair_request"]
                    if active and frame["offline_wheel"]
                    else None,
                )

            first = next(
                i
                for i, (f, g) in enumerate(zip(frames, reference["frames"]))
                if state(f) != state(g)
            )
            assert mark == first
        el("#vaDetail summary").click()
        # The native <details> toggle fires on a subsequent browser task.
        expect(el("#vaDetail table").last.locator("tbody tr").nth(2)).to_be_visible()
        # Check jumps against a downloaded raw trace, including grants
        # between the 4 s decision points and the actual service intervals.
        marks = el("#vaMarker optgroup").last.locator("option")
        if stage in "ABCD":
            grants = [i for i, f in enumerate(frames) if f["cmg_switch"]]
            if grants:
                grant = grants[-1]
                event = data["actions"][frames[grant]["decision"]]["handover"]
                assert event["seconds"] == frames[grant]["seconds"]
                el("#vaMarker").select_option("1-" + str(grant))
                check_frame(page, data, stage, grant)
                detail = el("#vaDetail table").first
                expect(detail).to_contain_text("本步交接")
                actual = (
                    detail.locator("tbody tr").first.locator("td").last.inner_text()
                )
                assert float(actual.split()[0]) == event["seconds"]
                index = frames[grant]["decision"]
                if index:
                    power = (
                        detail.locator("tbody tr").last.locator("td").last.inner_text()
                    )
                    prev = data["actions"][index - 1]
                    assert float(power.split()[0]) == pytest.approx(
                        prev["wheel_work_wh"] * 900, abs=0.0051
                    )
                fit(page)
            for j, leg in enumerate(d["cases"][-1]["ppo"]["legs"]):
                marker = marks.filter(has_text=f"第 {j + 1} 段")
                if not leg["complete"]:
                    continue
                at = (
                    leg["start_s"] + leg["settled_s"]
                    if leg["settled_s"] is not None
                    else leg["end_s"]
                )
                assert int(marker.get_attribute("data-frame")) == int(at * 2)
        else:
            across = [
                int(x) for x in marks.evaluate_all("xs=>xs.map(o=>o.dataset.frame)")
            ]
            if d["cases"][-1][main]["captured_s"] is not None:
                assert d["cases"][-1][main]["captured_s"] in across
            if stage == "F":
                delivered = [
                    i
                    for i in range(1, len(frames))
                    if frames[i]["full_deliveries"] > frames[i - 1]["full_deliveries"]
                ]
                assert set(delivered) <= set(across)
                m = d["mission"]
                expected_edges = sorted(
                    epoch + direction * half
                    for centres, half in (
                        (m["target_epochs_s"], m["observation_half_s"]),
                        (m["station_epochs_s"], m["pass_half_s"]),
                    )
                    for epoch in centres
                    for direction in (-1, 1)
                )
                window_menu = el('#vaMarker optgroup[label="任务窗口"] option')
                shown = window_menu.evaluate_all(
                    "nodes=>nodes.map(n=>+n.dataset.frame)"
                )
                assert [frames[i]["seconds"] for i in shown] == expected_edges
                for i in shown:
                    el("#vaMarker").select_option("time-" + str(i))
                    check_frame(page, data, stage, i)
                    obs = data["actions"][frames[i]["decision"]]["observation"]
                    values = el(
                        ".vaOpportunity tbody tr td:last-child"
                    ).all_inner_texts()
                    assert float(values[1].split()[0]) == pytest.approx(
                        obs[15] * m["storage_mb"], abs=0.0051
                    )
                    if 0 < round(obs[18] * 600) < 40:
                        assert f"观测窗 · {round(obs[18] * 600)} s 后" == values[0]
                    if obs[14]:
                        assert values[0] == "过站窗已开"
            if across:
                el("#vaMarker").select_option("1-" + str(across[-1]))
                check_frame(page, data, stage, across[-1])
        el("#vaRepeat summary").click()
        assert el("#repeat").evaluate("f=>f.checkValidity()")
        el("#vaRules summary").click()
        fit(page)
        if team:
            check_hierarchy(page, d, data, reference)
        else:
            el("#vaAgainst").select_option("prior")
            expect(el("#vaNumbers span").first).to_contain_text("预训练")
            prior = task.actor(d["policy"]["prior"], stage)
            changes = [
                j
                for j, a in enumerate(data["actions"])
                if prior(a["observation"]) != a["choice"]
            ]
            note = el("#vaDetail .vaContrast")
            if int(el("#vaSeek").input_value()) == 0:
                el("#vaNext").click()
            expect(note).to_contain_text(
                f"{len(data['actions'])} 步中有 {len(changes)} 步选择不同"
            )
            starts = [j for j in changes if j - 1 not in changes]
            options = el('#vaMarker optgroup[label="同一观测下的不同选择"] option')
            assert options.count() == len(starts)
            if starts:
                el("#vaDetail summary").click()
                el("#vaMarker").select_option("contrast-" + str(starts[0]))
                expect(note).to_be_visible()
                expect(note).to_contain_text("本步预训练会选")
                first_frame = next(
                    i for i, f in enumerate(frames) if f["decision"] == starts[0]
                )
                check_frame(page, data, stage, first_frame)
                fit(page)
            else:
                expect(note).to_contain_text("本步两者选择相同")
        el("#vaPlot").click()
        mid = int(el("#vaSeek").input_value())
        assert abs(mid / len(frames) - 0.5) < 0.01
        check_frame(page, data, stage, mid)
        el("#vaPlay").click()
        page.wait_for_function(
            "n=>Number(document.getElementById('vaSeek').value)>n", arg=mid + 1
        )
        el("#vaPlay").click()
        expect(el("#vaPlay")).to_have_text("播放")
        paused = int(el("#vaSeek").input_value())
        page.wait_for_timeout(230)
        check_frame(page, data, stage, paused)
        el("#vaNext").click()
        check_frame(page, data, stage, paused + 1)
        events = {len(frames) - 1}
        if stage in "ABCD":
            events.update(i for i, f in enumerate(frames) if f["cmg_switch"])
        else:
            events.update(
                i
                for i, (prev, f) in enumerate(zip(frames, frames[1:]), 1)
                if f["thrust_n"] != prev["thrust_n"]
                or f["service_w"] != prev["service_w"]
            )
        if stage == "D":
            for k in ("start_s", "end_s"):
                events.add(d["settings"]["fault"][k] * 2)
        for index in sorted(events):
            el("#vaSeek").fill(str(index))
            check_frame(page, data, stage, index)
        if stage in ("C", "D"):
            if stage == "C":
                outputs = {
                    "累计发电（Wh）": sum(f["solar_w"] for f in frames[1:]) / 7200,
                    "电池能量变化（Wh）": (frames[-1]["soc"] - frames[0]["soc"]) * 80,
                }
            else:
                failure = d["settings"]["fault"]
                cut = 2 * failure["start_s"] + 1
                el("#vaSeek").fill(str(cut))
                outputs = {
                    "失效轴 CMG 实际力矩（N·m）": frames[cut]["cmg_torque_nm"][
                        failure["wheel"] - 1
                    ],
                    "失效电机未执行力矩（N·m）": frames[cut]["unavailable_nm"],
                }
            for label, expected in outputs.items():
                el("#vaSeries").select_option(label=label)
                reading = el("#vaNumbers span").last.inner_text().split(" · ")[-1]
                assert float(reading.split()[0]) == pytest.approx(expected, abs=5.1e-6)
            el("#vaSeek").fill(str(len(frames) - 1))
        if stage == "F":
            images = el('#vaDetail table:has(th:text-is("影像"))').locator(
                "tbody tr td:last-child"
            )
            assert images.count() == 3
            el("#vaSeries").select_option(label="已采集（MB）")
            value = el("#vaNumbers span").last.inner_text().split(" · ")[-1]
            assert float(value.split()[0]) == pytest.approx(frames[-1]["generated_mb"])
            if width in (320, 1440):
                el("#vaReplay").screenshot(path=tmp_path / f"windows-{width}.png")
            for j, pair in enumerate(images.all_inner_texts()):
                numbers = [float(x) for x in pair.split(" / ")]
                assert numbers == pytest.approx(
                    [frames[-1]["image_mb"][j], frames[-1]["received_mb"][j]], abs=0.051
                )
        # Recompute the final continuous window from the original measurements,
        # including the first qualifying frame, not from a stored pass flag.
        space = stage in "EF"
        el("#vaSeries").select_option(
            label="连续满足入轨条件（s）" if space else "连续精稳时长（s）"
        )
        summary = d["cases"][-1][main]
        ends = (
            [(len(frames) - 1, 0)]
            if space
            else [
                (int(leg["end_s"] * 2), int(leg["start_s"] * 2) + 1)
                for leg in summary["legs"]
                if leg["complete"]
            ]
        )
        checks = {0: 0.0}
        for end, begin in ends:
            start = end + 1
            for i in range(end, begin - 1, -1):
                f = frames[i]
                inside = (
                    abs(f["axis_error_m"]) <= 100 and f["ecc_amplitude_m"] <= 100
                    if space
                    else f["error_deg"] <= 0.1 and f["rate_dps"] <= 0.01
                )
                if not inside:
                    break
                start = i
            checks[begin] = 0.0
            checks[end] = 0.0
            if start <= end:
                checks[start] = 0.0
                duration = frames[end]["seconds"] - frames[start]["seconds"]
                checks[end] = duration
                hold = d["mission"]["dwell_s" if space else "hold_s"]
                if duration >= hold:
                    checks[start + (hold if space else hold * 2)] = hold
        for index, duration in sorted(checks.items()):
            el("#vaSeek").fill(str(index))
            value = el("#vaNumbers span").last.inner_text().split(" · ")[-1]
            assert float(value.split()[0]) == duration
        fit(page)
        el("#vaSeries").select_option(label="姿态与动作时序")
        plot = el("#vaPlot")
        expect(plot).to_have_attribute("aria-label", re.compile("原始帧姿态对照"))
        el("#vaSeek").fill("0")
        pixels = """c=>{
            const w=c.width,h=Math.floor(c.height*.48);
            const g=c.getContext('2d');
            return [0,1].map(i=>{
                const pixels=g.getImageData(w*(i*.5+.06),0,w*.38,h).data;
                let n=0,digest=0;
                for(let j=3;j<pixels.length;j+=4)if(pixels[j]){
                  n++;digest=(Math.imul(digest,31)+pixels[j-1]+j)>>>0;
                }
                return {n,digest};
            });
        }"""
        initial = plot.evaluate(pixels)
        assert all(item["n"] > 100 for item in initial)
        t = 20 if stage in "EF" else min(58, len(frames) - 1)
        el("#vaSeek").fill(str(t))
        assert initial != plot.evaluate(pixels)
        angle = el("#vaNumbers span").last.inner_text().split(" · ")[-1]
        assert float(angle.split()[0]) == pytest.approx(
            frames[t]["error_deg"], abs=0.000051
        )
        fit(page)
        if width in (1440, 320):
            el("#vaReplay").screenshot(path=tmp_path / f"attitude-{stage}-{width}.png")
        plot.click()
        assert abs(int(el("#vaSeek").input_value()) / len(frames) - 0.5) < 0.01
        el("#vaSeek").fill(str(len(frames) - 1))
        el("#vaSeries").select_option("2")
        el("#vaBack").click()
        assert parse_qs(urlparse(page.url).query)["frame"] == [str(len(frames) - 2)]
        page.reload()
        el("#vaTrack").wait_for()
        expect(el("#vaAgainst")).to_have_value("rule" if team else "prior")
        expect(el("#vaSeed")).to_have_value(sample)
        expect(el("#vaSeries")).to_have_value("2")
        expect(el("#vaSeek")).to_have_value(str(len(frames) - 2))
        if multi:
            expect(el("#vaScope")).to_have_value("case")
            el("#vaScope").select_option("batch")
            expect(el("#vaSummary")).to_contain_text(f"共 {len(d['cases'])} 组")
            expect(el("#vaSeries")).to_have_value("2")
            check_frame(page, data, stage, len(frames) - 2)
        example = "rl-a-energy" if stage == "A" else "rl-" + stage.lower()
        page.goto(base + "?example=" + example)
        expect(el("#vaStage")).to_have_value(stage)
        expect(el("#train")).to_be_enabled()
        assert el("#vaReplay").is_hidden()
        fit(page)
        if stage in "EF":
            el("#vaFields-delta").fill("550.2")
            assert not el("#setup").evaluate("f=>f.checkValidity()")
        elif stage == "D":
            el("#vaFields-end").fill("16")
            assert not el("#setup").evaluate("f=>f.checkValidity()")
        else:
            el("#vaFields .vaBar button").click()
            fit(page)
            el("#vaFields .vaTargets button").last.click()
        el("#task").select_option("attitude")
        assert el("#vaSetup").is_hidden()
        assert el("#setup").evaluate("f=>f.checkValidity()")
        el("#task").select_option("autonomy")
        expect(el("#vaStage")).to_have_value(stage)
        el("#toggleSearch").click()
        el("#findArchive").fill(f"RL-{stage} {d['training_seed']} {ident}")
        expect(el("#matchCount")).to_have_text("1 条")
        el("#history").select_option(ident)
        el("#vaTrack").wait_for()
        expect(el("#findArchive")).to_be_hidden()
        expect(el("#history")).to_have_value(ident)
        expect(el("#vaTitle")).to_contain_text("RL-" + stage)
        assert el("#history option").count() >= count
        fit(page)
        if team:
            with ZipFile(file) as bundle:
                for case in d["cases"]:
                    trace = json.loads(bundle.read(f"{case['seed']}/{main}.json"))
                    check_resumption(page, trace)
        if stage == "F" and not team:
            # The training shortcut opens an existing planner and selects
            # the hierarchy. It must never launch an evaluation on its own.
            page.goto(base + "?example=rl-f")
            expect(el("#vaTeamLink")).to_be_visible()
            el("#vaTeamLink").click()
            el("#vaTrack").wait_for()
            expect(el("#vaMode")).to_have_value("hierarchy")
            expect(el("#vaMode")).to_be_in_viewport()
            assert len(el("#vaExperts select").all()) == 5
            fit(page)
        assert not errors
        browser.close()


def check_energy(page, file, report):
    """Compare the visible strategy, markers and cursor against the downloaded ZIP."""
    from playwright.sync_api import expect

    el = page.locator
    model = report["energy"]
    expect(el("#vaMode")).to_have_value("energy")
    expect(el("#vaSummary")).to_contain_text(
        "独立复评" if model["source"] else "训练后初评"
    )
    expect(el("#vaAgainst")).to_have_value("joint")
    expect(el("#vaSeries")).to_have_value("9")
    expect(el("#scoreLabel")).to_contain_text("训练集内")
    expect(el("#vaExpertA")).to_be_disabled()
    assert el("#vaAgainst option").evaluate_all("os=>os.map(o=>o.value)") == [
        "joint",
        "fixed",
        "rule",
    ]
    cases = report["cases"]
    cfg = report["settings"]["energy"]
    selected = cases[-1]
    early = cfg.get("sun_start") == "early"
    if cfg.get("sun_start") and len(cases) > 1:
        # The start-up event may be in the middle of a multi-seed archive.
        with ZipFile(file) as z:
            for candidate in cases:
                trajectory = json.loads(z.read(f"{candidate['seed']}/energy.json"))
                if any(
                    segment.get("sun_step", {}).get("applied")
                    for action in trajectory["actions"]
                    if not early or action["observation"][10] <= 0
                    for segment in action["arbitration"]["attitude"]
                ):
                    selected = candidate
                    break
    current_drive = cfg.get("turn_budget") == "current"
    if (current_drive or (not early and cfg.get("turn_budget") == "recovery")) and len(
        cases
    ) > 1:
        with ZipFile(file) as z:
            for candidate in cases:
                trajectory = json.loads(z.read(f"{candidate['seed']}/energy.json"))
                for action in trajectory["actions"]:
                    hold = action["arbitration"]["energy"].get("return_reserve", {})
                    grant = hold.get("recovery")
                    if grant and not grant["carried"]:
                        selected = candidate
                        # Prefer a change of authority within the last decision.
                        if not current_drive or grant["restricted_steps"] < 10:
                            break
                else:
                    continue
                break
    seed = selected["seed"]
    trained_hours = 2 * model["history"][0]["energy"].get("blocks", 1)
    run_hours = 2 * cfg.get("blocks", 1)
    expect(el("#scoreLabel")).to_contain_text(f"{trained_hours} h")
    if trained_hours != run_hours:
        cue = f"{trained_hours} h 模型 → {run_hours} h"
        expect(el("#history option:checked")).to_contain_text(cue)
        expect(el("#vaSummary")).to_contain_text(cue)
    el("#vaRepeat summary").click()
    expect(el("#vaTest legend")).to_have_text(
        ["轨道与电量", "地影与对日调姿", "观测窗口"]
    )
    assert float(el("#vaTest-charge").input_value()) == pytest.approx(
        100 * cfg["initial_soc"]
    )
    assert el("#vaTest-first").is_visible() == ("first_s" in cfg)
    expect(el("#vaTest-blocks")).to_have_value(str(cfg.get("blocks", 1)))
    expect(el("#vaTest-sun")).to_have_value(cfg.get("sun_start", "direct"))
    turn = el("#vaTest-turn")
    assert turn.is_visible() == (run_hours == 4)
    if run_hours == 4:
        expect(turn).to_have_value(cfg.get("turn_budget", "fixed"))
        turn.select_option("current")
        expect(el("#vaRepeat")).to_contain_text("最新一次飞轮加速受限")
        fit(page)
        turn.select_option("recovery")
        expect(el("#vaRepeat")).to_contain_text("转回对日")
        fit(page)
        turn.select_option("measured")
        expect(el("#vaRepeat")).to_contain_text("至少 160 s")
        fit(page)
        el("#vaTest-blocks").select_option("1")
        expect(turn).to_be_hidden()
        expect(turn).to_be_disabled()
        el("#vaTest-blocks").select_option("2")
        expect(turn).to_have_value("measured")
    el("#vaTest-sun").select_option("step")
    expect(el("#vaRepeat")).to_contain_text("8°")
    assert el("#vaTest-lead").is_visible() == ("eclipse_lead_s" in cfg)
    el("#vaTest-charge").fill("49")
    for mode in ("energyTrain", "joint", "energy"):
        el("#vaMode").select_option(mode)
        expect(el("#vaExpertA")).to_be_disabled()
        assert el("#vaJoint").is_visible() == (mode == "energyTrain")
        assert el("#vaTest-charge").is_visible() == (mode != "joint")
        fit(page)
    expect(el("#vaTest-charge")).to_have_value("49")
    expect(el("#vaTest-sun")).to_have_value("step")
    el("#vaTest-windows").select_option("dense")
    el("#vaTest-first").fill("3600")
    el("#vaTest-spacing").fill("180")
    assert not el("#repeat").evaluate("f=>f.checkValidity()")
    el("#vaTest-windows").select_option("normal")
    el("#vaTest-phase").select_option("seed")
    assert el("#repeat").evaluate("f=>f.checkValidity()")
    el("#vaRepeat summary").click()
    original_scope = el("#vaScope").input_value()
    el("#vaScope").select_option("all")
    expect(el("#vaReport table.vaCompare")).to_be_visible()
    expect(el("#vaMore")).to_be_hidden()
    if any(
        c[k]["stopped"] for c in cases for k in ("energy", "joint", "rule", "fixed")
    ):
        expect(el("#vaScopeNote")).to_contain_text("提前耗尽")
    compare = el("#vaReport tbody tr")
    for idx, key in enumerate(("rule", "fixed", "joint", "energy")):

        def cell(name):
            return compare.filter(has_text=name).locator("td").nth(idx).inner_text()

        results = [c[key] for c in cases]
        n = len(results)
        completed = sum(r["full_deliveries"] for r in results)
        tasks = n * len(report["mission"]["target_epochs_s"])
        assert cell("完整交付") == f"{completed}/{tasks}"
        assert float(cell("交付率")[:-1]) == pytest.approx(
            100 * completed / tasks, abs=0.05001
        )
        assert cell("全程达标") == f"{sum(r['success'] for r in results)}/{n}"
        assert cell("低于 25%") == f"{sum(r['min_soc'] < 0.25 for r in results)}/{n}"
        assert cell("电量耗尽") == f"{sum(r['stopped'] for r in results)}/{n}"
        assert float(cell("最低电量")[:-1]) == pytest.approx(
            100 * min(r["min_soc"] for r in results), abs=0.05001
        )
        for label, metric, tol in (
            ("调姿 (s)", "slew_s", 0.05001),
            ("姿控 (Wh)", "attitude_wh", 0.000501),
            ("累计奖励", "score", 0.00501),
        ):
            assert float(cell(label)) == pytest.approx(
                sum(r[metric] for r in results) / n, abs=tol
            )
    fit(page)
    el("#vaScope").select_option(original_scope)
    expect(el("#vaMore")).to_be_visible()
    expect(el("#vaReport table.vaCompare")).to_have_count(0)
    if len(cases) > 1:
        expect(el("#vaScope")).to_have_value("batch")
        minimum = el("#vaReport tbody tr").filter(has_text="全批最低电量")
        for idx, arm in enumerate(["joint", "energy"]):
            expected = min(c[arm]["min_soc"] for c in cases)
            assert float(
                minimum.locator("td").nth(idx).inner_text().rstrip("%")
            ) == pytest.approx(100 * expected, abs=0.00501)
        el("#vaScope").select_option("case")
        el("#vaSeed").select_option(str(seed))
        el("#vaTrack").wait_for()
    el("#vaDetail summary").click()
    with ZipFile(file) as z:
        current = json.loads(z.read(f"{seed}/energy.json"))
        for ref in ("fixed", "rule", "joint"):
            reference = json.loads(z.read(f"{seed}/{ref}.json"))
            el("#vaAgainst").select_option(ref)
            el("#vaTrack").wait_for()
            rows = el("#vaReport tbody tr")
            for idx, arm in enumerate((ref, "energy")):

                def reading(title):
                    value = (
                        rows.filter(has_text=title).locator("td").nth(idx).inner_text()
                    )
                    return float(value.rstrip("%"))

                m = selected[arm]
                assert reading("影像交付率") == pytest.approx(
                    m["full_deliveries"]
                    / len(report["mission"]["target_epochs_s"])
                    * 100,
                    abs=0.051,
                )
                assert reading("累计奖励") == pytest.approx(m["score"], abs=0.00501)
                assert reading("累计调姿") == m["slew_s"]
                assert reading("姿控用电") == pytest.approx(
                    m["attitude_wh"], abs=0.000051
                )
                assert reading("最低电量") == pytest.approx(
                    m["min_soc"] * 100, abs=0.00501
                )
                f = (reference, current)[idx]["frames"]
                mark = min(range(len(f)), key=lambda i: f[i]["soc"])
                if m["stopped"]:
                    assert m["elapsed_s"] == len(f) - 1 and m["end_reason"] == "battery"
                assert (
                    el(f'#vaMarker option[data-frame="{mark}"]')
                    .filter(has_text="最低电量")
                    .count()
                )
            a, b = reference["frames"], current["frames"]
            ids = {0, 1, 39, 40, 41, len(a) - 1, len(b) - 1, mark}
            ids = {i for i in ids if i < max(len(a), len(b))}
            if max(len(a), len(b)) > 7201:
                ids.update((7199, 7200, 7201))
            changes = [
                i
                for i in range(1, len(b))
                if (b[i]["sunlight"] < 1) != (b[i - 1]["sunlight"] < 1)
            ]
            for i in changes:
                name = "入影" if b[i]["sunlight"] < 1 else "出影"
                opt = (
                    el(f'#vaMarker option[data-frame="{i}"]').filter(has_text=name).last
                )
                el("#vaMarker").select_option(opt.get_attribute("value"))
                expect(el("#vaSeek")).to_have_value(str(i))
                ids.update([i - 1, i])
            for title in ("荷电状态（%）", "完整交付（项）", "已结算累计奖励（分）"):
                el("#vaSeries").select_option(label=title)
                for i in sorted(ids):
                    el("#vaSeek").fill(str(i))
                    expect(el("#vaNow")).to_have_text(str(i) + " s")
                    labels = el("#vaNumbers span").all_inner_texts()
                    for idx, trace in enumerate((reference, current)):
                        frames = trace["frames"]
                        if i >= len(frames):
                            assert "已结束" in labels[idx]
                            continue
                        shown = float(labels[idx].split(" · ")[1].split()[0])
                        if title.startswith("荷电"):
                            assert shown == pytest.approx(
                                100 * frames[i]["soc"], abs=0.00501
                            )
                        elif title.startswith("完整"):
                            assert shown == frames[i]["full_deliveries"]
                        else:
                            # The early terminal action can be shorter than 40 seconds.
                            count = (
                                i // 40
                                if i < len(frames) - 1
                                else len(trace["actions"])
                            )
                            value = (
                                trace["actions"][count - 1]["cumulative"]
                                if count
                                else 0
                            )
                            table_value = (
                                el("#vaActions tbody tr")
                                .last.locator("td")
                                .nth(idx)
                                .inner_text()
                            )
                            assert shown == pytest.approx(value, abs=0.000501)
                            assert float(table_value) == pytest.approx(
                                value, abs=0.000501
                            )
            el("#vaSeries").select_option("9")
            fit(page)
    choice = el('#vaMarker option[value^="plan-"]')
    if choice.count():
        first = choice.first
        el("#vaMarker").select_option(first.get_attribute("value"))
        expect(el("#vaDetail")).to_contain_text(
            "下个决策时刻" if "暂缓对地调姿" in first.inner_text() else "预估收益差"
        )
    holds = [
        a["seconds"]
        for a in current["actions"]
        if a["arbitration"]["energy"].get("return_reserve")
    ]
    applied = [
        v["seconds"]
        for a in current["actions"]
        for v in a["arbitration"]["attitude"]
        if v.get("sun_step", {}).get("applied")
    ]
    if applied:
        shadow = [
            v["seconds"]
            for a in current["actions"]
            if a["observation"][10] <= 0
            for v in a["arbitration"]["attitude"]
            if v.get("sun_step", {}).get("applied")
        ]
        assert early or not shadow
        decision = (shadow or applied)[0]
        el("#vaMarker").select_option("sun-" + str(decision))
        motor = next(
            (
                f
                for f in current["frames"]
                if f.get("request_s") is not None
                and decision < f["request_s"] <= decision + 4
            ),
            None,
        )
        effect = motor["seconds"] if motor else decision + 1
        expect(el("#vaSeek")).to_have_value(str(effect))
        expect(el("#vaDetail")).to_contain_text("8°")
        expect(el("#vaDetail")).to_contain_text(f"{decision} s 决策")
        if shadow:
            expect(el("#vaDetail")).to_contain_text("地影内太阳阵背光")
        if motor:
            expect(el("#vaDetail")).to_contain_text(
                f"来自 {motor['request_s']:g} s 的指令"
            )
            assert effect == decision + 2
            for k, value in enumerate(motor["motor_nm"]):
                el("#vaSeries").select_option(label=f"{k + 1} 号轮力矩（N·m）")
                cell = el("#vaNumbers span").last.inner_text()
                assert float(cell.split(" · ")[1].split()[0]) == pytest.approx(
                    value, abs=0.00000501
                )
            el("#vaSeries").select_option("9")
        el("#vaSeek").fill(str(decision + 1))
        expect(el("#vaDetail")).to_contain_text("尚未执行这次起转指令")
        fit(page)
    if holds:
        op = choice.filter(has_text="暂缓对地调姿").first
        el("#vaMarker").select_option(op.get_attribute("value"))
        expect(el("#vaSeek")).to_have_value(str(holds[0] + 1))
        expect(el("#vaDetail")).to_contain_text("下个决策时刻")
    for a in current["actions"]:
        hold = a["arbitration"]["energy"].get("return_reserve", {})
        risk = hold.get("recovery")
        if risk and not risk["carried"]:
            assert current_drive or cfg["turn_budget"] == "recovery"
            el("#vaMarker").select_option("plan-" + str(a["seconds"] // 40))
            expect(el("#vaSeek")).to_have_value(str(a["seconds"] + 1))
            expect(el("#vaDetail")).to_contain_text("额外加速许可")
            if current_drive:
                expect(el("#vaDetail")).to_contain_text(
                    f"最近 10 次中有 {risk['restricted_steps']} 次受限"
                )
            expect(el("#vaDetail")).to_contain_text("23.2 W")
            expect(el("#vaDetail")).to_contain_text("预计出影电量")
            fit(page)
            break
    measured = [
        (a["seconds"], a["arbitration"]["energy"]["turn_estimate"])
        for a in current["actions"]
        if "turn_estimate" in a["arbitration"]["energy"]
    ]
    for when, turn_info in measured[:2]:
        el("#vaSeek").fill(str(when + 1))
        expect(el("#vaDetail")).to_contain_text("对日偏角变化率")
        seconds = round(turn_info["budget_s"], 1)
        expect(el("#vaDetail")).to_contain_text(f"预留 {seconds:g} s")
        fit(page)
    el("#vaSeek").fill("1")
    el("#vaNext").click()
    expect(el("#vaSeek")).to_have_value("2")
    el("#vaBack").click()
    el("#vaRules summary").click()
    expect(el("#vaRules")).to_contain_text("58%")
    fit(page)
    page.reload()
    el("#vaTrack").wait_for()
    expect(el("#vaSeed")).to_have_value(str(seed))
    expect(el("#vaSeries")).to_have_value("9")
    expect(el("#vaSeek")).to_have_value("1")
    fit(page)


def check_hierarchy(page, d, trace, reference):
    from playwright.sync_api import expect

    el = page.locator
    joint = d.get("joint")
    expect(el("#vaMode")).to_have_value("joint" if joint else "hierarchy")
    expect(el("#vaAgainst")).to_have_value("hierarchy" if joint else "ppo")
    expected_arms = ["ppo", "rule"]
    if joint:
        expected_arms.insert(0, "hierarchy")
        expect(el("#vaExpertC")).to_be_disabled()
        expect(el("#vaSummary")).to_contain_text(
            "独立复评" if joint["source"] else "训练后初评"
        )
        expect(el("#scoreLabel")).to_contain_text("协同训练净收益")
        expect(el("#hint")).to_contain_text("当前样本调姿时间")
        case = d["cases"][-1]
        for name, key, decimals, suffix in (
            ("调姿时间", "slew_s", 2, " s"),
            ("姿控用电", "attitude_wh", 4, " Wh"),
        ):
            delta = case["joint"][key] - case["hierarchy"][key]
            val = f"{abs(delta):.{decimals}f}".rstrip("0").rstrip(".")
            change = (
                "持平"
                if val == "0"
                else ("减少 " if delta < 0 else "增加 ") + val + suffix
            )
            expect(el("#hint")).to_contain_text(name + change)
        expect(el("#summary")).to_contain_text(str(joint["training_seed"]))
        expect(el("#vaRules")).to_contain_text("复评累计奖励不含")
        el("#vaMode").select_option("jointTrain")
        expect(el("#vaJointSeed")).to_be_enabled()
        expect(el("#evaluate")).to_have_text("训练并初评")
        fit(page)
        el("#vaMode").select_option("joint")
        expect(el("#vaJointSeed")).to_be_disabled()
        expect(el("#evaluate")).to_have_text("复评已存策略")
        el("#vaAgainst").select_option("ppo")
        expect(el("#vaNumbers span").first).to_contain_text("原 PPO")
        expect(el("#hint")).to_contain_text("对照原 PPO")
        el("#vaAgainst").select_option("hierarchy")
        expect(el("#vaNumbers span").first).to_contain_text("原分层")
    assert (
        el("#vaAgainst option").evaluate_all("opts=>opts.map(o=>o.value)")
        == expected_arms
    )
    el("#vaModels summary").click()
    experts = d["hierarchy"]["experts"]
    for s, info in experts.items():
        expect(el("#vaExpert" + s)).to_have_value(info["id"])
    links = el("#vaRules .vaSources a")
    assert [a.get_attribute("href") for a in links.all()] == [
        "?archive=" + experts[s]["id"] for s in "ABCDE"
    ] + ["?archive=" + d["policy_source"]]
    fit(page)
    el("#vaMode").select_option("single")
    expect(el("#vaExpertA")).to_be_disabled()
    el("#vaMode").select_option("hierarchy")
    el("#vaExpertA").select_option("")
    assert not el("#repeat").evaluate("form=>form.checkValidity()")
    el("#vaExpertA").select_option(experts["A"]["id"])
    assert el("#repeat").evaluate("form=>form.checkValidity()")
    if joint:
        el("#vaMode").select_option("joint")
        for s, info in experts.items():
            expect(el("#vaExpert" + s)).to_have_value(info["id"])
            expect(el("#vaExpert" + s)).to_be_disabled()
    el("#vaModels summary").click()

    changes = [
        i
        for i, a in enumerate(trace["actions"])
        if a["arbitration"]["mission"] != a["choice"][0]
    ]
    if joint:
        changes = [
            i
            for i, a in enumerate(trace["actions"])
            if a["arbitration"]["joint"]["new_option"]
            or a["arbitration"]["mission"] != a["arbitration"]["joint"]["base"]
        ]
    markers = el('#vaMarker option[value^="plan-"]')
    assert markers.evaluate_all("opts=>opts.map(o=>Number(o.dataset.frame))") == [
        i * 40 + 1 for i in changes
    ]
    el("#vaSeries").select_option("2")
    for i in sorted(
        set(
            changes[:1]
            + changes[-1:]
            + [
                j
                for j in changes
                if j == 7 or trace["actions"][j]["arbitration"]["reason"] == "resume"
            ]
        )
    ):
        el("#vaMarker").select_option(f"plan-{i}")
        frame = i * 40 + 1
        check_frame(page, trace, "F", frame)
        expect(el("#vaDecision")).to_contain_text(f"{i * 40} s")
        if joint:
            step = trace["actions"][i]
            level = step["arbitration"]["joint"]
            if level["tracking"]:
                assert level["base"] == 7 and step["choice"][0] in (5, 6)
                expect(el("#vaDetail")).to_contain_text("协同策略选择")
                expect(el("#vaDecision")).to_contain_text("推迟充电")
            else:
                assert level["base"] == step["choice"][0]
                expect(el("#vaDetail")).to_contain_text("沿用本步分层建议")
                if level["tracking"] is False:
                    expect(el("#vaDecision")).to_contain_text("保留对日充电")
            expect(el("#vaDetail")).to_contain_text(
                ["常规调姿", "时间优先", "节电优先"][level["heads"][1]]
            )
        expect(el("#vaDetail")).to_contain_text(f"姿控决策 {i * 40}–{i * 40 + 4} s")
        if i:
            expect(el("#vaDetail")).to_contain_text(f"来自 {i * 40} s 的指令")
        actual = float(
            el("#vaNumbers span").first.inner_text().split(" · ")[-1].split()[0]
        )
        assert actual == pytest.approx(reference["frames"][frame]["thrust_n"])
        el("#vaNext").click()
        check_frame(page, trace, "F", frame + 1)
        expect(el("#vaDetail")).to_contain_text(f"来自 {frame} s 的指令")
    frames = trace["frames"]
    for n in (0, 1, 281, 7199, 7200):
        el("#vaSeek").fill(str(n))
        el("#vaSeries").select_option(label="累计调姿（s）")
        for span, tr in zip(
            el("#vaNumbers span").all(), (reference, trace), strict=True
        ):
            elapsed = sum(
                f["error_deg"] > 3 or f["rate_dps"] > 0.5
                for f in tr["frames"][1 : n + 1]
            )
            assert float(span.inner_text().split(" · ")[-1].split()[0]) == elapsed
        el("#vaSeries").select_option(label="姿控用电（Wh）")
        value = float(
            el("#vaNumbers span").last.inner_text().split(" · ")[-1].split()[0]
        )
        assert value == pytest.approx(
            sum(sum(f["wheel_w"]) for f in frames[1 : n + 1]) / 3600, abs=5.1e-6
        )
        el("#vaSeries").select_option(label="姿控功率（W）")
        value = float(
            el("#vaNumbers span").last.inner_text().split(" · ")[-1].split()[0]
        )
        assert value == pytest.approx(sum(frames[n]["wheel_w"]), abs=0.00051)
    el("#vaSeries").select_option("0")
    el("#vaAgainst").select_option("rule")
    expect(el("#vaNumbers span").first).to_contain_text("传统规则")
    check_frame(page, trace, "F", 7200)
    fit(page)


def check_resumption(page, trace):
    """Check the actual saved intervals, including the last partially sent product."""
    from playwright.sync_api import expect

    el = page.locator
    for i, a in enumerate(trace["actions"]):
        if a["arbitration"]["reason"] != "resume":
            continue
        if el("#vaSeed").input_value() != str(trace["seed"]):
            el("#vaSeed").select_option(str(trace["seed"]))
            el("#vaTrack").wait_for()
        el("#vaSeries").select_option(label="已下传（MB）")
        el("#vaMarker").select_option(f"plan-{i}")
        start = a["seconds"] + 1
        expect(el("#vaSeek")).to_have_value(str(start))
        expect(el("#vaDecision")).to_contain_text("续传")
        frames = trace["frames"]
        for k in range(start, start + 40):
            if (
                k > start
                and frames[k]["service_w"] == frames[k - 1]["service_w"]
                and frames[k]["full_deliveries"] == frames[k - 1]["full_deliveries"]
            ):
                continue
            el("#vaSeek").fill(str(k))
            val = el("#vaNumbers span").last.inner_text().split(" · ")[-1]
            assert float(val.split()[0]) == pytest.approx(
                frames[k]["delivered_mb"], abs=0.0051
            )
            el("#vaSeries").select_option("2")
            check_frame(page, trace, "F", k)
            el("#vaSeries").select_option(label="已下传（MB）")
        fit(page)
