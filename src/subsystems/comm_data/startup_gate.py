"""Hold the subsystem data-node drain during transmitter startup."""
from Basilisk.architecture import messaging, sysModel

from components.transmitter.startup import STARTUP_QUANTITIES, TransmitterStartup


class StartupDataGate(sysModel.SysModel):
    def __init__(self, upstream, delay_s, *, requested, power_available, drain_enabled):
        super().__init__()
        self.ModelTag = "commTransmitterStartup"
        self.upstream = upstream
        self.requested = requested
        self.power_available = power_available
        self.drain_enabled = drain_enabled
        self.timer = TransmitterStartup(delay_s)
        self.nodeDataOutMsg = messaging.DataNodeUsageMsg()
        self.startup_requested = self.startup_powered = self.startup_ready = False
        self.startup_elapsed_s = 0.0

    def Reset(self, now):
        self.timer.reset()

    def UpdateState(self, now):
        self.startup_requested, self.startup_powered, self.startup_ready, self.startup_elapsed_s = self.timer.update(
            now, self.requested, self.power_available,
        )
        node = self.upstream.read()
        if not self.startup_ready or not self.drain_enabled:
            node.baudRate = 0.0
        self.nodeDataOutMsg.write(node, now, self.moduleID)

    def recorder(self, period):
        return self.logger(STARTUP_QUANTITIES, period)
