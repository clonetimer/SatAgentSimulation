"""用途为从工作台页面、样例和图像生成独立的中文交互教程。
参数 --output 指定目标文件及目录。
输出为无需网络或本机服务即可打开的单个 HTML 文件。
"""

import argparse
from base64 import b64encode
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "src/sat_sim/web"
SCRIPTS = ("tutorial-samples.js", "tutorial-lessons.js", "workbench-tutorial.js")


def render(web: Path = WEB) -> str:
    def read(name: str) -> str:
        return (web / name).read_text(encoding="utf-8")

    def replace_exactly_once(text: str, pattern: str, value: str) -> str:
        if text.count(pattern) != 1:
            raise ValueError(f"Expected exactly one {pattern!r} in tutorial assets")
        return text.replace(pattern, value)

    page = read("workbench-tutorial.html")
    image = b64encode((web / "workbench-satellite.webp").read_bytes()).decode("ascii")
    css = replace_exactly_once(
        read("workbench-tutorial.css"),
        'url("workbench-satellite.webp")',
        f'url("data:image/webp;base64,{image}")',
    )
    page = replace_exactly_once(
        page, '<link rel="stylesheet" href="workbench-tutorial.css">', f"<style>\n{css}\n</style>"
    )
    # Inline scripts don't honor defer. Preserve dependency order, after the markup.
    scripts = []
    for name in SCRIPTS:
        page = replace_exactly_once(page, f'<script defer src="{name}"></script>', "")
        script = read(name)
        if "</script" in script.lower():
            raise ValueError(f"{name} contains unescaped closing script tags")
        scripts.append(f"<script>\n{script}\n</script>")
    return replace_exactly_once(page, "</body>", "\n".join(scripts) + "\n</body>")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Path to the offline HTML file")
    args = parser.parse_args()
    html = render()
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(html, encoding="utf-8", newline="\n")
    print(args.output)


if __name__ == "__main__":
    main()
