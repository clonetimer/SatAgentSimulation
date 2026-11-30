"""Installed component radio path driven by propagated spacecraft and station geometry."""
from dataclasses import replace
import math

import numpy as np
from Basilisk.architecture import messaging, sysModel
from Basilisk.utilities import RigidBodyKinematics as rbk

from components.antenna.builder import compute_antenna_gain
from components.antenna.rf_response import antenna_response
from components.antenna.schemas import AntennaConfig
from components.ground_station.availability import station_availability, station_windows
from components.ground_station.receiver import passband_fraction, receiver_overrides
from components.link_budget.builder import compute_link_budget
from components.link_budget.margin import link_margin_settings
from components.link_budget.schemas import LinkBudgetConfig
from components.transmitter.builder import compute_transmitter
from components.transmitter.modcod import MODCOD_QUANTITIES, ModcodController, modcod_settings
from components.transmitter.schemas import TransmitterConfig


from .configuration import station_config, station_configs  # noqa: F401


def station_trace(log, index):
    row = {}
    for station in range(1, 5):
        if not hasattr(log, f"station_available_{station}"):
            break
        row[f"ground_station.station_{station}.available"] = bool(getattr(log, f"station_available_{station}")[index])
        row[f"ground_station.station_{station}.has_access"] = bool(getattr(log, f"station_visible_{station}")[index])
        mode = getattr(log, f"station_reception_mode_code_{station}", None)
        if mode is not None:
            row[f"ground_station.station_{station}.reception_mode_code"] = int(mode[index])
            for field in ("start_s", "end_s"):
                time_s = float(getattr(log, f"station_reception_{field}_{station}")[index])
                row[f"ground_station.station_{station}.reception_{field}"] = time_s if math.isfinite(time_s) else None
    return row


def antenna_trace(log, index):
    if not hasattr(log, "antenna_usable"):
        return {}
    return {
        "comm.antenna.in_band": bool(log.antenna_in_band[index]),
        "comm.antenna.pattern_covered": bool(log.antenna_covered[index]),
        "comm.antenna.rf_usable": bool(log.antenna_usable[index]),
        "comm.antenna.polarization_loss_db": float(log.polarization_loss_db[index]),
    }


