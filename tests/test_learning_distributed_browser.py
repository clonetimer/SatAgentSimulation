"""Read-only acceptance against one V5 P5.2 training or frozen replay URL."""

import json
import os
from urllib.parse import parse_qs, urlsplit

import pytest


def _check_decision(page, record, i):
    frame = record["frames"][i]
    decision = frame["decision"]
    assert float(page.locator("#clock").inner_text().split()[0]) == frame["seconds"]
    assert page.locator("#agentPlans strong").all_text_contents() == [
        n + " 星" for n in decision["order"]
    ]
    start = record["frames"][i - 1]["seconds"]
    assert (
        page.locator("#reservation")
        .inner_text()
        .startswith(f"{start:g}–{frame['seconds']:g} s")
    )
    notes = page.locator("#agentPlans li").all_text_contents()
    for n, note in zip(decision["order"], notes, strict=True):
        history = record["members"][n]["frames"]
        f = history[i]
        if f["decision"]["index"] == 1 and not f["downlinked_mbit"]:
            assert "尝试发送" in note and f"待传 {f['storage_mbit']:g} Mbit" in note
            if history[i - 1]["visible"] and not f["visible"]:
                assert "帧末地面站已不可见" in note
        if history[i]["decision"]["forecast"]["reason"] == "low_soc":
            before = history[i - 1]
            assert before["soc"] < 0.35 and "低于 35%" in note
            if before["storage_mbit"]:
                assert f"待传 {before['storage_mbit']:g} Mbit" in note
    summary = page.locator("#radio").inner_text()
    assert f"{decision['payload_bytes']} 字节" in summary
    if decision["radio"]:
        assert decision["radio"] + " 星获下传权" in summary
        sender = decision["radio"]
        local = record["members"][sender]["frames"][i]
        if local["decision"].get("delivery") and local["target"]:
            service = decision["service"]
            required = service["queued_mbit"] + service["image_mbit"]
            note = notes[decision["order"].index(sender)]
            assert "先观测，推迟下传" in note and local["target"] in note
            assert f"后续接收容量 {service['after_pass_mbit']:g} Mbit" in note
            assert f"含本次影像需 {required:g} Mbit" in note
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    for n, line in zip(
        record["members"], page.locator("#readout tr").all(), strict=True
    ):
        f = record["members"][n]["frames"][i]
        assert line.locator("td:first-child").inner_text() == n
        sent, pending, soc = line.locator("span:first-child").all_text_contents()[2:]
        assert float(sent) == f["total_downlinked_mbit"]
        assert float(pending) == f["storage_mbit"]
        assert float(soc.rstrip("%")) == pytest.approx(100 * f["soc"], abs=0.05001)


def _check_jump(page, record, locator, matches):
    steps = [
        i
        for i in range(1, len(record["frames"]))
        if matches([m["frames"][i]["decision"] for m in record["members"].values()])
    ]
    page.locator("#moment").press("Home")
    button = page.locator(locator)
    assert bool(steps) == button.is_visible()
    for i in steps[:2]:
        button.click()
        _check_decision(page, record, i)


