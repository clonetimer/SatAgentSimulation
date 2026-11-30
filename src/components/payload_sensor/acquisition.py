"""Payload sensor geometry and exposure clock shared by simulation levels."""
from dataclasses import dataclass
import math


ACQUISITION_FIELDS = (
    "boresight_b", "target_direction_b", "field_of_view_half_angle_deg",
    "frame_rate_hz", "bits_per_frame", "integration_time_s",
)


def unit_direction(values):
    if not isinstance(values, (tuple, list)) or len(values) != 3 or not all(
        type(value) in (int, float) and math.isfinite(value) for value in values
    ):
        raise ValueError("方向矢量须填写三个有限分量")
    magnitude = math.hypot(*values)
    if not 0. < magnitude < math.inf:
        raise ValueError("方向矢量须具有有限且非零的长度")
    return tuple(value / magnitude for value in values)


@dataclass(frozen=True)
class SensorAcquisition:
    target_angle_deg: float | None
    half_fov_deg: float
    frame_rate_hz: float | None
    bits_per_frame: int | None
    integration_time_s: float | None

    def off_axis_deg(self, fallback):
        return fallback if self.target_angle_deg is None else self.target_angle_deg

    def in_view(self, fallback):
        return self.off_axis_deg(fallback) <= self.half_fov_deg + 1e-10


def sensor_acquisition(values, prefix=""):
    settings = {key: values[prefix + key] for key in ACQUISITION_FIELDS if prefix + key in values}
    if not settings:
        return None
    target = settings.get("target_direction_b")
    if target is None and "boresight_b" in settings:
        raise ValueError("设置视轴时须同时填写星体系目标方向")
    angle = None
    if target is not None:
        boresight = unit_direction(settings.get("boresight_b", (0, 0, 1)))
        cosine = sum(a * b for a, b in zip(boresight, unit_direction(target)))
        angle = math.degrees(math.acos(max(-1., min(1., cosine))))
    half_fov = settings.get("field_of_view_half_angle_deg", 180.)
    if type(half_fov) not in (int, float) or not 0. <= half_fov <= 180.:
        raise ValueError("视场半角须在 0 至 180 度之间")
    rate = settings.get("frame_rate_hz")
    bits = settings.get("bits_per_frame")
    exposure = settings.get("integration_time_s")
    if (rate is None) != (bits is None) or (rate is None and exposure is not None):
        raise ValueError("帧采集须同时设置帧率和每帧数据量")
    if rate is not None:
        if type(rate) not in (int, float) or not math.isfinite(rate) or rate <= 0.:
            raise ValueError("帧率须为有限正数")
        if type(bits) is not int or bits < 1:
            raise ValueError("每帧数据量须为正整数")
        exposure = 1. / rate if exposure is None else exposure
        if type(exposure) not in (int, float) or not 0. < exposure <= 1. / rate:
            raise ValueError("积分时间须为正数且不得超过帧周期")
    return SensorAcquisition(angle, half_fov, rate, bits, exposure)


@dataclass
class ExposureClock:
    config: SensorAcquisition
    elapsed_s: float = 0.
    released: int = 0

    def seconds_until_frames(self, frames):
        final_frame = self.released + frames - 1
        return max(0.0, self.config.integration_time_s + final_frame / self.config.frame_rate_hz - self.elapsed_s)

    def advance(self, active_s):
        if active_s <= 0.:
            self.elapsed_s = 0.
            self.released = 0
            return 0
        self.elapsed_s += active_s
        exposure = self.config.integration_time_s
        if self.elapsed_s + 1e-12 < exposure:
            return 0
        slots = 1 + math.floor((self.elapsed_s - exposure) * self.config.frame_rate_hz + 1e-10)
        new_frames = slots - self.released
        self.released = slots
        return new_frames
