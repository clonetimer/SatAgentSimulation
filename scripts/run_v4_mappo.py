# 用途：Exercise MAPPO from V4. Pass an initial archive and a new output manifest. 参数：起始归档编号、清单路径及策略选项。输出：工作台运行记录和归档清单。
"""Exercise MAPPO from V4. Pass an initial archive and a new output manifest."""

import asyncio
import sys
from pathlib import Path
from playwright.async_api import async_playwright, expect


async def run(b, c):
    source = None
    a = await b.new_page()
    L = a.locator
    a.on("pageerror", lambda e: print("JS", e))
    await a.goto("http://127.0.0.1:8024/assets/workbench-v4.html#" + sys.argv[1])
    for phase, seed in [("train", 127), ("eval", 521)]:
        await L("#fleetOpen").click(timeout=120000)
        await L("#naturalBox summary").first.click()
        await L("#naturalKind").select_option(c)
        await L("#geometryMode").select_option("mappo")
        await expect(L("#naturalSpan")).to_have_value("week")
        await L("#agentPhase").select_option(phase)
        if phase == "eval":
            await expect(L("#agentId")).to_have_value(source)
        await L("#timingSeed").fill(str(seed))
        async with a.expect_response(
            lambda r: r.url.endswith("/formations") and r.request.method == "POST",
            timeout=900000,
        ) as job:
            await L("#naturalRun").click()
        response = await job.value
        if not response.ok:
            raise RuntimeError((response.status, await response.text()))
        m = await response.json()
        source = m["id"]
        print(
            c,
            phase,
            m["id"],
            m["mappo_policy"]["updates"],
            m["mappo_policy"]["decisions"],
        )
        with open(sys.argv[2], "a") as f:
            print(c, phase, m["id"], file=f)
        await expect(L("#history")).to_be_enabled(timeout=120000)
        await expect(L("#timingInfo")).to_contain_text("MAPPO")
        await L("#next").click()
        await expect(L("#viewport canvas")).to_have_attribute("data-seq", "1")
    await a.close()


async def main():
    async with (
        async_playwright() as pw,
        await pw.chromium.launch(
            channel="chrome", args=["--no-proxy-server", "--enable-unsafe-swiftshader"]
        ) as b,
    ):
        await asyncio.gather(run(b, "D"), run(b, "E"))


if __name__ == "__main__":
    Path(sys.argv[2]).touch(exist_ok=False)
    asyncio.run(main())