class GroundStationSelector(sysModel.SysModel):
    """Forward the geometry and RF payload from the same visible receiver."""

    def __init__(self, grounds, link_messages=(), *, windows=None, receiver_bandwidths=None,
                 transmit_bandwidth_hz=None):
        super().__init__()
        self.ModelTag = "groundStationSelector"
        self.grounds = tuple(grounds)
        self.station_count = len(self.grounds)
        self.windows = windows if windows is not None else ((),) * len(self.grounds)
        self.receiver_bandwidths = receiver_bandwidths if receiver_bandwidths is not None else (None,) * len(self.grounds)
        self.transmit_bandwidth_hz = transmit_bandwidth_hz
        self.link_messages = tuple(link_messages)
        self.currentGroundStateOutMsg = messaging.GroundStateMsg()
        self.accessOutMsgs = (messaging.AccessMsg(),)
        self.linkBudgetOutMsg = messaging.LinkBudgetMsg()
        self.selected_station = 0
        self.requested_station = 0
        self.visible_station_count = 0
        self.eligible_station_count = 0
        self.remote_reception = [None] * self.station_count
        self.station_quantities = tuple(
            f"station_{kind}_{index}"
            for index in range(1, self.station_count + 1)
            for kind in ("available", "visible", "reception_mode_code", "reception_start_s", "reception_end_s")
        )
        for index in range(1, self.station_count + 1):
            self._record_station(index, False, False, None)

    def _record_station(self, index, available, visible, reception):
        setattr(self, f"station_available_{index}", available)
        setattr(self, f"station_visible_{index}", visible)
        setattr(self, f"station_reception_mode_code_{index}", 0 if reception is None else 2 if reception else 1)
        start, end = reception if reception else (math.nan, math.nan)
        setattr(self, f"station_reception_start_s_{index}", start)
        setattr(self, f"station_reception_end_s_{index}", end)

    def set_reception(self, station, mode, *, start_s=None, end_s=None, now_s):
        if type(station) is not int or not 1 <= station <= self.station_count:
            raise ValueError("指定的地面站未配置")
        if mode == "plan":
            reception = None
        elif mode == "hold":
            reception = ()
        elif mode == "window":
            if (not all(type(value) in (int, float) and math.isfinite(value) for value in (start_s, end_s))
                    or not 0 <= start_s < end_s or end_s <= now_s):
                raise ValueError("接收窗口须填写有效起止时间，结束时间须晚于当前仿真时间")
            reception = (start_s, end_s)
        else:
            raise ValueError("地面站接收方式无效")
        self.remote_reception[station - 1] = reception

    def recorder(self, period):
        return self.logger(("selected_station", "requested_station", "station_count",
                            "visible_station_count", "eligible_station_count", *self.station_quantities), period)

    def request_station(self, station):
        if (not isinstance(station, (int, float)) or isinstance(station, bool)
                or not 0 <= station <= self.station_count or int(station) != station):
            raise ValueError("指定的地面站未安装")
        self.requested_station = int(station)

    def UpdateState(self, now):
        accesses = [ground.accessOutMsgs[0].read() for ground in self.grounds]
        seconds = now / 1_000_000_000
        planned = station_availability(self.windows, seconds)
        self.station_visibility = tuple(bool(access.hasAccess) for access in accesses)
        availability = []
        for index, (scheduled, visible, reception) in enumerate(
            zip(planned, self.station_visibility, self.remote_reception, strict=True), 1,
        ):
            if reception is None:
                available = scheduled
            elif not reception:
                available = False
            else:
                start, end = reception
                available = start <= seconds < end
            availability.append(available)
            self._record_station(index, available, visible, reception)
        self.station_availability = tuple(availability)
        eligible = [index for index, (visible, available) in
                    enumerate(zip(self.station_visibility, self.station_availability, strict=True)) if visible and available]
        if self.requested_station:
            index = self.requested_station - 1
            selected = index if index in eligible else None
        else:
            selected = max(eligible, key=lambda index: accesses[index].elevation) if eligible else None
        self.selected_station = 0 if selected is None else selected + 1
        self.visible_station_count = sum(self.station_visibility)
        self.eligible_station_count = len(eligible)
        index = 0 if selected is None else selected
        self.currentGroundStateOutMsg.write(self.grounds[index].currentGroundStateOutMsg.read(), now, self.moduleID)
        access = messaging.AccessMsgPayload() if selected is None else accesses[index]
        self.accessOutMsgs[0].write(access, now, self.moduleID)
        if self.link_messages:
            link = self.link_messages[index].read()
            width = self.receiver_bandwidths[index]
            if width is not None and self.transmit_bandwidth_hz:
                # Native CNR accounts for receiver noise bandwidth but keeps
                # carrier power unchanged when only the receive width is
                # reduced. Account for the flat transmit spectrum's in-band
                # carrier fraction; native frequency loss still handles detuning.
                link.CNR2 *= min(1.0, width / self.transmit_bandwidth_hz)
                link.bandwidth = min(link.bandwidth, width)
            self.linkBudgetOutMsg.write(link, now, self.moduleID)


