"""How much each brain region's EEG estimate moves when the head model is wrong by Soma's error.

Monte Carlo over plausible head models. Each draw displaces every BEM surface along its own
outward normal by a smooth random field whose mean absolute size equals Soma's measured error
for that surface:

* inner skull: 1.35 mm mean (development, 180 cases), shaped by the per-vertex error map of the
  final model (bundled, ico-5 watershed order) so the falx/sinus strip and the skull base move
  more than the convexity;
* outer skull: 1.58 mm; scalp: 1.13 mm (sealed v2 test), uniform over the surface;
* optionally the skull conductivity (log-normal).

Every draw is re-nested, gets its own BEM and forward model, and is inverted with the *same*
noise covariance, regularisation and inverse settings. The spread of the region values across
draws is the head-model part of the uncertainty: it does not include sensor noise, trial count,
coregistration or source-model error.
"""

import json
from importlib.resources import files
from typing import Any

import numpy as np

from soma.sourcemap.config import UncertaintyConfig
from soma.sourcemap.headmodel import (
    BOUNDARIES,
    HeadModel,
    enforce_nesting,
    ico_grade,
    ico_map,
    smooth_values,
    vertex_normals,
)

GAUSSIAN_MEAN_ABS = float(np.sqrt(2.0 / np.pi))  # E|z| for z ~ N(0, 1)


def inner_vertex_map(n_vertices: int) -> Any:
    """Bundled per-vertex inner-skull error (mm) at the BEM resolution, or None."""
    text = files("soma.resources").joinpath("sourcemap-inner-skull-vertex-error-v1.json")
    raw = json.loads(text.read_text())["median_abs_error_mm"]
    values = np.asarray([np.nan if v is None else v for v in raw], dtype=float)
    # Vertices outside the scored region (skull base, below the CT field) have no error
    # estimate; give them the median so they still move by a typical amount.
    values[~np.isfinite(values)] = float(np.nanmedian(values))
    grade = ico_grade(n_vertices)
    if grade > 5:
        return None
    return values[ico_map(5, grade)] if grade < 5 else values


def error_scales_mm(head: HeadModel, cfg: UncertaintyConfig) -> dict[str, Any]:
    """Per-vertex mean absolute displacement (mm) for each surface."""
    scales: dict[str, Any] = {}
    for name, target in (
        ("inner_skull", cfg.inner_skull_mm),
        ("outer_skull", cfg.outer_skull_mm),
        ("outer_scalp", cfg.outer_scalp_mm),
    ):
        n = len(head.surfaces[name])
        use_map = name == "inner_skull" and cfg.use_inner_vertex_map
        shape = inner_vertex_map(n) if use_map else None
        if shape is None or not np.all(np.isfinite(shape)) or shape.mean() <= 0:
            scales[name] = np.full(n, target)
        else:
            scales[name] = shape * (target / shape.mean())
    return scales


def smooth_field(tris: Any, rng: np.random.Generator, iterations: int) -> Any:
    """Zero-mean, unit-SD random field, spatially correlated by neighbour averaging."""
    n = int(tris.max()) + 1
    field = smooth_values(tris, rng.standard_normal(n), iterations)
    field -= field.mean()
    return field / max(float(field.std()), 1e-12)


def perturb(
    head: HeadModel,
    scales: dict[str, Any],
    rng: np.random.Generator,
    cfg: UncertaintyConfig,
    inner_gap_mm: float,
    outer_gap_mm: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    surfaces = {}
    displacement = {}
    for name in BOUNDARIES:
        rr, tris = head.surfaces[name], head.tris[name]
        sigma_mm = scales[name] / GAUSSIAN_MEAN_ABS
        d_mm = smooth_field(tris, rng, cfg.smoothing_iterations) * sigma_mm
        surfaces[name] = rr + vertex_normals(rr, tris) * (d_mm[:, None] / 1000.0)
        displacement[name] = d_mm
    nested, receipt = enforce_nesting(
        surfaces, head.tris, inner_gap_mm=inner_gap_mm, outer_gap_mm=outer_gap_mm
    )
    receipt["mean_abs_displacement_mm"] = {
        k: float(np.mean(np.abs(v))) for k, v in displacement.items()
    }
    return nested, receipt


def skull_conductivity(
    base: tuple[float, float, float], rng: np.random.Generator, log_sd: float
) -> tuple[float, float, float]:
    if log_sd <= 0:
        return base
    return (base[0], float(base[1] * np.exp(rng.normal(0.0, log_sd))), base[2])


def summarise(
    baseline: dict[str, dict[str, float]],
    draws: list[dict[str, dict[str, float]]],
    top_fraction: float = 0.1,
) -> dict[str, dict[str, dict[str, float]]]:
    """Per atlas and region: baseline, mean, SD, CV and how often it stays in the top set."""
    out: dict[str, dict[str, dict[str, float]]] = {}
    for atlas, base in baseline.items():
        names = [n for n in base if np.isfinite(base[n])]
        matrix = np.array([[d[atlas].get(n, np.nan) for n in names] for d in draws], dtype=float)
        k = max(1, int(round(top_fraction * len(names))))
        base_vals = np.array([base[n] for n in names])
        base_top = set(np.argsort(base_vals)[-k:])
        stay = np.zeros(len(names))
        for row in matrix:
            top = set(np.argsort(np.nan_to_num(row, nan=-np.inf))[-k:])
            for i in base_top & top:
                stay[i] += 1
        sd = np.nanstd(matrix, axis=0, ddof=1) if len(draws) > 1 else np.zeros(len(names))
        mean = np.nanmean(matrix, axis=0) if len(draws) else base_vals
        out[atlas] = {
            n: {
                "baseline": float(base_vals[i]),
                "mean": float(mean[i]),
                "sd": float(sd[i]),
                "cv": float(sd[i] / abs(base_vals[i])) if base_vals[i] != 0 else float("nan"),
                "top_set_stability": (
                    float(stay[i] / len(draws)) if (i in base_top and draws) else float("nan")
                ),
            }
            for i, n in enumerate(names)
        }
    return out


def peak_shift_mm(baseline_values: Any, draw_values: list[Any], positions_mm: Any) -> list[float]:
    """Distance between the baseline peak source and each draw's peak source (mm)."""
    base = positions_mm[int(np.nanargmax(baseline_values))]
    return [float(np.linalg.norm(positions_mm[int(np.nanargmax(v))] - base)) for v in draw_values]


__all__ = [
    "error_scales_mm",
    "inner_vertex_map",
    "peak_shift_mm",
    "perturb",
    "skull_conductivity",
    "smooth_field",
    "summarise",
]
