"""Sequence-numbered V3 ingress. Preserve raw packets separately from clock-aligned pairs."""
import json
import math
import time
from contextlib import closing

from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from .twin_recording import ATTITUDE, validated_values


class Packet(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    sequence: int = Field(ge=0, le=72000, strict=True)
    time_s: float = Field(ge=0,le=1e11)
    values: dict[str,float] = Field(max_length=2048)


def align(left, right, stamp):
    a,b = left["stamp"],right["stamp"]
    x,y = json.loads(left["data"]),json.loads(right["data"])
    if abs(stamp-a)<1e-6:
        return x, left["seq"], left["seq"]
    if abs(stamp-b)<1e-6:
        return y, right["seq"], right["seq"]
    w = (stamp-a)/(b-a)
    # Hold discrete channels, use the short quaternion arc across sign flips.
    values = {}
    for k in x.keys() & y.keys():
        values[k] = x[k] if k.endswith(("_enabled","_on",".valid",".active",".enabled","mode_code","_engaged","_access")) else (1-w)*x[k]+w*y[k]
    dot = sum(x[k]*y[k] for k in ATTITUDE)
    angle = math.acos(min(1,abs(dot)))
    u,v = (1-w,w) if angle<1e-6 else (math.sin((1-w)*angle),math.sin(w*angle))
    q = [u*x[k]+math.copysign(v,dot)*y[k] for k in ATTITUDE]
    values.update(zip(ATTITUDE,(val/math.hypot(*q) for val in q)))
    return values,left["seq"],right["seq"]


def status(db,key):
    row = db.execute("SELECT * FROM stream_state WHERE task=?",(key,)).fetchone()
    if not row:
        return None
    data = dict(row)
    data["stale"] = data["received"]>0 and time.time()-data["updated"]>2
    return data


def ingest(store, key, packet, fields):
    try:
        values = validated_values(packet.values,fields)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc
    n,t = packet.sequence,packet.time_s
    data = json.dumps(values,sort_keys=True)
    with store.lock, closing(store.db()) as db, db:
        state = status(db,key)
        if not state:
            raise HTTPException(404,"未找到实时数据入口")
        old = db.execute("SELECT stamp,data FROM packets WHERE task=? AND seq=?",(key,n)).fetchone()
        if old:
            if tuple(old)!=(t,data):
                raise HTTPException(409,"同序号数据不一致")
            db.execute("UPDATE stream_state SET duplicates=duplicates+1 WHERE task=?",(key,))
            return status(db,key)
        if store.active!=key:
            raise HTTPException(409,"请启动实时接收任务")
        expected = state["next_seq"]
        if n>expected+128:
            raise HTTPException(409,f"请先补发第 {expected} 包")
        for op,order in (("<","DESC"),(">","ASC")):
            neighbor = db.execute(f"SELECT seq,stamp FROM packets WHERE task=? AND seq {op} ? ORDER BY seq {order} LIMIT 1",
                                  (key,n)).fetchone()
            if not neighbor:
                continue
            other,stamp = neighbor
            if not 0 < (stamp-t)/(other-n) <= 2:
                raise HTTPException(422,"时间须递增，相邻采样间隔不能超过 2 秒")
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO packets VALUES(?,?,?,?)",(key,n,t,data))
        cursor = expected
        while db.execute("SELECT 1 FROM packets WHERE task=? AND seq=?",(key,cursor)).fetchone():
            cursor+=1
        db.execute("""UPDATE stream_state SET received=received+1, next_seq=?, updated=?,
                    reordered=reordered+? WHERE task=?""",(cursor,time.time(),int(n>expected),key))
        return status(db,key)


def aligned_batch(db,key,first,last):
    count = status(db,key)["next_seq"]
    if not count:
        return []
    origin = db.execute("SELECT stamp FROM packets WHERE task=? AND seq=0",(key,)).fetchone()[0]
    batch=[]
    for seq in range(first,last+1):
        stamp=origin+seq*.5
        pair=[]
        for cmp,order in (("<=","DESC"),(">=","ASC")):
            row=db.execute(f"SELECT * FROM packets WHERE task=? AND stamp {cmp} ? AND seq<? ORDER BY stamp {order} LIMIT 1",
                           (key,stamp,count)).fetchone()
            if not row:
                return []
            pair.append(row)
        values,lo,hi=align(*pair,stamp)
        batch.append(dict(values,time_s=seq*.5,source_time_s=stamp,source_sequences=[lo,hi]))
    return batch


def install(router,store,fields):
    @router.post("/{key}/telemetry")
    def receive(key:str, packet:Packet):
        return ingest(store,key,packet,fields)

    @router.get("/{key}/telemetry")
    def history(key:str, after:int=-1):
        with closing(store.db()) as db:
            rows=db.execute("SELECT seq,stamp,data FROM packets WHERE task=? AND seq>? ORDER BY seq LIMIT 500",(key,after))
            return dict(stream=status(db,key),packets=[dict(sequence=n,time_s=t,values=json.loads(data)) for n,t,data in rows])

    @router.websocket("/{key}/telemetry")
    async def socket(ws:WebSocket,key:str):
        # Only a local producer may connect directly, never a cross-origin browser.
        if ws.headers.get("origin") or not ws.client or ws.client.host not in ("127.0.0.1","::1"):
            await ws.close(code=1008)
            return
        await ws.accept()
        try:
            while True:
                try:
                    packet=Packet.model_validate_json(await ws.receive_text())
                    response=await run_in_threadpool(receive,key,packet)
                except ValidationError:
                    response={"detail":"请核对序号、时间和遥测字段"}
                except HTTPException as exc:
                    response={"detail":exc.detail}
                await ws.send_json(response)
        except WebSocketDisconnect:
            pass
