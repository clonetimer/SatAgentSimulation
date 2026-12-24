# 用途：run v4 lifetime 参数：起始归档编号、清单路径及策略选项。输出：工作台运行记录和归档清单。
import asyncio
import time
import sys
from pathlib import Path
from playwright.async_api import async_playwright, expect


models = {}


async def trial(b, case, seed, mode="rl2"):
    a = await b.new_page()
    try:
        L = a.locator
        a.on("pageerror", lambda e: print("JS", str(e)[:180]))
        await a.goto(
            "http://127.0.0.1:8024/assets/workbench-v4.html#" + sys.argv[1],
            timeout=120000,
        )
        await L("#fleetOpen").click(timeout=90000)
        await L("#naturalBox summary").first.click()
        await L("#naturalKind").select_option(case)
        await L("#geometryMode").select_option(mode if seed is not None else "safe")
        await expect(L("#naturalSpan")).to_have_value("week")
        if seed is not None:
            await L("#timingSeed").fill(str(seed))
        if mode == "life":
            if case not in models:
                ids = [
                    line.split()[2]
                    for line in Path("docs/engineering/formation-rl3-runs.txt")
                    .read_text()
                    .splitlines()[-6:]
                    if line.startswith(case)
                ]
                await L("#lifeFields summary").click()
                await L("#sources").fill(",".join(ids))
                async with a.expect_response(
                    lambda r: r.url.endswith("/life/train"), timeout=120000
                ) as pending:
                    await L("#fitLife").click()
                resp = await pending.value
                if not resp.ok:
                    raise RuntimeError(await resp.text())
                models[case] = (await resp.json())["id"]
                print(case, models[case])
                await expect(L("#lifeModel")).to_have_value(models[case])
                await L("#lifeFields summary").click()
            else:
                await L("#lifeModel").fill(models[case])
        async with a.expect_response(
            lambda r: r.url.endswith("/formations") and r.request.method == "POST",
            timeout=3600000,
        ) as res:
            await L("#naturalRun").click()
            print("start", case, seed, time.time())
        r = await res.value
        if not r.ok:
            raise RuntimeError((r.status, (await r.text())[:500]))
        m = await r.json()
        print("finished", case, seed, m["id"], m["frame_count"], time.time())
        with open(sys.argv[2], "a") as f:
            print(case, seed, m["id"], file=f)
        await expect(L("#history")).to_be_enabled(timeout=240000)
        await expect(L("#timingInfo")).to_be_visible(timeout=60000)
        await L("#next").click()
        await expect(L("#viewport canvas")).to_have_attribute(
            "data-seq", "1", timeout=60000
        )
        print("replay", case, seed, await L("#timingInfo").inner_text())
    finally:
        await a.close()


async def main(mode="rl2", seeds=(None, 17, 53, 91)):
    async with async_playwright() as pw:
        async with await pw.chromium.launch(
            channel="chrome", args=["--no-proxy-server", "--enable-unsafe-swiftshader"]
        ) as b:
            first = [asyncio.create_task(trial(b, c, 211, "life")) for c in "DE"]
            while len(models) < 2:
                await asyncio.sleep(0.5)
                for t in first:
                    if t.done():
                        t.result()
            await asyncio.gather(
                *first, *(trial(b, c, s, "life") for s in [307, 419] for c in "DE")
            )


if __name__ == "__main__":
    Path(sys.argv[2]).touch(exist_ok=False)
    asyncio.run(main())