def _check_policy_change(page, case):
    jump = page.locator("#jumpChange")
    note = page.locator("#changeNote")
    first, trained = (
        case["original" if "delivery" in case else "initial"],
        case["learned"],
    )

    def command(f):
        return f["action"], f["target"], f["decision"].get("partition")

    for i in range(1, len(trained["frames"])):
        start = trained["frames"][i - 1]["seconds"]
        assert first["frames"][i - 1]["seconds"] == start
        changed = [
            n
            for n, m in trained["members"].items()
            if command(m["frames"][i]) != command(first["members"][n]["frames"][i])
        ]
        if not changed:
            continue
        assert jump.is_visible() and f"{start:g} s" in jump.inner_text()
        jump.click()
        end = trained["frames"][i]["seconds"]
        assert float(page.locator("#clock").inner_text().split()[0]) == end
        assert note.is_visible()
        assert all(n + " 星" in note.inner_text() for n in changed)
        assert "→" in note.inner_text()
        prior = first["frames"][i]["seconds"]
        if prior != end:
            label = "原策略" if "delivery" in case else "训练前"
            assert f"{label}帧末 {prior:g} s" in note.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator("#moment").press("Home")
        assert note.is_hidden()
        return
    assert not jump.is_visible() and note.is_visible()
    assert "动作相同" in note.inner_text()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_V5_REPLAY_URL"), reason="opt-in V5 replay URL"
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_distributed_replay(width):
    playwright = pytest.importorskip("playwright.sync_api")
    address = os.environ["SAT_SIM_V5_REPLAY_URL"]
    query = parse_qs(urlsplit(address).query)
    archive = query["archive"][0]
    with (
        playwright.sync_playwright() as pw,
        pw.chromium.launch(
            channel=os.environ.get("SAT_SIM_BROWSER_CHANNEL")
        ) as browser,
    ):
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.set_default_timeout(90000)
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.goto(address)
        page.locator("#history:enabled").wait_for()
        assert page.locator("#history").input_value() == archive
        assert page.locator("#task").input_value() == "distributed"
        assert page.locator("#course").is_hidden()
        with page.expect_download() as download:
            page.locator("#download").click()
        data = json.loads(download.value.path().read_text(encoding="utf8"))
        assert data["id"] == archive
        picked = page.locator("#history option:checked")
        heading = picked.evaluate("o=>o.parentElement.label")
        assert "P5.2" in heading
        if data.get("delivery"):
            assert (
                "交付优化" in heading
                and f"交付优化 {data['seed']}" in picked.text_content()
            )
        elif "benchmark" in data:
            assert (
                "优化基准" in heading
                and f"基准 {data['seed']}" in picked.text_content()
            )
        elif "policy_source" in data:
            assert "复评" in heading and f"复评 {data['seed']}" in picked.text_content()
        else:
            assert "训练" in heading
        origin = data.get("training_seed", data["seed"])
        assert f"训练 {origin}" in picked.text_content()
        assert page.locator("#history").evaluate(
            "s=>s.length===new Set(Array.from(s.options,o=>o.value)).size"
        )
        assert page.locator("#fleetSize").input_value() == str(data["fleet_size"])
        assert page.locator("#compareBox").is_visible() == (
            "initial" in data or "benchmark" in data
        )
        assert page.locator("#solverReport").is_visible() == ("benchmark" in data)
        if "benchmark" in data:
            delivery = bool(data.get("delivery"))
            assert page.locator("#solverMode").input_value() == (
                "delivery" if delivery else "solve"
            )
            assert page.locator("#against option").count() == 4 + int(delivery)
            expected = query.get("compare", ["original" if delivery else "baseline"])[0]
            assert page.locator("#against").input_value() == expected
            if delivery:
                samples = [data, *data["holdouts"]]
                _check_delivery(
                    page, samples[int(page.locator("#sample").input_value())]
                )
            else:
                assert page.locator("#deliveryDetail").is_hidden()
            page.locator("#against").select_option("baseline")
        if "initial" in data and query.get("compare") == ["initial"]:
            assert page.locator("#against").input_value() == "initial"
            if "t" in query and "sample" in query:
                assert float(page.locator("#clock").inner_text().split()[0]) == float(
                    query["t"][0]
                )
            page.locator("#against").select_option("baseline")
        assert page.locator("#jumpChange").is_hidden()
        assert page.locator("#changeNote").is_hidden()
        if "policy_source" not in data:
            assert page.locator("#newSeed").input_value() == str(
                (data["seed"] + 2000) % 1000001
            )
        samples = [data, *data["holdouts"]]
        seed = int(query.get("sample", [data["seed"]])[0])
        case = samples[int(page.locator("#sample").input_value())]
        assert case["seed"] == seed
        record = case["learned"]
        names = list(record["members"])
        assert page.locator("#jobs tr").count() == len(case["case"]["targets"])
        page.locator("#moment").press("End")
        for n in names:
            page.locator("#socMember").select_option(n)
            labels = page.locator("#chargeValue span").all_text_contents()
            for value, k in zip(labels, ("learned", "baseline"), strict=True):
                f = case[k]["members"][n]["frames"][-1]
                assert float(value) == pytest.approx(100 * f["soc"], abs=0.00501)
        if "initial" in case:
            page.locator("#against").select_option("initial")
            assert page.locator("#socMember").input_value() == names[-1]
            assert (
                float(page.locator("#clock").inner_text().split()[0])
                == data["steps"] * 60
            )
            assert "训练前" in page.locator("#actions").inner_text()
            _check_policy_change(page, case)
        if "benchmark" in case:
            _check_benchmark(page, case, data)
        if not page.locator("#choices").evaluate("e=>e.open"):
            page.locator("#choices summary").click()
        _check_jump(
            page, record, "#jumpRadio", lambda ds: sum(d["valid"][1] for d in ds) > 1
        )
        _check_jump(
            page,
            record,
            "#jumpConflict",
            lambda ds: any("claimed" in d["excluded"].values() for d in ds),
        )
        page.locator("#moment").press("Home")
        for f in record["frames"]:
            if "contacts_closed" in f:
                page.locator("#jumpPlan").click()
                settled = f["contacts_closed"][-1]
                text = page.locator("#budget dd").all_text_contents()
                assert float(text[3].split()[0]) == settled["actual_mbit"]
        page.locator("#ledger summary").click()
        assert page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"
        )
        # Opening a shared link must not substitute the last frame, or the
        # centralized comparison when the sender selected the initial policy.
        index = next(
            (
                i
                for i in range(1, len(record["frames"]))
                if any(
                    m["frames"][i]["decision"]["forecast"]["reason"] == "low_soc"
                    and m["frames"][i - 1]["storage_mbit"]
                    and m["frames"][i - 1]["receiver_open"]
                    for m in record["members"].values()
                )
            ),
            next(
                (
                    i
                    for i, f in enumerate(record["frames"][1:], 1)
                    if f["reward_terms"]["idle_transmission"]
                ),
                1,
            ),
        )
        if case.get("delivery", {}).get("format") == "v5-delivery-2":
            index = next(
                (
                    i
                    for i, f in enumerate(record["frames"][1:], 1)
                    if (radio := f["decision"]["radio"])
                    and record["members"][radio]["frames"][i]["target"]
                    and record["members"][radio]["frames"][i]["decision"].get(
                        "delivery"
                    )
                ),
                index,
            )
        t = record["frames"][index]["seconds"]
        comparison = (
            "initial"
            if "initial" in case
            else "planner"
            if "benchmark" in case
            else "baseline"
        )
        times = sorted(
            {f["seconds"] for k in ("learned", comparison) for f in case[k]["frames"]}
        )
        page.locator("#moment").fill(str(times.index(t)))
        bookmark = parse_qs(urlsplit(page.url).query)
        assert float(bookmark["t"][0]) == t and int(bookmark["sample"][0]) == seed
        page.reload()
        page.locator("#history:enabled").wait_for()
        assert page.locator("#choices").evaluate("e=>e.open")
        assert page.locator("#against").input_value() == comparison
        _check_decision(page, record, index)
        assert not errors


