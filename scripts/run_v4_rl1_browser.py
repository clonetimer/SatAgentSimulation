# 用途：Create 25 local V4 archives. Pass an existing small V4 archive ID and a fresh manifest path. 参数：起始归档编号、清单路径及策略选项。输出：工作台运行记录和归档清单。
"""Create 25 local V4 archives. Pass an existing small V4 archive ID and a fresh manifest path."""

import sys
from playwright.sync_api import sync_playwright, expect
from pathlib import Path
import json

with (
    sync_playwright() as pw,
    pw.chromium.launch(
        channel="chrome", args=["--no-proxy-server", "--enable-unsafe-swiftshader"]
    ) as b,
):
    a = b.new_page()
    a.set_default_timeout(20000)
    L = a.locator
    a.on("pageerror", lambda e: print("ERROR", str(e)[:200]))
    url = "http://127.0.0.1:8024/assets/workbench-v4.html#"
    manifest = Path(sys.argv[2])
    manifest.touch(exist_ok=False)
    a.goto(url + sys.argv[1])
    expect(L("#fleetOpen")).to_be_enabled(timeout=60000)
    import random

    for seed in [17, 53, 91, 129, 173]:
        models = {}
        delta = random.Random(seed + 1000).uniform(0.000025, 0.000055)
        for method, mode in [
            ("q", "train"),
            ("ppo", "train"),
            ("base", "test"),
            ("q", "test"),
            ("ppo", "test"),
        ]:
            L("#fleetOpen").click()
            L("#fleetControl").select_option("rl")
            L("#fleetCount").fill("2")
            L("#fleetDuration").fill("600")
            L("#fleetStep").fill("5")
            L("#fleetGravity").select_option("j2")
            L("#rlMethod").select_option(method)
            L("#rlTask").select_option("precision")
            if mode == "train":
                L("#rlMode").select_option("train")
                L("#rlEpisodes").fill("8")
                L("#rlSeed").fill(str(seed))
            elif method != "base":
                L("#rlMode").select_option("load")
                L("#rlId").fill(models[method])
            if not L("#layoutGroup").evaluate("x=>x.open"):
                L("#layoutGroup summary").click()
            with a.expect_response("**/formations/layout") as gen:
                L("#generate").click()

            expect(L("#fleetList>details")).to_have_count(2)
            L("#fleetList>details").nth(1).locator("summary").click()
            angle = L("#fleetList [name=phase_deg]").nth(1)
            angle.fill(
                str(
                    float(gen.value.json()[1]["phase_deg"])
                    + (0.00004 if mode == "train" else delta)
                )
            )
            with a.expect_response(
                lambda r: r.url.endswith("/formations") and r.request.method == "POST",
                timeout=60000,
            ) as res:
                L("#fleetRun").click()
            r = res.value
            if not r.ok:
                raise RuntimeError(r.text()[:500])
            meta = r.json()
            if mode == "train":
                models[method] = meta["id"]
            print(seed, method, mode, meta["id"])
            expect(L("#history")).to_be_enabled(timeout=60000)
            expect(L("#viewport canvas")).to_have_attribute("data-members", "2")
            L("#next").click()
            expect(L("#viewport canvas")).to_have_attribute(
                "data-seq", "1", timeout=30000
            )
            if not L("#rlReplay").evaluate("x=>x.open"):
                L("#rlReplay summary").click()

            L("#cursor").fill("120")
            expect(L("#viewport canvas")).to_have_attribute("data-seq", "120")
            old = L("#rlReplay").inner_text()
            assert "累计" in old
            a.goto(url + meta["id"])
            a.reload()
            expect(L("#history")).to_be_enabled(timeout=60000)
            L("#cursor").fill("120")
            expect(L("#viewport canvas")).to_have_attribute("data-seq", "120")
            if not L("#rlReplay").evaluate("x=>x.open"):
                L("#rlReplay summary").click()
            assert L("#rlReplay").inner_text() == old
            with manifest.open("a", encoding="utf-8") as out:
                print(
                    json.dumps([seed, method, mode, meta["id"], delta, old]), file=out
                )
