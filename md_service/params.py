"""Validated simulation parameters. Pure pydantic -- importable (and tested) without OpenMM."""
from typing import Literal

from pydantic import BaseModel, Field, model_validator

MAX_STEPS = 50_000_000        # 100 ns at 2 fs
MAX_ATOMS = 300_000           # what a 6 GB laptop GPU runs comfortably


class SimulationParams(BaseModel):
    """One explicit-solvent MD run: protein (no ligands in this version), amber14 force field,
    PME, Langevin middle integrator, Monte Carlo barostat."""

    steps: int = Field(500_000, ge=1_000, le=MAX_STEPS, description="production steps (500k at 2 fs = 1 ns)")
    equilibration_steps: int = Field(50_000, ge=0, le=5_000_000)
    dt_fs: float = Field(2.0, ge=1.0, le=4.0, description="timestep; above 2 fs hydrogen mass is repartitioned to 1.5 amu")
    temperature_k: float = Field(300.0, ge=250.0, le=400.0)
    pressure_bar: float = Field(1.0, ge=0.5, le=10.0)
    ph: float = Field(7.0, ge=3.0, le=11.0)
    padding_nm: float = Field(1.0, ge=0.8, le=2.5, description="water padding around the protein")
    ionic_strength_m: float = Field(0.15, ge=0.0, le=1.0)
    water_model: Literal["tip3p", "tip4pew"] = "tip3p"
    platform: Literal["CUDA", "CPU"] = "CUDA"   # no silent fallback: CUDA unavailable -> the job fails and says so
    trajectory_interval: int | None = Field(None, ge=100, description="steps between frames; default ~500 frames")
    seed: int | None = None

    @model_validator(mode="after")
    def _interval_fits(self):
        if self.trajectory_interval and self.trajectory_interval > self.steps:
            raise ValueError("trajectory_interval is larger than steps: the trajectory would have no frames")
        return self

    def frame_interval(self) -> int:
        if self.trajectory_interval:
            return self.trajectory_interval
        return max(500, (self.steps // 500) // 500 * 500 or 500)

    @property
    def simulated_ns(self) -> float:
        return self.steps * self.dt_fs / 1e6