def _check_delivery(page, case):
    info = case["delivery"]
    page.locator("#against").select_option("original")
    _check_policy_change(page, case)
    page.locator("#deliveryHeadline").click()
    rows = page.locator("#deliveryRows tr")
    assert rows.count() == 2
    for i, key in enumerate(("original", "learned")):
        summary = info[key]
        fields = rows.nth(i).locator("td").all_text_contents()
        assert int(fields[1]) == summary["ready_count"]
        assert int(fields[2]) == summary["sent_count"]
        assert fields[3] == f"{summary['high_count']} / {summary['high_total']}"
        assert float(fields[4]) == summary["backlog_mbit"]
    assert page.locator("#jumpWindow").is_visible() == bool(info["window"])
    if info["window"]:
        page.locator("#jumpWindow").click()
        end = info["window"][1]
        prior = max(
            f["seconds"]
            for key in ("original", "learned")
            for f in case[key]["frames"]
            if f["seconds"] <= end
        )
        assert float(page.locator("#clock").inner_text().split()[0]) == prior
    page.locator("#moment").press("End")
    page.locator("#ledger summary").click()
    for col, key in ((4, "original"), (5, "learned")):
        times = {}
        for f in case[key]["frames"]:
            for job in f["completed"]:
                times.setdefault(job, f["seconds"])
        buttons = page.locator(f"#jobs td:nth-child({col}) .completionTime")
        assert buttons.count() == len(times)
        for button in buttons.all():
            desc = button.get_attribute("aria-label")
            job = desc.split(" 星 ")[1].split()[0]
            assert float(button.inner_text().split()[0]) == times[job]
        if times and key == "learned":
            assert [float(v.split()[0]) for v in buttons.all_text_contents()] == sorted(
                times.values()
            )
            buttons.first.click()
            first = min(times.values())
            assert float(page.locator("#clock").inner_text().split()[0]) == first
            assert float(parse_qs(urlsplit(page.url).query)["t"][0]) == first
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator("#ledger summary").click()
    page.locator("#moment").press("End")
    page.locator("#deliveryHeadline").click()


