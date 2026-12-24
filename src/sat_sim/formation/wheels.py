"""V4 deputy balanced, orthogonal reaction wheels at the centre of mass."""

import numpy as np


class WheelSet:
    def __init__(self, sc, cfg, dt):
        from Basilisk.architecture import messaging
        from Basilisk.simulation import reactionWheelStateEffector
        from Basilisk.utilities import macros, simIncludeRW

        self.cfg = cfg
        # Three wheel housings and one shared equipment plate. Backward Euler.
        g = cfg.wheel_conductance
        self.capacity_rate = np.array([cfg.wheel_capacity] * 3 + [900.0]) / dt
        network = np.diag(self.capacity_rate + np.array([g] * 3 + [3 * g + 0.6]))
        network[3, :3] = network[:3, 3] = -g
        self.thermal_inverse = np.linalg.inv(network)
        self.resources = dict(
            battery_left_wh=cfg.battery_wh * cfg.initial_soc,
            soc=cfg.initial_soc,
            wheel_c=[cfg.sink_c] * 3,
            plate_c=cfg.sink_c,
            heat_w=[cfg.idle_w] * 3,
            coil_w=0.0,
            coil_wh=0.0,
            load_w=3 * cfg.idle_w,
            unserved_wh=0.0,
        )

        self.factory = simIncludeRW.rwFactory()
        self.native = reactionWheelStateEffector.ReactionWheelStateEffector()
        self.devices = [
            self.factory.create(
                "custom",
                axis.tolist(),
                Js=cfg.wheel_js,
                Omega=0.0,
                Omega_max=cfg.wheel_speed / macros.RPM,
                u_max=cfg.wheel_limit_nm,
                useMaxTorque=True,
                useMinTorque=False,
                useRWfriction=cfg.viscous > 0,
                cViscous=cfg.viscous,
                fCoulomb=0.0,
                label="RW" + str(i + 1),
            )
            for i, axis in enumerate(np.eye(3))
        ]
        self.factory.addToSpacecraft("deputy_wheels", self.native, sc)
        self.payload = messaging.ArrayMotorTorqueMsgPayload()
        self.msg = messaging.ArrayMotorTorqueMsg().write(self.payload)
        self.native.rwMotorCmdInMsg.subscribeTo(self.msg)
        self.active = False
        self.field = self.dipole = self.magnetic = np.zeros(3)
        self.energy = np.zeros(3)
        self.committed = True
        self.initial = None
        self.request = np.zeros(3)
        self.clipped = np.zeros(3, dtype=bool)

    def speeds(self):
        return np.array([d.Omega for d in self.devices])

    def unload(self, position, body, radius, budget=1.0, early=False):
        # Aligned centred Earth dipole, field sampled at the control boundary.
        c = self.cfg
        distance = np.linalg.norm(position)
        r = np.array(position) / distance
        self.field = body.T @ (
            3.12e-5
            * (radius / distance) ** 3
            * (np.array([0.0, 0.0, 1.0]) - 3 * r[2] * r)
        )
        h = self.speeds() * c.wheel_js
        ratio = max(abs(h)) / (c.wheel_speed * c.wheel_js)
        self.active = c.unload and (
            early
            or (ratio > c.stop_fraction if self.active else ratio >= c.start_fraction)
        )
        m = (
            np.cross(self.field, -h / 200) / (self.field @ self.field)
            if self.active
            else np.zeros(3)
        )
        # Raise the current floor with stored momentum, restoring full authority at 75%.
        self.dipole = (
            m
            * max(budget, min(1.0, (ratio - 0.45) / 0.30))
            * min(1.0, c.dipole_am2 / max(np.linalg.norm(m), 1e-20))
        )
        self.magnetic = np.cross(self.dipole, self.field)
        return self.magnetic

    def drive(self, torque, dt, stamp, omega):
        c = self.cfg
        self.initial = (self.speeds(), omega)
        self.committed = False
        self.request = -np.asarray(torque) + c.viscous * self.initial[0]
        motor = np.clip(self.request, -c.wheel_limit_nm, c.wheel_limit_nm)
        speed = self.speeds()
        # Reserve 0.1 rad/s for the body-rate change during the command.
        bound = (
            np.maximum(0.0, c.wheel_speed - 0.1 - np.sign(motor) * speed)
            * c.wheel_js
            / dt
        )
        self.clipped = np.abs(motor) > bound + 1e-12
        self.payload.motorTorque = np.clip(motor, -bound, bound).tolist() + [0.0] * 33
        self.msg.write(self.payload, stamp)
        self.native.UpdateState(stamp)

    def read(self, omega, dt):
        speed = self.speeds()
        motor = np.array([d.u_current for d in self.devices])
        c = self.cfg
        mean = np.zeros(3)
        power = np.full(3, c.idle_w)
        if self.initial is not None:
            start, body = self.initial
            if c.viscous:
                mean = (
                    c.wheel_js * (speed - start + np.asarray(omega) - body) / dt - motor
                )
            # Trapezoidal mechanical output, no credit for braking.
            power += (
                np.maximum(0.0, motor * start) + np.maximum(0.0, motor * speed)
            ) / (2 * c.efficiency)
        energy = self.energy if self.committed else self.energy + power * dt / 3600
        return dict(
            friction_nm=[float(d.frictionTorque) for d in self.devices],
            mean_friction_nm=mean.tolist(),
            power_w=power.tolist(),
            energy_wh=energy.tolist(),
            unloading=bool(self.active),
            field_b_t=self.field.tolist(),
            dipole_am2=self.dipole.tolist(),
            magnetic_nm=self.magnetic.tolist(),
            speed_rad_s=speed.tolist(),
            momentum_nms=(self.cfg.wheel_js * speed).tolist(),
            motor_nm=motor.tolist(),
            requested_nm=self.request.tolist(),
            torque_limited=(
                abs(self.request) > self.cfg.wheel_limit_nm + 1e-12
            ).tolist(),
            speed_limited=self.clipped.tolist(),
            saturated=(abs(speed) >= self.cfg.wheel_speed - 1e-9).tolist(),
        )

    def advance_resources(self, rw, dt):
        # Called once after the last event, never on a telemetry read.
        c = self.cfg
        prev = self.resources
        current = self.dipole / c.coil_am2_per_a
        coil = float(current @ current) * c.coil_ohm
        load = sum(rw["power_w"]) + coil
        remaining = prev["battery_left_wh"] - load * dt / 3600
        start = self.initial[0]
        end = np.array(rw["speed_rad_s"])
        # Motor work stored in rotor kinetic energy isn't heat. Dissipative
        # braking and viscous losses are deposited at the corresponding wheel.
        heat = (
            np.array(rw["power_w"])
            - np.array(rw["motor_nm"]) * (start + end) / 2
            + c.viscous * (start**2 + end**2) / 2
        )
        old = np.array([*prev["wheel_c"], prev["plate_c"]])
        temp = self.thermal_inverse @ (
            self.capacity_rate * old + np.array([*heat, coil + 0.6 * c.sink_c])
        )
        self.resources = dict(
            battery_left_wh=max(remaining, 0.0),
            soc=max(remaining, 0.0) / c.battery_wh,
            wheel_c=temp[:3].tolist(),
            plate_c=float(temp[3]),
            heat_w=heat.tolist(),
            coil_w=coil,
            coil_wh=prev["coil_wh"] + coil * dt / 3600,
            load_w=load,
            unserved_wh=prev["unserved_wh"] + max(-remaining, 0.0),
        )
