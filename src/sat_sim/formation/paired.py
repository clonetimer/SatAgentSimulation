"""Paired V4 trials, independent native processes with atomic archive publication."""

from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
import multiprocessing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import numpy as np
from .archive import run_archive


def configs(config, batch):
    if config.hold.proactive:
        root = 20261222 if batch < 3 else 20270123
        start = (batch % 3) * 10
        for seed in np.random.SeedSequence(root).spawn(30)[start : start + 10]:
            nav, jet = map(int, seed.generate_state(2) % 2147483648)
            hold = config.hold.model_copy(update=dict(nav_seed=nav, jet_seed=jet))
            yield config.model_copy(update={"hold": hold})
        return
    for seed in np.random.SeedSequence(20261222).spawn(30)[batch * 5 : batch * 5 + 5]:
        nav, jet = map(int, seed.generate_state(2) % 2147483648)
        for enabled in (False, True):
            hold = config.hold.model_copy(
                update=dict(nav_seed=nav, jet_seed=jet, compensate=enabled)
            )
            yield config.model_copy(update={"hold": hold})


def stress_configs(config, batch, target):
    from .dynamics import Formation

    if batch == -2:
        for number in (109, 111, 114):
            group, index = divmod(number - 1, 10)
            yield list(stress_configs(config, group, target))[index]
        return
    if batch == -1:
        for number in (65, 68, 73, 104, 109, 111, 114, 116, 118, 120):
            group, index = divmod(number - 1, 10)
            yield list(stress_configs(config, group, target))[index]
        return
    level, kind = divmod(batch, 4)
    factor = (1.5, 2.0, 3.0)[level]
    for j, seed in enumerate(
        np.random.SeedSequence(20270419).spawn(120)[10 * batch : 10 * batch + 10]
    ):
        nav, jet = map(int, seed.generate_state(2) % 2147483648)
        raw = config.model_dump()
        h = raw["hold"]
        h.update(target_rtn_m=target, nav_seed=nav, jet_seed=jet)
        if kind in (0, 3):
            raw["deputy"]["altitude_km"] += (1 if j % 2 else -1) * (0.05, 0.15, 0.30)[
                level
            ]
        if kind in (1, 3):
            for key in ("range_sigma_m", "position_sigma_m", "velocity_sigma_m_s"):
                h[key] *= factor
        if kind in (2, 3):
            for key in ("thrust_pct", "axis_deg", "open_ms", "close_ms", "rise_ms"):
                h[key] *= factor
        yield Formation.model_validate(raw)


def run_pairs(path, config, batch, target=None):
    with (
        TemporaryDirectory(dir=path.parent) as root,
        ProcessPoolExecutor(
            max_workers=min(10, max(1, (os.cpu_count() or 2) // 2)),
            mp_context=multiprocessing.get_context("spawn"),
        ) as pool,
    ):
        files = [Path(root) / f"{i}.db" for i in range(10)]
        trials = list(
            configs(config, batch)
            if target is None
            else stress_configs(config, batch, target)
        )
        runs = list(pool.map(run_archive, files, trials))
        with closing(sqlite3.connect(path, timeout=60)) as db, db:
            for i, file in enumerate(files[: len(runs)]):
                db.execute(f"ATTACH DATABASE ? AS trial{i}", (str(file),))
                for table in ("runs", "telemetry"):
                    db.execute(
                        f"INSERT INTO main.{table} SELECT * FROM trial{i}.{table}"
                    )
        return [run["id"] for run in runs]
