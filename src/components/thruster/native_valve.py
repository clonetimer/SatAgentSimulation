"""Valve timing between a requested pulse and Basilisk's thrust ramp."""
from dataclasses import dataclass

from Basilisk.architecture import messaging, sysModel


@dataclass
class ValveWindow:
    requested_until: float = 0.0
    opens_at: float = 0.0
    closes_at: float = 0.0


class ThrusterValveDelays(sysModel.SysModel):
    """Translate each requested pulse to the corresponding valve-open window."""

    def __init__(self, source, timing, min_pulse_s):
        super().__init__()
        self.ModelTag = "project_thruster_valve_delays"
        self.timing = timing
        self.min_pulse_s = min_pulse_s
        self.input = messaging.THRArrayOnTimeCmdMsgReader()
        self.input.subscribeTo(source)
        self.output = messaging.THRArrayOnTimeCmdMsg()

    def Reset(self, nanos):  # noqa: N802
        self.windows = [ValveWindow() for _ in self.timing]
        self.last_input = None
        self.output.write(messaging.THRArrayOnTimeCmdMsgPayload(), nanos, self.moduleID)

    def UpdateState(self, nanos):  # noqa: N802
        now = nanos * 1e-9
        epsilon = 1e-10
        widths = None
        if self.input.isWritten() and self.input.timeWritten() != self.last_input:
            self.last_input = self.input.timeWritten()
            widths = self.input().OnTimeRequest
        changed = False
        for index, (window, (open_delay, close_delay, _, _)) in enumerate(zip(self.windows, self.timing, strict=True)):
            was_requested = window.requested_until > now + epsilon
            was_open = window.closes_at > now + epsilon
            deadline = window.closes_at if was_open else 0.
            if widths is not None:
                width = widths[index]
                if width > epsilon and (was_requested or width + epsilon >= self.min_pulse_s):
                    if not was_requested and not was_open:
                        window.opens_at = now + open_delay
                    window.requested_until = now + width
                    if was_open:
                        deadline = window.requested_until + close_delay
                elif was_requested:
                    window.requested_until = now
                    if was_open:
                        deadline = now + close_delay
            if not was_open and window.opens_at <= now + epsilon and window.requested_until > now + epsilon:
                deadline = window.requested_until + close_delay
            changed |= abs(deadline - (window.closes_at if was_open else 0.)) > epsilon
            window.closes_at = deadline
        if changed:
            payload = messaging.THRArrayOnTimeCmdMsgPayload()
            widths = list(payload.OnTimeRequest)
            for index, window in enumerate(self.windows):
                widths[index] = max(0., window.closes_at - now)
            payload.OnTimeRequest = widths
            self.output.write(payload, nanos, self.moduleID)