def _check_benchmark(page, case, data):
    batch = data["evaluation"]["optimization"]
    page.locator("#lossDetail summary").click()
    for scope, report in (("case", case["benchmark"]["result"]), ("batch", batch)):
        page.locator("#solverScope").select_option(scope)
        rows = page.locator("#solverRows tr")
        assert rows.count() == len(report["scores"])
        samples = [case] if scope == "case" else [data, *data["holdouts"]]
        note = page.locator("#solverExplain").inner_text()
        any_partial = False
        # Server maps may append a new comparator after the solver. Bind
        # the displayed values by their labels, independently of JSON order.
        labels = {
            "traditional": "传统调度",
            "baseline": "集中式 PPO",
            "learned": "交付优化" if case.get("delivery") else "分布式 PPO",
            "original": "原分布式",
            "planner": "收益方案",
            "volume": "数量方案",
        }
        visible = rows.locator("td:first-child").all_text_contents()
        assert sorted(visible) == sorted(labels[k] for k in report["scores"])
        for key in report["scores"]:
            i = visible.index(labels[key])
            partial = sum(
                160 - size
                for sample in samples
                for unit in sample[key]["members"].values()
                for size in unit["frames"][-1]["buffers"].values()
                if 0 < size < 160
            )
            if partial:
                any_partial = True
                assert f"{round(partial / len(samples), 2):g} Mbit" in note
            cells = rows.nth(i).locator("td").all_text_contents()
            expected = report["scores"][key]
            for j, k in enumerate(("observation", "delivery", "attainment"), 1):
                values = expected[k]
                if values is None:
                    assert cells[j] == "—"
                    continue
                percents = [float(x.rstrip("%")) for x in cells[j].split("～")]
                if not isinstance(values, list):
                    values = [values, values]
                assert [percents[0], percents[-1]] == pytest.approx(
                    [v * 100 for v in values], abs=0.0501
                )
        assert ("未形成完整交付" in note) == any_partial
        assert page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"
        )
    for key in ("traditional", "quantity", "planner"):
        page.locator("#against").select_option(key)
        assert page.locator("#solverScope").input_value() == "batch"
        assert page.locator("#lossDetail").evaluate("e=>e.open")
        name = case["benchmark"]["quantity_plan"] if key == "quantity" else key
        assert page.locator("#against").input_value() == key
        assert (
            float(page.locator("#clock").inner_text().split()[0])
            == case[name]["frames"][-1]["seconds"]
        )
        for i, m in enumerate(case[name]["members"].values()):
            cells = page.locator("#readout tr").nth(i).locator("td")
            for col, k in [(3, "total_downlinked_mbit"), (4, "storage_mbit")]:
                assert (
                    float(cells.nth(col).locator("span").last.text_content())
                    == m["frames"][-1][k]
                )
    page.locator("#solverScope").select_option("case")
