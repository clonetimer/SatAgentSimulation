"""V3 read-only time series. No interpolation or filling from the simulation."""
import csv
import hashlib
import io
import json
import math
from pydantic import BaseModel, Field
from fastapi import HTTPException

from .twin_wheels import CHANNELS, EARLY, TICK

POSITION = tuple("orbit.position_m_"+a for a in "xyz")
ATTITUDE = tuple(f"attitude.truth.quaternion_BN_q{i}" for i in range(4))


class Recording(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    text: str = Field(min_length=1, max_length=16*1024*1024)


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("重复列 "+key)
        result[key] = value
    return result


def records(upload):
    stream = io.StringIO(upload.text.lstrip("\ufeff"))
    if upload.name.lower().endswith(".csv"):
        reader = csv.reader(stream, strict=True)
        headers = next(reader, [])
        for row in reader:
            if len(row) != len(headers):
                raise ValueError("列数与表头不一致")
            yield unique(zip(headers,row))
    elif upload.name.lower().endswith(".jsonl"):
        for line in stream:
            yield json.loads(line, object_pairs_hook=unique)
    else:
        raise ValueError("请选择 CSV 或 JSONL 文件")


def parse(upload, fields):
    frames = []
    wheel = True
    common = set(fields)
    try:
        for n, record in enumerate(records(upload)):
            if n > 7200:
                raise ValueError("最长支持 3600 秒")
            if not isinstance(record,dict):
                raise ValueError("每帧应为一条记录")
            stamp = record.get("time_s",record.get("t"))
            if isinstance(stamp,bool) or stamp is None:
                raise ValueError("缺少时间列 time_s 或 t")
            stamp = float(stamp)
            if not n:
                origin = stamp
            if not math.isfinite(stamp) or abs(stamp-origin-n*.5)>1e-6:
                raise ValueError(f"时间不连续，应为 {origin+n*.5} s，收到 {stamp} s")
            row = record.get("physical",record.get("values",record))
            if not isinstance(row,dict):
                raise ValueError("物理域记录格式错误")
            values = validated_values(row, fields)
            wheel &= all(k in values for k in (*TICK,*CHANNELS)) and (not n or all(k in values for k in EARLY))
            common.intersection_update(values)
            frames.append((n,stamp,json.dumps(values)))
    except (TypeError,ValueError,OverflowError,csv.Error,RecursionError) as exc:
        raise HTTPException(422,f"第 {len(frames)+1} 条记录无法读取 · {str(exc)[:140]}") from exc
    if len(frames)<5:
        raise HTTPException(422,"至少需要 5 条记录，覆盖 2 秒")
    meta = dict(id=hashlib.sha256(upload.text.encode()).hexdigest(), name=upload.name,
                origin=origin, frames=len(frames), wheel=wheel, channels=sorted(common))
    return meta,frames


def validated_values(row, fields):
    values = {}
    for key in fields.intersection(row):
        if row[key] in (None,""):
            continue
        v = float(row[key])
        if not math.isfinite(v):
            raise ValueError(key+" 不是有限数值")
        values[key] = v
    for key in (*POSITION,*ATTITUDE):
        if key not in values:
            raise ValueError("缺少 "+key)
    if not .999 <= math.hypot(*(values[k] for k in ATTITUDE)) <= 1.001 or not values.get("attitude.truth.valid",1):
        raise ValueError("姿态无效或四元数未归一化")
    if not 1e6 <= math.hypot(*(values[k] for k in POSITION)) <= 1e9:
        raise ValueError("请核实地心惯性系位置，单位为米")
    if not 0 <= values.get("orbit.eclipse_factor",1) <= 1 or not 0 <= values.get("eps.battery_soc",1) <= 1:
        raise ValueError("光照系数和荷电状态应在 0 到 1 之间")
    return values
