# 用途：Usage: python scripts/run_v4_rl3_browser.py INITIAL_ARCHIVE NEW_MANIFEST. 参数：起始归档编号、清单路径及策略选项。输出：工作台运行记录和归档清单。
"""Usage: python scripts/run_v4_rl3_browser.py INITIAL_ARCHIVE NEW_MANIFEST."""

import asyncio
import sys
from pathlib import Path
from run_v4_rl2_browser import main

if __name__ == "__main__":
    Path(sys.argv[2]).touch(exist_ok=False)
    asyncio.run(main("rl3", (17, 53, 91)))
