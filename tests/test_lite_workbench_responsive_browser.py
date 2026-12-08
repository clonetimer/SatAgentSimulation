from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from sat_sim.api import create_app


def test_lite_workbench_homepage_adapts_to_desktop_tablet_and_mobile(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    executable = os.environ.get("SAT_SIM_BROWSER_EXECUTABLE")
    if not executable or not Path(executable).is_file():
        pytest.skip("Set SAT_SIM_BROWSER_EXECUTABLE to the installed Chromium executable")

    app = create_app(
        runs_root=tmp_path / "runs",
        artifacts_root=tmp_path / "artifacts",
        embedded_worker=False,
        auth_mode="disabled",
    )
    with TestClient(app) as client, playwright.sync_playwright() as pw:
        response = client.get("/assets/workbench-v2.html")
        assert response.status_code == 200
        html = response.text.replace(
            '<html lang="zh-CN">',
            '<html lang="zh-CN"><head><base href="http://127.0.0.1/assets/"></head>',
            1,
        )
        browser = pw.chromium.launch(
            headless=True,
            executable_path=executable,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="zh-CN")
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            def proxy(route):
                request = route.request
                parsed = urlsplit(request.url)
                proxied = client.request(
                    request.method,
                    parsed.path + ("?" + parsed.query if parsed.query else ""),
                    content=request.post_data_buffer,
                    headers={
                        key: value for key, value in request.headers.items()
                        if key.lower() in ("authorization", "content-type", "accept")
                    },
                )
                route.fulfill(
                    status=proxied.status_code,
                    body=proxied.content,
                    headers={
                        key: value for key, value in proxied.headers.items()
                        if key.lower() in ("content-type", "cache-control", "location")
                    },
                )

            page.route("http://127.0.0.1/**", proxy)
            page.set_default_timeout(15000)
            page.set_content(html, wait_until="domcontentloaded")
            page.wait_for_function(
                """() => {
                    const image = document.querySelector('#craft');
                    const callouts = document.querySelector('#wholeCraftCallouts');
                    return image && image.complete && image.naturalWidth > 0
                        && callouts && !callouts.hidden;
                }""",
                timeout=20000,
            )

            for width, height in (
                (1920, 1080),
                (1440, 900),
                (1280, 800),
                (1024, 768),
                (768, 1024),
                (390, 844),
            ):
                page.set_viewport_size({"width": width, "height": height})
                page.evaluate(
                    "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
                )
                metrics = page.evaluate(
                    """() => {
                        const rect = selector => {
                            const r = document.querySelector(selector).getBoundingClientRect();
                            return {x:r.x, y:r.y, width:r.width, height:r.height,
                                    right:r.right, bottom:r.bottom};
                        };
                        return {
                            viewportWidth: window.innerWidth,
                            documentWidth: document.documentElement.scrollWidth,
                            main: rect('main'),
                            overview: rect('#wholeOverview'),
                            stage: rect('#wholeCraftStage'),
                            image: rect('#craft'),
                            callouts: rect('#wholeCraftCallouts'),
                            inspector: rect('#inspector'),
                        };
                    }"""
                )
                assert metrics["documentWidth"] <= metrics["viewportWidth"] + 1, (width, metrics)
                assert metrics["main"]["width"] >= width * 0.95, (width, metrics)
                assert metrics["stage"]["width"] > 0 and metrics["stage"]["height"] > 0, (width, metrics)
                for layer in ("image", "callouts"):
                    assert abs(metrics[layer]["x"] - metrics["stage"]["x"]) <= 1, (width, metrics)
                    assert abs(metrics[layer]["y"] - metrics["stage"]["y"]) <= 1, (width, metrics)
                    assert abs(metrics[layer]["width"] - metrics["stage"]["width"]) <= 1, (width, metrics)
                    assert abs(metrics[layer]["height"] - metrics["stage"]["height"]) <= 1, (width, metrics)

                if width > 900:
                    assert metrics["inspector"]["x"] > metrics["stage"]["x"], (width, metrics)
                    assert metrics["overview"]["height"] >= height * 0.65, (width, metrics)
                else:
                    assert abs(metrics["inspector"]["x"] - metrics["stage"]["x"]) <= 1, (width, metrics)
                    assert metrics["inspector"]["y"] >= metrics["stage"]["bottom"] - 1, (width, metrics)

            assert not errors, errors
        finally:
            browser.close()
