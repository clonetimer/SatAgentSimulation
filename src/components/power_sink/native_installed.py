"""Apply configured load demand to a native SimplePowerSink."""
from Basilisk.architecture import messaging, sysModel

from components.power_sink.installed import MODES, startup_demand


class InstalledLoadDrive(sysModel.SysModel):
    def __init__(self, config, sink, pdu, mode="standby", mode_status=None, safe_status=None):
        super().__init__()
        self.ModelTag = "project_installed_load_drive"
        self.config = config
        self.sink = sink
        self.requested = True
        self.enabled = False
        self.mode = mode
        self.branch_status = messaging.DeviceStatusMsgReader()
        self.mode_status = messaging.DeviceStatusMsgReader()
        self.safe_status = messaging.DeviceStatusMsgReader()
        if config.branch != "bus":
            self.branch_status.subscribeTo(getattr(pdu, f"{config.branch}StatusOutMsg"))
        if mode_status is not None:
            self.mode_status.subscribeTo(mode_status)
        if safe_status is not None:
            self.safe_status.subscribeTo(safe_status)

    def Reset(self, now):  # noqa: N802
        self.previous_ns = now
        self.enabled_since_ns = None
        self.enabled = False
        self.sink.nodePowerOut = 0.

    def recorder(self, period):
        return self.logger(("requested", "enabled"), period)

    def UpdateState(self, now):  # noqa: N802
        start_ns = self.previous_ns
        self.previous_ns = now
        branch_enabled = self.config.branch == "bus" or (
            self.branch_status.isWritten() and self.branch_status().deviceStatus == 1
        )
        self.enabled = self.requested and branch_enabled
        if not self.enabled:
            self.enabled_since_ns = None
            self.sink.nodePowerOut = 0.
            return
        if self.enabled_since_ns is None:
            self.enabled_since_ns = start_ns
        mode = self.mode
        if self.mode_status.isLinked() and self.mode_status.isWritten():
            mode = MODES[int(self.mode_status().deviceStatus)]
        if self.safe_status.isLinked() and self.safe_status.isWritten() and self.safe_status().deviceStatus:
            mode = "safe"
        self.sink.nodePowerOut = -startup_demand(
            self.config.demand(mode), self.config.startup_power_w, self.config.startup_duration_s,
            (start_ns - self.enabled_since_ns) * 1e-9, (now - start_ns) * 1e-9,
        )
