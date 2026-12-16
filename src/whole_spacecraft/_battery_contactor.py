"""Scheduled battery disconnect on the composite spacecraft's single bus."""
from __future__ import annotations

from Basilisk.architecture import messaging, sysModel


class BatteryContactor(sysModel.SysModel):
    """Route the actual power nodes to SimpleBattery, or isolate its terminals.

    This assembly has no independent solar-to-PDU bypass. Opening the contact
    therefore also withdraws the four PDU requests. The stored charge and
    installed capacity remain properties of the native battery.
    """

    def __init__(self):
        super().__init__()
        self.ModelTag = "batteryContactor"
        self.closed = True
        self.inputs = []
        self.electricalPowerOutMsg = messaging.PowerNodeUsageMsg()
        self.busStatusOutMsg = messaging.DeviceStatusMsg()
        self.open_times_ns: set[int] = set()

    def connect(self, source):
        reader = messaging.PowerNodeUsageMsgReader()
        reader.subscribeTo(source)
        self.inputs.append(reader)

    def request_override(self):
        return None if self.closed else False

    def Reset(self, CurrentSimNanos):
        self.open_times_ns.clear()

    def UpdateState(self, CurrentSimNanos):
        if not self.closed:
            self.open_times_ns.add(int(CurrentSimNanos))
        status = messaging.DeviceStatusMsgPayload()
        status.deviceStatus = int(self.closed)
        self.busStatusOutMsg.write(status, CurrentSimNanos, self.moduleID)
        # Like the native battery, wait for all power nodes at cold start.
        if not all(reader.isWritten() for reader in self.inputs):
            return
        power = messaging.PowerNodeUsageMsgPayload()
        power.netPower = sum(reader().netPower for reader in self.inputs) if self.closed else 0.0
        self.electricalPowerOutMsg.write(power, CurrentSimNanos, self.moduleID)
