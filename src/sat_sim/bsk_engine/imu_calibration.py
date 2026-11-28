"""Native IMU calibration shared by standalone and installed sensors."""
import math

import numpy as np

from .project_native_modules import ImuBiasRandomWalk


def configure_imu(imu, calibration, gyro_bias, accel_bias, seed):
    # Noise on the actual official Basilisk ImuSensor, distinct from
    # event-conditioned project ImuFaultInjector's base_noise_std_rad_s.
    # P is a square-root covariance (sigma), NOT variance (sigma^2).
    # Explicit A=0 is required with pinned Basilisk 2.11: its gyro
    # default is a random walk, not the operator-selected WHITE noise.
    native_gyro_sigma = calibration.get("imu_gyro_white_noise_std_rad_s", 0.)
    native_accel_sigma = calibration.get("imu_accel_white_noise_std_m_s2", 0.)
    if any(type(v) not in (int, float) for v in (native_gyro_sigma, native_accel_sigma)):
        raise ValueError("NATIVE_IMU_WHITE_NOISE_INVALID")
    native_gyro_sigma, native_accel_sigma = float(native_gyro_sigma), float(native_accel_sigma)
    if (not math.isfinite(native_gyro_sigma) or not 0. <= native_gyro_sigma <= .1
            or not math.isfinite(native_accel_sigma) or not 0. <= native_accel_sigma <= 1.):
        raise ValueError("NATIVE_IMU_WHITE_NOISE_INVALID")
    if native_gyro_sigma > 0. or native_accel_sigma > 0.:
        # No added noise or RNG state when both controls remain zero;
        # old scenarios retain their original native call graph.
        imu.RNGSeed = seed % 2**32
        zero = np.zeros((3, 3)).tolist()
        if native_gyro_sigma > 0.:
            imu.PMatrixGyro = (np.eye(3) * native_gyro_sigma).tolist()
            imu.setAMatrixGyro(zero)
        if native_accel_sigma > 0.:
            imu.PMatrixAccel = (np.eye(3) * native_accel_sigma).tolist()
            imu.setAMatrixAccel(zero)
    # DT-2 native LSB quantization on the official ImuSensor output, not
    # a Python telemetry post-processor. Basilisk setLSBs takes (accel, gyro)
    # in that order; either zero argument disables that channel.
    raw_gyro_lsb = calibration.get("imu_gyro_quantization_lsb_rad_s", 0.)
    raw_accel_lsb = calibration.get("imu_accel_quantization_lsb_m_s2", 0.)
    if any(type(v) not in (int, float) for v in (raw_gyro_lsb, raw_accel_lsb)):
        raise ValueError("NATIVE_IMU_QUANTIZATION_INVALID")
    gyro_lsb, accel_lsb = float(raw_gyro_lsb), float(raw_accel_lsb)
    if (not math.isfinite(gyro_lsb) or not 0. <= gyro_lsb <= .1
            or not math.isfinite(accel_lsb) or not 0. <= accel_lsb <= 1.):
        raise ValueError("NATIVE_IMU_QUANTIZATION_INVALID")
    # Omitted/zero controls leave Basilisk's original discretization
    # configuration untouched, for strict legacy-default compatibility.
    if gyro_lsb > 0. or accel_lsb > 0.:
        imu.setLSBs(accel_lsb, gyro_lsb)
    raw_gyro_walk = calibration.get("imu_gyro_bias_random_walk_std_rad_s_sqrt_s", 0.)
    raw_accel_walk = calibration.get("imu_accel_bias_random_walk_std_m_s2_sqrt_s", 0.)
    if any(type(v) not in (int, float) for v in (raw_gyro_walk, raw_accel_walk)):
        raise ValueError("NATIVE_IMU_BIAS_RANDOM_WALK_INVALID")
    gyro_walk_std = float(raw_gyro_walk)
    accel_walk_std = float(raw_accel_walk)
    if (not math.isfinite(gyro_walk_std) or not 0. <= gyro_walk_std <= .01
            or not math.isfinite(accel_walk_std) or not 0. <= accel_walk_std <= .1):
        raise ValueError("NATIVE_IMU_BIAS_RANDOM_WALK_INVALID")
    gyro_max = float(calibration.get("imu_gyro_max_rad_s", 0.0))
    accel_max = float(calibration.get("imu_accel_max_m_s2", 0.0))
    if not all(math.isfinite(v) for v in (gyro_max, accel_max)) or not (
        0 <= gyro_max <= 1000 and 0 <= accel_max <= 1000
    ):
        raise ValueError("NATIVE_IMU_SATURATION_OUT_OF_RANGE")
    # Zero means 'do not overwrite the upstream module default', so the
    # old nominal graph retains exactly its existing saturation behavior.
    if gyro_max > 0:
        imu.senRotMax = gyro_max
    if accel_max > 0:
        imu.senTransMax = accel_max
    imu_bias_walk = None
    if gyro_walk_std > 0. or accel_walk_std > 0.:
        imu_bias_walk = ImuBiasRandomWalk(
            imu,
            gyro_bias_rad_s=gyro_bias,
            accel_bias_m_s2=accel_bias,
            gyro_random_walk_std_rad_s_sqrt_s=gyro_walk_std,
            accel_random_walk_std_m_s2_sqrt_s=accel_walk_std,
            seed=seed,
        )
    return imu_bias_walk
