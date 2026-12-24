# 用途：run v4 rl2 browser 参数：起始归档编号、清单路径及策略选项。输出：工作台运行记录和归档清单。
import asyncio
import time
import sys
from pathlib import Path
from playwright.async_api import async_playwright, expect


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
        await L("#naturalSpan").select_option("week")
        if seed is not None:
            await L("#timingSeed").fill(str(seed))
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
    except Exception as e:
        print(case, seed, str(e)[:400])
    finally:
        await a.close()


async def main(mode="rl2", seeds=(None, 17, 53, 91)):
    async with async_playwright() as pw:
        async with await pw.chromium.launch(
            channel="chrome", args=["--no-proxy-server", "--enable-unsafe-swiftshader"]
        ) as b:
            await asyncio.gather(*(trial(b, c, s, mode) for s in seeds for c in "DE"))


if __name__ == "__main__":
    Path(sys.argv[2]).touch(exist_ok=False)
    asyncio.run(main())
