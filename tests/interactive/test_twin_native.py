import sqlite3
from types import SimpleNamespace

import pytest

from sat_sim.interactive import twin_native


class Vector:
    def __init__(self, value):
        self.vector = [[value], [0.], [0.]]
        self.writes = 0

    def getState(self):
        return self.vector

    def setState(self, values):
        self.vector = values
        self.writes += 1


def test_checkpoint_requires_reconstructed_hidden_history_and_exact_epoch():
    names = ("nameOfHubPosition", "nameOfHubVelocity", "nameOfHubSigma",
             "nameOfHubOmega", "nameOfHubGravVelocity", "nameOfBcGravVelocity")
    states = [Vector(i) for i in range(7)]
    sim = SimpleNamespace(TotalSim=SimpleNamespace(CurrentNanos=500000000))
    sc = SimpleNamespace(hub=SimpleNamespace(**dict(zip(names,range(6)))),
                         dynManager=SimpleNamespace(getStateObject=states.__getitem__),
                         timeBeforeNanos=500000000)
    rw = SimpleNamespace(nameOfReactionWheelOmegasState=6)
    src = SimpleNamespace(save_native=True)
    twin_native.checkpoint(src,sim,sc,rw)
    seq,data = src.native
    db = sqlite3.connect(":memory:")
    db.execute("create table twin_native_v1(task,seq,data,digest)")
    db.execute("insert into twin_native_v1 values(?,?,?,?)",
               ("task",seq,data,twin_native.digest("task",seq,data)))
    dest = SimpleNamespace(restore_native=twin_native.load(db,"task",1))
    sc.timeBeforeNanos -= 1
    with pytest.raises(ValueError):
        twin_native.checkpoint(dest,sim,sc,rw)
    assert not any(v.writes for v in states)
    sc.timeBeforeNanos += 1
    twin_native.checkpoint(dest,sim,sc,rw)
    assert dest.restored and all(v.writes==1 for v in states)
    db.execute("update twin_native_v1 set digest=NULL")
    with pytest.raises(ValueError):
        twin_native.load(db,"task",1)
    db.close()
