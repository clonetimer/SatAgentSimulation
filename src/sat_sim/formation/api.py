"""Isolated V4 formation service. No shared simulation runtime with V2 or V3."""

from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
import multiprocessing
import os
from threading import BoundedSemaphore
from uuid import uuid4
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID

from fastapi.responses import JSONResponse
from fastapi import APIRouter, HTTPException, Query

from .archive import read_archive, run_archive
from .fleet import FOCUS_END_S, QUARTER_S, Fleet, Layout
from .triangle import Triangle
from .dynamics import Formation, Tutorial, MeanStudy, Reconfiguration


def formation_router(root: Path):
    router = APIRouter(prefix="/formations", tags=["V4 formation"])
    path = root / "formation.sqlite3"
    gate = Lock()
    # Opt-in local parallel trials. Each worker seals its own compressed archive.
    workers = min(12, max(0, int(os.getenv("V4_RADIO_WORKERS", "0"))))
    slots = BoundedSemaphore(workers)
    timing_slots = BoundedSemaphore(min(8, max(1, (os.cpu_count() or 2) // 2)))
    trials = root / "radio"
    # Optional local archive volume for large V4 studies. Never supplied by HTTP.
    volume = root / "radio-extra.txt"
    target = trials
    if volume.is_file():
        extra = Path(volume.read_text(encoding="utf-8-sig").strip())
        if extra.is_absolute() and extra.is_dir():
            target = extra
    # Read-only libraries are optional and may be disconnected between requests.
    library_config = root / "radio-library.txt"
    libraries = []
    if library_config.is_file():
        for line in library_config.read_text(encoding="utf-8-sig").splitlines():
            directory = Path(line.strip())
            if directory.is_absolute():
                libraries.append(directory)
    stores = tuple(dict.fromkeys((*libraries, trials, target)))

    @router.get("/natural/{case}/{span}")
    def natural(
        case: Literal["A", "B", "C", "D", "E", "F", "G", "H"],
        span: Literal["orbit", "day", "week", "month", "focus", "quarter"],
    ):
        from .natural import preset

        if span in ("month", "focus", "quarter") and case not in ("D", "E"):
            raise HTTPException(422, "长期验证仅适用于 D、E 多轨节油")
        return preset(
            case,
            dict(
                orbit=5680,
                day=86400,
                week=604800,
                month=2592000,
                focus=FOCUS_END_S,
                quarter=QUARTER_S,
            )[span],
        )

    @router.post("/life/train")
    def fit_lifetime(ids: list[str]):
        import re
        from .lifetime import train

        if not 2 <= len(ids) <= 8 or not all(
            re.fullmatch("[a-f0-9]{32}", i) for i in ids
        ):
            raise HTTPException(422, "请输入 2 至 8 个训练归档编号")
        try:
            return train(trials, ids)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/layout")
    def layout(spec: Layout):
        return list(spec.generate())

    @router.post("", status_code=201)
    def run(
        config: Formation | Tutorial | MeanStudy | Reconfiguration | Triangle | Fleet,
    ):
        timing_trial = (
            isinstance(config, Fleet)
            and config.safety_first
            and not config.auto_recapture
            and (config.duration_s == 604800 or config.mappo is not None)
        )
        if timing_trial or (
            workers
            and isinstance(config, Triangle)
            and config.triangle_nav
            and config.triangle_nav.links
        ):
            pool_gate = timing_slots if timing_trial else slots
            destination = trials if timing_trial else target
            if not pool_gate.acquire(blocking=False):
                raise HTTPException(409, "编队试验进程均在运行")
            try:
                destination.mkdir(exist_ok=True, parents=True)
                tmp = destination / (uuid4().hex + ".partial")
                with ProcessPoolExecutor(
                    max_workers=1, mp_context=multiprocessing.get_context("spawn")
                ) as pool:
                    meta = pool.submit(run_archive, tmp, config, compact=True).result()
                tmp.rename(destination / (meta["id"] + ".sqlite3"))
                return meta
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            finally:
                pool_gate.release()
        if not gate.acquire(blocking=False):
            raise HTTPException(409, "已有编队仿真正在运行")
        try:
            with ProcessPoolExecutor(
                max_workers=1, mp_context=multiprocessing.get_context("spawn")
            ) as pool:
                return pool.submit(run_archive, path, config).result()
        except ValueError as exc:
            if isinstance(config, Fleet) and (config.switch or config.learning):
                raise HTTPException(422, str(exc)) from exc
            raise
        except (BrokenProcessPool, ImportError) as exc:
            raise HTTPException(503, "Basilisk 编队仿真进程不可用") from exc
        finally:
            gate.release()

    @router.post("/{ident}/paired/{batch}")
    def paired(
        ident: UUID,
        batch: int,
        proactive: bool = False,
        hard: bool = False,
        stress: bool = False,
        degrade: bool = False,
        extended: bool = False,
    ):
        from .paired import run_pairs

        raw_config = read(ident)["config"]
        if "scenario" in raw_config:
            raise HTTPException(422, "官方示例不支持分级扰动")
        config = Formation.model_validate(raw_config)
        target = None
        degrade = degrade or extended
        config = config.model_copy(
            update={
                "hold": config.hold.model_copy(
                    update={"degrade": degrade, "extended": extended}
                )
            }
        )
        if degrade:
            stress = True

        if stress:
            if (
                not config.hold.hard
                or not (-2 if extended else -1 if degrade else 0) <= batch < 12
            ):
                raise HTTPException(422, "请选择硬约束滚动控制归档")
            target = read(ident, "all", 0, 1)["frames"][0]["relative"]["target_rtn_m"]
        elif proactive or hard:
            from pydantic import ValidationError

            raw = config.model_dump()
            raw["hold"].update(compensate=True, proactive=True, hard=hard)
            try:
                config = Formation.model_validate(raw)
            except ValidationError as exc:
                raise HTTPException(
                    422, "主动卸载需要能源控制、磁卸载和足够的阀门时序余量"
                ) from exc
        elif config.hold.proactive:
            config = config.model_copy(
                update={
                    "hold": config.hold.model_copy(
                        update={"proactive": False, "hard": False}
                    )
                }
            )
        if not (-2 if extended else -1 if degrade else 0) <= batch < (
            12 if stress else 6
        ) or not (config.hold.scatter and config.hold.navigation):
            raise HTTPException(422, "请选择含噪导航与推力器离散性的编队归档")
        if not gate.acquire(blocking=False):
            raise HTTPException(409, "已有编队仿真正在运行")
        try:
            return run_pairs(path, config, batch, target)
        except ValueError as exc:
            raise HTTPException(
                422, "试验参数超出模型范围，请检查轨道和扰动设置"
            ) from exc
        finally:
            gate.release()

    @router.get("")
    def history(
        offset: int = Query(0, ge=0, le=10**9), limit: int = Query(20, ge=1, le=100)
    ):
        if not any(store.is_dir() for store in stores):
            return read_archive(path, offset=offset, limit=limit)
        entries = read_archive(path, limit=offset + limit)
        seen = set()
        for store in stores:
            if not store.is_dir():
                continue
            for db in store.glob("*.sqlite3"):
                if db.stem in seen:
                    continue
                entries.extend(read_archive(db))
                seen.add(db.stem)
        return sorted(entries, key=lambda x: x["created"], reverse=True)[
            offset : offset + limit
        ]

    def read(ident, *args):
        try:
            for store in stores:
                trial = store / (ident.hex + ".sqlite3")
                if trial.is_file():
                    return read_archive(trial, ident.hex, *args)
            return read_archive(path, ident.hex, *args)
        except KeyError as exc:
            raise HTTPException(404, "编队归档不存在") from exc
        except ValueError as exc:
            raise HTTPException(409, "编队归档不完整或时钟不一致") from exc

    @router.get("/{ident}")
    def metadata(ident: UUID):
        return read(ident)

    @router.get("/{ident}/telemetry")
    def telemetry(
        ident: UUID,
        stream: str = Query(
            "all", pattern=r"^(all|chief|deputy|third|relative|sat[1-9][0-9]*)$"
        ),
        offset: int = Query(0, ge=0, le=7776000 // 5),
        limit: int = Query(100, ge=1, le=1000),
    ):
        return JSONResponse(read(ident, stream, offset, limit))

    return router
