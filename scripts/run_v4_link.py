# 用途：V4 MAPPO continuation + eval. Args: initial archive, new manifest. Append D and E lifetime model IDs for a separate RL3 baseline batch. 参数：起始归档编号、清单路径及策略选项。输出：工作台运行记录和归档清单。
"""V4 MAPPO continuation + eval. Args: initial archive, new manifest. Append D and E lifetime model IDs for a separate RL3 baseline batch."""

import asyncio
import sys
from pathlib import Path
from playwright.async_api import async_playwright, expect


async def run(b, c, phase, seed, source, mode="local", retries=12):

    a = await b.new_page()
    L = a.locator
    a.on("pageerror", lambda e: print("JS", e))
    await a.goto("http://127.0.0.1:8024/assets/workbench-v4.html#" + sys.argv[1])
    try:
        await L("#fleetOpen").click(timeout=120000)
        await L("#naturalBox summary").first.click()
        await L("#naturalKind").select_option(c)
        if mode == "life":
            await L("#geometryMode").select_option("life")
            await L("#lifeModel").fill(source)
        else:
            await L("#geometryMode").select_option("mappo")
            await expect(L("#naturalSpan")).to_have_value("week")
            await L("#agentPhase").select_option(phase)
            if phase != "train":
                await L("#agentId").fill(source)
            await L("#agents details summary").click()
            await L("#linkMode").select_option(mode)
            for name, value in [
                ("linkDelay", "10"),
                ("linkLoss", "10"),
                ("linkOutage", "600"),
            ]:
                await L("#" + name).fill(value)
        print("start", c, phase, seed, mode)
        await L("#timingSeed").fill(str(seed))
        async with a.expect_response(
            lambda r: r.url.endswith("/formations") and r.request.method == "POST",
            timeout=900000,
        ) as job:
            await L("#naturalRun").click()
        response = await job.value
        if response.status == 409 and retries:
            await a.close()
            await asyncio.sleep(20)
            return await run(b, c, phase, seed, source, mode, retries - 1)
        if not response.ok:
            raise RuntimeError((response.status, await response.text()))
        m = await response.json()
        source = m["id"]
        print(
            c,
            phase,
            m["id"],
            m.get("mappo_policy", {}).get("updates"),
            m.get("mappo_policy", {}).get("decisions"),
        )
        with open(sys.argv[2], "a") as f:
            print(c, seed, m["id"], file=f)
        await expect(L("#history")).to_be_enabled(timeout=120000)
        await expect(L("#timingInfo")).to_contain_text(
            "MAPPO" if mode != "life" else "冻结评估"
        )
        await L("#next").click()
        await expect(L("#viewport canvas")).to_have_attribute("data-seq", "1")
        return m["id"]
    finally:
        await a.close()


async def main():
    async with (
        async_playwright() as pw,
        await pw.chromium.launch(
            channel="chrome", args=["--no-proxy-server", "--enable-unsafe-swiftshader"]
        ) as b,
    ):
        if sys.argv[3:] == ["--direct"]:

            async def trial(c):
                model = await run(b, c, "train", 127, None, "direct")
                await asyncio.gather(
                    *(
                        run(b, c, "eval", seed, model, "direct")
                        for seed in (823, 947, 1087)
                    )
                )

            await asyncio.gather(trial("D"), trial("E"))
            return
        # --autonomous D_MODEL E_MODEL uses the frozen continuation checkpoints.
        if len(sys.argv) == 6 and sys.argv[3] == "--autonomous":
            await asyncio.gather(
                *(
                    run(b, c, "eval", seed, source, "autonomous")
                    for c, source in zip("DE", sys.argv[4:], strict=True)
                    for seed in (823, 947, 1087)
                )
            )
            return
        if len(sys.argv) > 3:
            # Pair the two locally trained RL3 lifetime models with the same seeds.
            await asyncio.gather(
                *(
                    run(b, c, "eval", s, model, "life")
                    for c, model in zip("DE", sys.argv[3:5], strict=True)
                    for s in (823, 947, 1087)
                )
            )
            return

        async def group(c):
            parent = next(
                line.split()[2]
                for line in Path("docs/engineering/formation-mappo-runs.txt")
                .read_text()
                .splitlines()
                if line.startswith(c + " train ")
            )
            trained = await run(b, c, "resume", 743, parent)
            await asyncio.gather(
                *(run(b, c, "eval", s, trained) for s in (823, 947, 1087))
            )

        await asyncio.gather(*(group(c) for c in "DE"))


if __name__ == "__main__":
    Path(sys.argv[2]).touch(exist_ok=False)
    asyncio.run(main())
