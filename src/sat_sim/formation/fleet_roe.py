"""Forced J2 reference and local near-circular relative elements for final train hold."""

from math import sin, cos, sqrt
from dataclasses import dataclass
import numpy as np
from .triangle import VALVE


class ChiefFrame:
    """Moving RTN frame including normal acceleration and nodal precession."""

    def gravity(self, r):
        r2 = r @ r
        scale = self.factor / r2
        g = -self.mu / (r2 * sqrt(r2))
        a = g * (1 + scale * (1 - 5 * r[2] ** 2 / r2)) * r
        a[2] += 2 * g * scale * r[2]
        return a

    def __init__(self, r, v, axes, mu, radius, j2):
        self.r, self.v, self.axes, self.mu = r, v, axes, mu
        self.factor = 1.5 * j2 * radius**2
        length = sqrt(r @ r)
        self.n = sqrt(mu / length**3)
        self.a = self.gravity(r)
        radial, transverse, _ = axes @ v
        _, at, an = axes @ self.a
        wx, wz = an / transverse, transverse / length
        # Directional derivative of acceleration along the chief velocity.
        jerk_n = (
            axes[2] @ (self.gravity(r + 0.05 * v) - self.gravity(r - 0.05 * v)) / 0.1
        )
        dx = (jerk_n - wx * (2 * at - wz * radial)) / transverse
        dz = (at - 2 * radial * wz) / length
        self.spin = np.array([[0, -wz, 0], [wz, 0, -wx], [0, wx, 0]])
        self.curvature = self.spin @ self.spin + np.array(
            [[0, -dz, 0], [dz, 0, -dx], [0, dx, 0]]
        )

    def reference(self, target, error, v):
        # Preserve the commanded RTN baseline. A free J2 trajectory does not
        # maintain constant spacing. Account for the force needed to constrain it.
        offset = self.axes.T @ target
        vref = self.v + self.axes.T @ (self.spin @ target)
        aref = self.a + self.axes.T @ (self.curvature @ target)
        required = self.axes @ (aref - self.gravity(self.r + offset))
        rate = self.axes @ (v - vref) - self.spin @ error
        x, y, z = error
        u, b, w = rate / self.n
        # Length-scaled quasi-nonsingular ROE in the local orbital phase:
        # da, a*dlambda, a*de projected on R and -T, a*di on -T and R.
        elements = np.array([4 * x + 2 * b, y - 2 * u, 3 * x + 2 * b, u, z, w])
        return RelativeState(self.axes, self.n, elements, required)


@dataclass
class RelativeState:
    axes: np.ndarray
    n: float
    elements: np.ndarray
    required: np.ndarray

    def telemetry(self):
        return dict(
            elements_m=self.elements.tolist(), required_rtn_m_s2=self.required.tolist()
        )

    def coast(self, h):
        # Propagate relative eccentricity/inclination and secular longitude
        # drift. Freeze the local differential J2 forcing over the short arc.
        a, longitude, c, s, i, j = self.elements
        angle = self.n * h
        ca, sa = cos(angle), sin(angle)
        ec, es = c * ca - s * sa, s * ca + c * sa
        pos = np.array([a - ec, longitude - 1.5 * a * angle + 2 * es, i * ca + j * sa])
        vel = self.n * np.array([es, 2 * ec - 1.5 * a, j * ca - i * sa])
        return pos - 0.5 * h * h * self.required, vel - h * self.required

    def impulse(self, rotation, mass, peak, tolerance, speed, dt):
        horizon = max(40.0, 4 * dt)
        transform = rotation.T @ self.axes.T
        p, v = self.coast(horizon)
        coast, rate = transform @ p, transform @ v
        x, _ = self.coast(0.0)
        span = horizon - dt / 2
        weight = (0.6 * horizon) ** 2
        dv = -(span * coast + weight * rate) / (span**2 + weight)
        bit = peak * VALVE.min_pulse_s
        trial = np.sign(dv) * np.maximum(abs(dv) * mass, bit)
        future = coast + span * trial / mass
        cost = future**2 + weight * (rate + trial / mass) ** 2
        safe = (
            (abs(transform @ x) < 0.38 * tolerance)
            & (abs(coast) < 0.43 * tolerance)
            & (abs(rate) < 0.32 * speed)
        )
        return np.where(safe | (cost >= coast**2 + weight * rate**2), 0.0, trial)
