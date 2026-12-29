"""Append-only V4 runs. Each commit publishes all spacecraft and their relative history."""

from contextlib import closing
from datetime import datetime, timezone
from importlib.metadata import version
import json
from pathlib import Path
import sqlite3
import zlib
from uuid import uuid4

from .fleet import FOCUS_END_S, FOCUS_START_S, QUARTER_S, Fleet
from .geometry import SafetyStop
from .triangle import Triangle
from .dynamics import (
    Formation,
    FormationEnv,
    ROLES,
    Tutorial,
    MeanStudy,
    Reconfiguration,
)


def encode(value):
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


def run_archive(
    path: Path,
    config: Formation | Tutorial | MeanStudy | Reconfiguration | Triangle | Fleet,
    *,
    compact=False,
):
    path.parent.mkdir(exist_ok=True, parents=True)
    long_study = isinstance(config, Fleet) and config.duration_s in (
        FOCUS_END_S,
        QUARTER_S,
    )
    ident = uuid4().hex
    study = config if isinstance(config, MeanStudy) else None
    reconfig = isinstance(config, Reconfiguration)
    members = ROLES
    if isinstance(config, Fleet):
        from .fleet import FleetEnv

        if config.learning:
            from .learning import LearningFleet

            env = LearningFleet(config)
        else:
            env = FleetEnv(config)
            if config.mappo_source:
                from .lifetime import signature

                src = config.mappo_source
                try:
                    ref = read_archive(path.parent / (src + ".sqlite3"), src)
                except KeyError as exc:
                    raise ValueError("未找到 MAPPO 训练归档") from exc
                old = ref["config"]
                if (
                    old.get("mappo") not in ("train", "resume")
                    or old["timing_seed"] == config.timing_seed
                    or signature(old) | {"duration_s": config.duration_s}
                    != signature(config.model_dump(mode="json"))
                ):
                    raise ValueError("请选择相同构型和装机的训练归档，并更换评估种子")
                env.mappo_weights = ref["mappo_policy"]
                seeds = env.mappo_weights.setdefault(
                    "training_seeds", [old["timing_seed"]]
                )
                if config.timing_seed in seeds:
                    raise ValueError("该种子已在历史训练中使用")
            if config.lifetime_model:
                from .lifetime import load_model

                env.lifetime_policy = load_model(path.parent, config)
    elif isinstance(config, Triangle):
        from .triangle import TriangleEnv

        env = TriangleEnv(config)

    elif reconfig:
        from .reconfig import ReconfigEnv

        env = ReconfigEnv(config.plant(), terminal=config.terminal, j2=config.j2)
        config = env.config
    elif study:
        config = study.plant()
        env = FormationEnv(config, study)
    elif isinstance(config, Tutorial):
        from .tutorial import TutorialEnv

        env = TutorialEnv(config)
    else:
        env = FormationEnv(config)
    try:
        if isinstance(config, Fleet) and config.learning:
            settings = config.learning
            saved = None
            if settings.model_id:
                try:
                    source = read_archive(path, settings.model_id)
                    saved = source["learning"]
                    original = source["config"]["learning"]
                    if (
                        original.get("task", "legacy") != settings.task
                        or not saved["scores"]
                    ):
                        raise ValueError("请选用相同任务的训练归档")
                except KeyError as exc:
                    raise ValueError("找不到训练模型，请检查归档编号") from exc
            training = env.train(saved)
        frame = env.reset()
        count = round(config.duration_s / config.step_s) + 1
        meta = dict(
            id=ident,
            schema="formation.v1",
            created=datetime.now(timezone.utc).isoformat(),
            engine="Basilisk",
            version=version("bsk"),
            config=config.model_dump() | (study.model_dump() if study else {}),
            frame_count=count,
            earth_mu_m3_s2=env.mu,
            earth_radius_m=env.radius,
            gravity="earth_j2"
            if study or ((reconfig or isinstance(config, (Triangle, Fleet))) and env.j2)
            else "earth_point_mass",
            frame="ECI",
            relative_frame="chief_RTN",
        )
        if isinstance(config, Fleet):
            if config.lifetime_model:
                meta["lifetime_policy"] = env.lifetime_policy
            members = tuple(env.readers)
            meta["members"] = list(members)
            if config.learning:
                meta["learning"] = training
        if isinstance(config, Fleet) and env.buses:
            bus = env.buses["chief"]
            meta["fleet_supply"] = bus.supply.model_dump()
            meta["fleet_wheels"] = bus.bank.cfg.model_dump(
                include={
                    "wheel_js",
                    "wheel_speed",
                    "wheel_limit_nm",
                    "idle_w",
                    "efficiency",
                    "viscous",
                    "coil_ohm",
                    "coil_am2_per_a",
                    "start_fraction",
                    "stop_fraction",
                    "dipole_am2",
                }
            )
        if isinstance(config, Triangle):
            members = tuple(env.readers)
            meta["members"] = list(members)
            if env.banks:
                meta["wheel_config"] = env.banks["deputy"].cfg.model_dump(
                    include={
                        "wheel_js",
                        "wheel_speed",
                        "wheel_limit_nm",
                        "viscous",
                        "start_fraction",
                        "stop_fraction",
                        "dipole_am2",
                        "unload",
                    }
                )
            meta["j2_coeff"] = env.j2_coeff if env.j2 else 0.0
        if long_study and config.duration_s == FOCUS_END_S:
            meta.update(focus_start_s=FOCUS_START_S, planning_end_s=QUARTER_S)
        if reconfig:
            meta["config"] = env.metadata()
        with closing(sqlite3.connect(path)) as db, db:
            # Keep sealed runs readable during a long propagation.
            if compact:
                db.execute("PRAGMA page_size=16384")
                db.execute("PRAGMA journal_mode=DELETE")
            else:
                db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, metadata TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS telemetry(
                    run TEXT NOT NULL, stream TEXT NOT NULL, seq INTEGER NOT NULL,
                    time_ns INTEGER NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(run, stream, seq)) WITHOUT ROWID;
            """)
            db.execute("INSERT INTO runs VALUES(?,?)", (ident, encode(meta)))
            for seq in range(count):
                if seq:
                    try:
                        frame = env.step()
                    except SafetyStop as exc:
                        if not long_study:
                            raise
                        meta.update(
                            frame_count=seq,
                            stop_reason=str(exc),
                            stop_s=seq * config.step_s,
                        )
                        db.execute(
                            "UPDATE runs SET metadata=? WHERE id=?",
                            (encode(meta), ident),
                        )
                        break
                if (
                    isinstance(config, Fleet)
                    and config.duration_s in (2592000, FOCUS_END_S, QUARTER_S)
                    and seq % 17280 == 0
                ):
                    g = frame["relative"]["geometry"]
                    grams = [
                        round((s.propellant_kg - frame[key]["propellant_kg"]) * 1000, 4)
                        for key, s in zip(members, config.satellites, strict=True)
                    ]
                    print(
                        f"V4 {ident} {config.natural_case} day={seq // 17280} pass={g['pass_pct']:.6f} shots={g['shots']} grams={grams}",
                        flush=True,
                    )
                db.executemany(
                    "INSERT INTO telemetry VALUES(?,?,?,?,?)",
                    [
                        (
                            ident,
                            stream,
                            frame["seq"],
                            frame["time_ns"],
                            zlib.compress(encode(frame[stream]).encode(), 1)
                            if compact or long_study
                            else encode(frame[stream]),
                        )
                        for stream in (*members, "relative")
                    ],
                )
            if isinstance(config, Fleet) and config.auto_recapture:
                history = env.geometry.recovery.history
                meta["recapture"] = history.summary()
                meta["geometry_result"] = dict(
                    qualified_pct=frame["relative"]["geometry"]["pass_pct"],
                    min_swept_m=history.closest,
                    fuel_g=[
                        (s.propellant_kg - frame[key]["propellant_kg"]) * 1000
                        for key, s in zip(members, config.satellites, strict=True)
                    ],
                )
                db.execute(
                    "UPDATE runs SET metadata=? WHERE id=?", (encode(meta), ident)
                )
            if isinstance(config, Fleet) and config.mappo:
                meta["mappo_policy"] = env.geometry.timing.export()
                db.execute(
                    "UPDATE runs SET metadata=? WHERE id=?", (encode(meta), ident)
                )
            if reconfig and env.terminal:
                meta["config"] = env.metadata()
                db.execute(
                    "UPDATE runs SET metadata=? WHERE id=?", (encode(meta), ident)
                )
        return meta
    finally:
        env.close()


def read_archive(path, ident=None, stream=None, offset=0, limit=100):
    if not path.is_file():
        if ident is None:
            return []
        raise KeyError(ident)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if ident is None:
            return [
                json.loads(row[0])
                for row in db.execute(
                    "SELECT metadata FROM runs ORDER BY rowid DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                )
            ]
        row = db.execute("SELECT metadata FROM runs WHERE id=?", (ident,)).fetchone()
        if not row:
            raise KeyError(ident)
        meta = json.loads(row[0])
        if stream is None:
            return meta
        frames = {}
        members = meta.get("members", ROLES)
        if stream not in (*members, "relative", "all"):
            raise KeyError(stream)
        streams = (*members, "relative") if stream == "all" else (stream,)
        for name in streams:
            for seq, stamp, data in db.execute(
                "SELECT seq,time_ns,payload FROM telemetry WHERE run=? AND stream=? AND seq>=? ORDER BY seq LIMIT ?",
                (ident, name, offset, limit),
            ):
                item = frames.setdefault(seq, dict(seq=seq, time_ns=stamp))
                value = json.loads(
                    zlib.decompress(data) if isinstance(data, bytes) else data
                )
                if (
                    stamp != seq * round(meta["config"]["step_s"] * 10**9)
                    or item["time_ns"] != stamp
                    or (name in members and value["time_ns"] != stamp)
                ):
                    raise ValueError("归档时间戳不一致")
                item[name] = value
        expected = range(offset, min(offset + limit, meta["frame_count"]))
        if list(frames) != list(expected) or any(
            len(f) != len(streams) + 2 for f in frames.values()
        ):
            raise ValueError("归档帧缺失")
        return dict(
            id=ident,
            stream=stream,
            frame_count=meta["frame_count"],
            frames=list(frames.values()),
        )
