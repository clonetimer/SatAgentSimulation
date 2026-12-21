"""V3 timed telecommands. The native timeline clock can pause independently."""
from sat_sim.bsk_engine.project_native_modules import MissionTimeline
from sat_sim.interactive.runtime import CommandExecutionRejected


class TwinTimeline(MissionTimeline):
    def __init__(self, rows, switch, commands, modules):
        super().__init__(rows, switch)
        self.commands = tuple(commands)
        self.modules = modules
        self.log = []

    def Reset(self, nanos):
        super().Reset(nanos)
        self.log.clear()

    def UpdateState(self, nanos):
        # Commands due at this tick precede the native mission row at that tick.
        while len(self.log) < len(self.commands):
            at, action = self.commands[len(self.log)]
            if round(at * 1e9) > nanos:
                break
            rejection = None
            try:
                if action in ("pause", "resume", "cancel"):
                    self.control(action, nanos / 1e9)
                else:
                    self.switch(action, {})
            except CommandExecutionRejected as exc:
                rejection = str(exc)
            self.log.append(dict(at_s=nanos / 1e9, action=action, rejection=rejection))
        super().UpdateState(nanos)

    def annotate(self, row):
        row["comm.cumulative_delivered_bits"] += getattr(self, "delivery_offset", 0.)
        passed = [r for r in self.log if r["at_s"] <= row["time_s"] + 1e-9]
        rejected = sum(r["rejection"] is not None for r in passed)
        row.update({"mission.commands.executed": len(passed) - rejected,
                    "mission.commands.rejected": rejected,
                    "mission.commands.pending": len(self.commands) - len(passed)})

    def snapshot(self):
        return dict(version=1, rows=[list(r) for r in self.rows], index=self.index,
                    status=self.status, paused=self.paused_at_ns,
                    mode=self.modules["gate"].mission_mode_code,
                    requests={k: self.modules["pdu_requests"][k].requested
                              for k in ("payload", "comm", "heater", "adcs")},
                    commands=[list(r) for r in self.commands], log=list(self.log))

    def restore(self, clock, state):
        if (state.get("version") != 1 or state["commands"] != [list(r) for r in self.commands]
                or not 0 <= state["index"] <= len(state["rows"])
                or len(state["log"]) != sum(round(t*1e9) <= clock for t, _ in self.commands)
                or (state["status"] == self.PAUSED) != (state["paused"] is not None)):
            raise ValueError("时间线或遥控记录与快照不一致")
        self.rows = tuple(map(tuple, state["rows"]))
        self.total_steps = len(self.rows)
        self.status, self.index = state["status"], state["index"]
        self.paused_at_ns = state["paused"]
        self.log = list(state["log"])
        self.switch(("standby","observation","downlink","safe","inertialPoint")[state["mode"]], {})
        for k in ("payload", "comm", "heater", "adcs"):
            self.modules["pdu_requests"][k].requested = state["requests"][k]
        self._publish(clock)
        if self.snapshot() != state:
            raise ValueError("时间线快照回读不一致")