class InstalledRadio(sysModel.SysModel):
    quantities = ("slant_range_m", "elevation_deg", "off_boresight_deg", "gain_dbi", "tx_power_w",
                  "ebn0_db", "effective_rate_bps", "has_access", "selected_station", "visible_station_count",
                  "eligible_station_count", "requested_station", "station_count")
    margin_quantities = ("predicted_ebn0_db", "margin_db", "margin_ok", "link_active")

    def __init__(self, values, spacecraft_msg, ground, request_bps, *, transmitter=None, downlink=None, storage_reader=None):
        super().__init__()
        self.ModelTag = "installedComponentRadio"
        self.spacecraft = spacecraft_msg
        self.ground = ground
        self.station = ground.currentGroundStateOutMsg
        self.access = ground.accessOutMsgs[0]
        self.transmitter = transmitter
        self.downlink = downlink
        self.margin_threshold = link_margin_settings(values, "rf_")
        settings = modcod_settings(values) if transmitter is not None else None
        self.modcod = ModcodController(settings, self.margin_threshold) if settings else None
        self.modcod_profile = 0
        self.modcod_rate_bps = 0.0
        self.modcod_requested_profile = self.modcod.requested_profile if self.modcod else -1
        self.storage_reader = storage_reader
        self.nodeDataOutMsg = messaging.DataNodeUsageMsg()
        self.request_bps = request_bps
        self.antenna = AntennaConfig(peak_gain_dbi=values.get("rf_peak_gain_dbi", 8.0),
            half_power_beamwidth_deg=values.get("rf_half_power_beamwidth_deg", 30.0),
            max_pointing_loss_db=values.get("rf_max_pointing_loss_db", 18.0))
        self.antenna_response = antenna_response(values, "rf_antenna_")
        self.antenna_in_band = self.antenna_covered = self.antenna_usable = True
        self.polarization_loss_db = self.antenna_response.polarization_loss_db
        if self.polarization_loss_db is None:
            self.polarization_loss_db = math.nan
        orientation = values.get("spacecraft_antenna_orientation_b", (0, -0.41421356237309503, 0))
        self.axis_b = rbk.MRP2C(orientation)[2]
        self.pointing_mount = None
        self.mount_pointing_loss_enabled = False
        self.pointing_loss_db = 0.0
        self.amp = TransmitterConfig(max_tx_power_w=values.get("rf_max_tx_power_w", 12.0),
            standby_power_w=values.get("rf_standby_power_w", 1.5), efficiency=values.get("rf_efficiency", 0.55),
            max_rate_bps=values.get("rf_max_rate_bps", request_bps), gain_dB=values.get("rf_gain_db", 30.0),
            input_power_w=values.get("rf_input_power_w", 0.001))
        self.available_w = values.get("rf_available_power_w", 20.0)
        self.remote_rf_power_ratio = 1.0
        self.link = LinkBudgetConfig(raw_rate_bps=values.get("rf_raw_rate_bps", request_bps),
            rx_gain_dbi=values.get("rf_rx_gain_dbi", 18.0), misc_loss_db=values.get("rf_misc_loss_db", 2.0),
            freq_hz=values.get("rf_freq_hz", values.get("downlink_frequency_hz", 2.2e9)),
            noise_temp_k=values.get("rf_noise_temp_k", 500.0),
            downlink_eff=values.get("rf_downlink_eff", 1.0))
        for key in self.quantities:
            setattr(self, key, 0.0)
        self.carrier_frequency_hz = self.link.freq_hz
        self.free_space_path_loss_db = math.nan
        self.station_count = len(ground.grounds) if isinstance(ground, GroundStationSelector) else 1
        self.requested_station = 0
        self.receivers = receiver_overrides(values, self.station_count) if transmitter is not None else ()
        self.tx_bandwidth_hz = float(values.get("downlink_bandwidth_hz", 1.0e6))
        self.station_quantities = tuple(f"station_{kind}_{index}" for index in range(1, self.station_count + 1)
                                        for kind in ("available", "visible"))
        for key in self.station_quantities:
            setattr(self, key, False)
        self.predicted_ebn0_db = self.margin_db = math.nan
        self.margin_ok = self.link_active = False

    def recorder(self, period):
        extras = self.margin_quantities + MODCOD_QUANTITIES if self.transmitter is not None else ()
        return self.logger(self.quantities + self.station_quantities + extras +
                           ("antenna_in_band", "antenna_covered", "antenna_usable", "polarization_loss_db",
                            "carrier_frequency_hz", "free_space_path_loss_db"), period)

    def Reset(self, _now):
        if self.modcod:
            self.modcod.current = 0

    def native_antenna_power_ratio(self, reference_gain_dbi):
        if not self.antenna_usable:
            return 0.
        if self.antenna_response.pattern:
            gain_ratio = 10 ** ((self.gain_dbi - reference_gain_dbi) / 10)
        elif self.pointing_mount is not None and self.mount_pointing_loss_enabled:
            gain_ratio = 10 ** (-self.pointing_loss_db / 10)
        else:
            gain_ratio = 1.0
        return gain_ratio * self.antenna_response.power_coupling

    def UpdateState(self, now):
        if self.modcod:
            self.modcod_requested_profile = self.modcod.requested_profile
        sc = self.spacecraft.read()
        los = np.asarray(self.station.read().r_LN_N) - np.asarray(sc.r_BN_N)
        self.slant_range_m = float(np.linalg.norm(los))
        access = self.access.read()
        self.has_access = float(access.hasAccess)
        self.selected_station = getattr(self.ground, "selected_station", self.has_access)
        self.requested_station = getattr(self.ground, "requested_station", 0)
        self.visible_station_count = getattr(self.ground, "visible_station_count", self.has_access)
        self.eligible_station_count = getattr(self.ground, "eligible_station_count", self.has_access)
        for index, (available, visible) in enumerate(zip(
            getattr(self.ground, "station_availability", (True,)),
            getattr(self.ground, "station_visibility", (bool(self.has_access),)), strict=True,
        ), 1):
            setattr(self, f"station_available_{index}", available)
            setattr(self, f"station_visible_{index}", visible)
        self.elevation_deg = math.degrees(access.elevation)
        los_b = rbk.MRP2C(sc.sigma_BN) @ los / max(self.slant_range_m, 1e-9)
        axis_b = self.pointing_mount.boresight_b if self.pointing_mount is not None else self.axis_b
        self.off_boresight_deg = math.degrees(math.acos(np.clip(np.dot(axis_b, los_b), -1, 1)))
        response = self.antenna_response
        measured_gain, self.antenna_covered = response.measured_gain(self.off_boresight_deg)
        antenna_gain = compute_antenna_gain(self.off_boresight_deg, self.antenna)
        self.pointing_loss_db = antenna_gain.pointing_loss_db
        self.gain_dbi = antenna_gain.antenna_gain_dbi if measured_gain is None else measured_gain
        self.antenna_in_band = response.in_band(self.link.freq_hz)
        self.antenna_usable = self.antenna_in_band and self.antenna_covered and response.power_coupling > 0
        requested = abs(self.transmitter.nodeBaudRate) if self.transmitter is not None else self.request_bps
        tx = compute_transmitter(requested > 0, requested, self.available_w, self.amp)
        self.tx_power_w = tx.tx_power_w * self.remote_rf_power_ratio
        rate = min(self.link.raw_rate_bps, tx.effective_rate_bps)
        receiver = self.receivers[int(self.selected_station) - 1] if self.receivers and self.selected_station else {}
        fraction = 1.0
        if "frequency_hz" in receiver or "bandwidth_hz" in receiver:
            fraction = passband_fraction(
                self.link.freq_hz, self.tx_bandwidth_hz, receiver.get("frequency_hz", self.link.freq_hz),
                receiver.get("bandwidth_hz", self.tx_bandwidth_hz),
            )
        candidate = replace(
            self.link, tx_gain_dbi=self.gain_dbi, tx_power_w=self.tx_power_w * fraction * response.power_coupling, raw_rate_bps=rate,
            rx_gain_dbi=receiver.get("gain_dbi", self.link.rx_gain_dbi),
            noise_temp_k=receiver.get("noise_temp_k", self.link.noise_temp_k),
        )
        budget = compute_link_budget(candidate, self.slant_range_m)
        self.carrier_frequency_hz = candidate.freq_hz
        self.free_space_path_loss_db = budget.fspl_db
        self.ebn0_db = budget.ebn0_db
        self.link_active = bool(self.has_access and self.antenna_usable and fraction > 0 and
                                self.tx_power_w > 0 and requested > 0 and budget.effective_rate_bps > 0)
        if self.transmitter is not None:
            ebn0 = budget.ebn0_db if self.link_active else None
            if self.modcod:
                decision = self.modcod.evaluate(rate, lambda candidate_rate: (
                    ebn0 + 10 * (math.log10(max(1, rate)) - math.log10(max(1, candidate_rate)))
                    if ebn0 is not None else None
                ))
                self.modcod_profile, self.modcod_rate_bps = decision.profile, decision.rate_bps
                ebn0, margin, self.margin_ok = decision.ebn0_db, decision.margin_db, bool(decision.profile)
                if decision.profile:
                    budget = compute_link_budget(replace(candidate, raw_rate_bps=decision.rate_bps), self.slant_range_m)
            else:
                margin, self.margin_ok = self.margin_threshold.evaluate(ebn0)
            self.predicted_ebn0_db = math.nan if ebn0 is None else ebn0
            self.margin_db = math.nan if margin is None else margin
            self.link_active &= self.margin_ok
        self.effective_rate_bps = budget.effective_rate_bps if self.link_active else 0.0
        if self.downlink is not None:
            self.downlink.setBitRateRequest(self.effective_rate_bps)
        if self.transmitter is not None:
            node = self.transmitter.nodeDataOutMsg.read()
            offered_rate = (self.storage_reader.readStorageOutMsg.read().storageLevel / self.storage_reader.step_s
                            if self.storage_reader is not None else self.effective_rate_bps)
            node.baudRate = -min(self.effective_rate_bps, max(0.0, -node.baudRate), offered_rate)
            self.nodeDataOutMsg.write(node, now, self.moduleID)
