"""Finite-burn propulsion settings for the transfer workbench."""

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Engine(BaseModel):
    """Independent transfer configuration. Never changes the whole-spacecraft defaults."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    spacecraft_mass_kg: float = Field(100.0, ge=1, le=2000)
    propulsion_thruster_count: int = Field(2, ge=1, le=2)
    propulsion_thrust_n: float = Field(1.0, gt=0, le=50)
    propulsion_isp_s: float = Field(200.0, ge=1, le=5000)
    propulsion_initial_propellant_kg: float = Field(1.0, ge=0, le=100)
    propulsion_tank_capacity_kg: float = Field(2.0, gt=0, le=100)
    tank_unusable_residual_kg: float = Field(0.0, ge=0, le=100)
    propulsion_min_pulse_s: float = Field(0.05, gt=0, le=10)

    @model_validator(mode="after")
    def check_tank(self):
        if (
            not self.tank_unusable_residual_kg
            <= self.propulsion_initial_propellant_kg
            <= self.propulsion_tank_capacity_kg
        ):
            raise ValueError("须满足不可用余量 ≤ 初始推进剂质量 ≤ 贮箱容量")
        return self
