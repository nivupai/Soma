"""End-to-end runner: T1 + EEG in, atlas maps with head-model uncertainty out.

Each stage writes its result under ``<output>/<subject>/`` and is skipped when that result
already exists, so an interrupted run resumes where it stopped (``soma-queue`` friendly).
"""

import json
import time
from pathlib import Path
from typing import Any

import numpy as np

from soma.sourcemap import coreg, figures, regions
from soma.sourcemap.config import SourceMapConfig, expand
from soma.sourcemap.eeg import load_eeg, prepare_eeg, save_eeg
from soma.sourcemap.headmodel import (
    HeadModel,
    build_head_model,
    dense_scalp_mri,
    make_bem,
    shift_surface,
)
from soma.sourcemap.inverse import forward, invert, source_positions_mm, source_space
from soma.sourcemap.uncertainty import (
    error_scales_mm,
    peak_shift_mm,
    perturb,
    skull_conductivity,
    summarise,
)

MAP_CONDITION = "contrast"
MAX_DRAW_ATTEMPTS = 4  # redraw a perturbed head model that still fails the BEM nesting check


def log(message: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    print(f"[sourcemap {stamp}] {message}", flush=True)


def align(values: Any, vertices: list[Any], target: list[Any], fill: Any) -> tuple[Any, int]:
    """Re-index per-source values onto ``target`` vertices; missing ones take ``fill``."""
    out = np.array(fill, dtype=float, copy=True)
    missing = 0
    offset_in, offset_out = 0, 0
    for hemi in range(2):
        index = {int(v): i for i, v in enumerate(vertices[hemi])}
        for j, v in enumerate(target[hemi]):
            i = index.get(int(v))
            if i is None:
                missing += 1
            else:
                out[offset_out + j] = values[offset_in + i]
        offset_in += len(vertices[hemi])
        offset_out += len(target[hemi])
    return out, missing


def stage_eeg(config: SourceMapConfig) -> Any:
    folder = config.out / "eeg"
    cached = load_eeg(folder)
    if cached is not None:
        return cached
    log("EEG: preprocessing runs " + ", ".join(str(r) for r in config.eeg.runs))
    result = prepare_eeg(config.bids, config.subject, config.eeg)
    save_eeg(result, folder)
    return load_eeg(folder)


def stage_coreg(config: SourceMapConfig, info: Any, head: HeadModel) -> tuple[Any, dict[str, Any]]:
    path = config.out / "coreg" / "head-to-mri.json"
    if path.exists():
        receipt = json.loads(path.read_text())
        return np.asarray(receipt["head_to_mri"]), receipt
    log("Coregistration: BIDS landmarks + ICP on the Soma scalp")
    t1_json = config.t1.with_name(config.t1.name.replace(".nii.gz", ".json"))
    recon = config.fs_subjects / config.subject / "mri" / "T1.mgz"
    fids = coreg.mri_fiducials_m(t1_json, config.t1, recon)
    matrix, receipt = coreg.coregister(info, fids, dense_scalp_mri(config))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(receipt, indent=2))
    return matrix, receipt


def forward_for(
    config: SourceMapConfig,
    surfaces: dict[str, Any],
    tris: dict[str, Any],
    conductivities: tuple[float, float, float],
    info: Any,
    trans: Any,
    src: Any,
) -> Any:
    bem = make_bem(surfaces, tris, conductivities)
    return forward(info, coreg.to_mne_trans(trans), src, bem, config.inverse.mindist_mm)


def stage_uncertainty(
    config: SourceMapConfig,
    head: HeadModel,
    eeg: Any,
    trans: Any,
    src: Any,
    baseline: Any,
    atlases: list[Any],
    morph: Any,
) -> tuple[list[dict[str, Any]], list[Any], list[dict[str, Any]]]:
    cfg = config.uncertainty
    folder = config.out / "uncertainty"
    folder.mkdir(parents=True, exist_ok=True)
    scales = error_scales_mm(head, cfg)
    base_vertices = baseline.stcs[MAP_CONDITION].vertices
    base_values = baseline.window_values[MAP_CONDITION]
    region_draws, value_draws, receipts = [], [], []
    for k in range(cfg.draws):
        # v3: dropped sources are NaN, and each condition's region values are kept for the
        # group-level faces vs scrambled test
        path = folder / f"draw-v3-{k:03d}.json"
        if path.exists():
            saved = json.loads(path.read_text())
        else:
            log(f"Uncertainty: head-model draw {k + 1} of {cfg.draws}")
            for attempt in range(MAX_DRAW_ATTEMPTS):
                # attempt 0 keeps the original seed, so finished draws stay reproducible
                seed = [cfg.seed, k] if attempt == 0 else [cfg.seed, k, attempt]
                rng = np.random.default_rng(seed)
                surfaces, nest = perturb(
                    head,
                    scales,
                    rng,
                    cfg,
                    config.skull.inner_outer_gap_mm,
                    config.skull.outer_scalp_gap_mm,
                )
                sigma = skull_conductivity(
                    config.bem.conductivities_scalp_skull_brain_S_m,
                    rng,
                    cfg.skull_conductivity_log_sd,
                )
                try:
                    fwd = forward_for(config, surfaces, head.tris, sigma, eeg.info, trans, src)
                    break
                except RuntimeError as error:
                    if "inside" not in str(error) or attempt == MAX_DRAW_ATTEMPTS - 1:
                        raise
                    log(f"Draw {k + 1}: perturbed surfaces still cross ({error}); redrawing")
            nest["attempts"] = attempt + 1
            result = invert(eeg.evokeds, fwd, eeg.noise_cov, config.inverse)
            values, missing = align(
                result.window_values[MAP_CONDITION],
                result.stcs[MAP_CONDITION].vertices,
                base_vertices,
                np.full(len(base_values), np.nan),
            )
            saved = {
                "values": values.tolist(),
                "condition_regions": condition_regions(
                    result, base_vertices, baseline, atlases, morph, config.subject
                ),
                "missing_sources": missing,
                "skull_conductivity": sigma[1],
                "nesting": nest,
                "peak": result.receipt["contrast_peak"],
            }
            path.write_text(json.dumps(saved))
        values = np.asarray(saved["values"])
        value_draws.append(values)
        region_draws.append(
            regions.all_region_values(
                values, base_vertices, atlases, morph, config.subject, fill=base_values
            )
        )
        receipts.append(
            {k: v for k, v in saved.items() if k not in ("values", "condition_regions")}
        )
    return region_draws, value_draws, receipts


def condition_regions(
    result: Any,
    base_vertices: list[Any],
    baseline: Any,
    atlases: list[Any],
    morph: Any,
    subject: str,
) -> dict[str, dict[str, dict[str, float]]]:
    """Region values of every condition except the contrast (faces, scrambled, ...)."""
    out = {}
    for name, values in result.window_values.items():
        if name == MAP_CONDITION:
            continue
        base = baseline.window_values[name]
        aligned, _ = align(
            values, result.stcs[name].vertices, base_vertices, np.full(len(base), np.nan)
        )
        out[name] = regions.all_region_values(
            aligned, base_vertices, atlases, morph, subject, fill=base
        )
    return out


def compare_regions(
    base: dict[str, dict[str, float]], other: dict[str, dict[str, float]]
) -> dict[str, dict[str, float]]:
    """Per atlas: Pearson r, median |relative change| and top-10 overlap between two maps."""
    out = {}
    for atlas, values in base.items():
        names = [n for n in values if np.isfinite(values[n]) and np.isfinite(other[atlas][n])]
        a = np.array([values[n] for n in names])
        b = np.array([other[atlas][n] for n in names])
        top_a = set(np.array(names)[np.argsort(a)[-10:]])
        top_b = set(np.array(names)[np.argsort(b)[-10:]])
        out[atlas] = {
            "pearson_r": float(np.corrcoef(a, b)[0, 1]),
            "median_abs_relative_change": float(np.median(np.abs(b - a) / np.abs(a))),
            "mean_relative_change": float(np.mean((b - a) / np.abs(a))),
            "top10_overlap": len(top_a & top_b) / 10.0,
        }
    return out


def stage_outer_skull_sensitivity(
    config: SourceMapConfig,
    head: HeadModel,
    eeg: Any,
    trans: Any,
    src: Any,
    baseline: Any,
    atlases: list[Any],
    morph: Any,
    base_regions: dict[str, Any],
) -> dict[str, Any]:
    shift = config.uncertainty.outer_skull_shift_mm
    path = config.out / "sensitivity" / f"outer-skull-v2-{shift:+.1f}mm.json"
    if path.exists():
        return dict(json.loads(path.read_text()))
    log(f"Sensitivity: outer skull moved {shift:+.1f} mm")
    surfaces, nest = shift_surface(
        head,
        "outer_skull",
        shift,
        inner_gap_mm=config.skull.inner_outer_gap_mm,
        outer_gap_mm=config.skull.outer_scalp_gap_mm,
    )
    fwd = forward_for(
        config,
        surfaces,
        head.tris,
        config.bem.conductivities_scalp_skull_brain_S_m,
        eeg.info,
        trans,
        src,
    )
    result = invert(eeg.evokeds, fwd, eeg.noise_cov, config.inverse)
    base_vertices = baseline.stcs[MAP_CONDITION].vertices
    values, missing = align(
        result.window_values[MAP_CONDITION],
        result.stcs[MAP_CONDITION].vertices,
        base_vertices,
        np.full(len(baseline.window_values[MAP_CONDITION]), np.nan),
    )
    shifted = regions.all_region_values(
        values,
        base_vertices,
        atlases,
        morph,
        config.subject,
        fill=baseline.window_values[MAP_CONDITION],
    )
    out = {
        "outer_skull_shift_mm": shift,
        "nesting": nest,
        "missing_sources": missing,
        "peak": result.receipt["contrast_peak"],
        "comparison": compare_regions(base_regions, shifted),
        "regions": shifted,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=1))
    return out


def run(config: SourceMapConfig, *, make_figures: bool = True) -> dict[str, Any]:
    started = time.perf_counter()
    out = config.out
    out.mkdir(parents=True, exist_ok=True)
    (out / "config.json").write_text(json.dumps(config.as_dict(), indent=2, default=str))

    log("Head model: Soma skull and scalp from the T1")
    head = build_head_model(config)
    eeg = stage_eeg(config)
    trans, coreg_receipt = stage_coreg(config, eeg.info, head)

    log("Forward + inverse on the baseline Soma head model")
    src = source_space(config.subject, config.fs_subjects, config.inverse.spacing, out / "source")
    fwd = forward_for(
        config,
        head.surfaces,
        head.tris,
        config.bem.conductivities_scalp_skull_brain_S_m,
        eeg.info,
        trans,
        src,
    )
    baseline = invert(eeg.evokeds, fwd, eeg.noise_cov, config.inverse)
    for name, stc in baseline.stcs.items():
        stc.save(
            out / "source" / f"{name}-{config.inverse.method}", overwrite=True, verbose="ERROR"
        )

    log("Regions: aparc (subject) and Schaefer (fsaverage)")
    regions.ensure_fsaverage(config.fs_subjects, expand(config.skull.freesurfer_home))
    atlases = [
        regions.load_atlas(
            a,
            config.subject,
            config.fs_subjects,
            expand(config.regions.schaefer_dir),
            config.regions.schaefer_networks,
        )
        for a in config.regions.atlases
    ]
    fwd_src = fwd["src"]
    morph = (
        regions.fsaverage_morph(fwd_src, config.subject, config.fs_subjects)
        if any(a.space == "fsaverage" for a in atlases)
        else None
    )
    vertices = baseline.stcs[MAP_CONDITION].vertices
    base_regions = regions.all_region_values(
        baseline.window_values[MAP_CONDITION], vertices, atlases, morph, config.subject
    )

    region_draws, value_draws, draw_receipts = stage_uncertainty(
        config, head, eeg, trans, fwd_src, baseline, atlases, morph
    )
    sensitivity = (
        stage_outer_skull_sensitivity(
            config, head, eeg, trans, fwd_src, baseline, atlases, morph, base_regions
        )
        if config.uncertainty.outer_skull_shift_mm
        else None
    )
    region_summary = summarise(base_regions, region_draws)
    positions = source_positions_mm(fwd_src)
    shifts = peak_shift_mm(baseline.window_values[MAP_CONDITION], value_draws, positions)
    per_source_sd = (
        np.nanstd(np.asarray(value_draws), axis=0, ddof=1)
        if len(value_draws) > 1
        else np.zeros(len(positions))
    )
    np.savez_compressed(
        out / "uncertainty" / "per-source.npz",
        baseline=baseline.window_values[MAP_CONDITION],
        sd=per_source_sd,
        positions_mm=positions,
    )
    (out / "regions.json").write_text(json.dumps(region_summary, indent=1))
    (out / "regions-conditions.json").write_text(
        json.dumps(
            condition_regions(baseline, vertices, baseline, atlases, morph, config.subject),
            indent=1,
        )
    )

    figure_paths: dict[str, str] = {}
    if make_figures:
        figure_paths = make_all_figures(
            config, head, eeg, trans, fwd_src, baseline, region_summary, per_source_sd
        )

    summary = {
        "subject": config.subject,
        "pipeline": "Soma head model -> EEG minimum-norm inverse -> yabplot atlas maps",
        "map": f"{config.inverse.method} source strength of "
        f"{config.eeg.contrast[0]} - {config.eeg.contrast[1]}, mean over the window",
        "readiness": head.receipt["readiness"],
        "head_model": head.receipt,
        "coregistration": coreg_receipt,
        "eeg": eeg.receipt,
        "inverse": baseline.receipt,
        "uncertainty": {
            "draws": len(value_draws),
            "error_model_mm": {
                "inner_skull": config.uncertainty.inner_skull_mm,
                "outer_skull": config.uncertainty.outer_skull_mm,
                "outer_scalp": config.uncertainty.outer_scalp_mm,
                "inner_vertex_map": config.uncertainty.use_inner_vertex_map,
            },
            "skull_conductivity_log_sd": config.uncertainty.skull_conductivity_log_sd,
            "peak_shift_mm": {
                "median": float(np.median(shifts)) if shifts else None,
                "max": float(np.max(shifts)) if shifts else None,
            },
            "median_region_cv": {
                a: float(np.nanmedian([r["cv"] for r in s.values()]))
                for a, s in region_summary.items()
            },
            "draws_detail": draw_receipts,
        },
        "outer_skull_sensitivity": (
            {k: v for k, v in sensitivity.items() if k != "regions"} if sensitivity else None
        ),
        "top_regions": {
            a: sorted(s, key=lambda n: s[n]["baseline"], reverse=True)[:10]
            for a, s in region_summary.items()
        },
        "figures": figure_paths,
        "wall_s": time.perf_counter() - started,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    log(f"Done in {summary['wall_s'] / 60:.1f} min -> {out}")
    return summary


def make_all_figures(
    config: SourceMapConfig,
    head: HeadModel,
    eeg: Any,
    trans: Any,
    src: Any,
    baseline: Any,
    region_summary: dict[str, Any],
    per_source_sd: Any,
) -> dict[str, str]:
    folder = config.out / "figures"
    paths: dict[str, Path | None] = {}
    points = coreg.head_points(eeg.info)
    electrodes = coreg.apply(trans, points["eeg"])
    paths["head_model"] = figures.head_model(
        head.surfaces, head.tris, electrodes, folder / "head-model.png"
    )
    paths["evoked"] = figures.evoked_panel(
        eeg.evokeds, config.inverse.window_s, folder / "evoked.png", config.eeg.contrast
    )
    method = config.inverse.method
    lo, hi = config.inverse.window_s
    window = f"{int(lo * 1000)}-{int(hi * 1000)} ms"
    for atlas, summary in region_summary.items():
        base = {k: v["baseline"] for k, v in summary.items()}
        cv = {k: v["cv"] for k, v in summary.items()}
        stable = {
            k: (v["baseline"] if v["cv"] <= 0.1 else float("nan")) for k, v in summary.items()
        }
        paths[f"map_{atlas}"] = figures.region_map(
            base,
            atlas,
            folder / f"map-{atlas}.png",
            title=f"Faces vs scrambled, {window}, {atlas}",
            label=f"{method}",
        )
        paths[f"uncertainty_{atlas}"] = figures.region_map(
            cv,
            atlas,
            folder / f"uncertainty-{atlas}.png",
            cmap="viridis",
            vmin=0.0,
            title=f"Head-model uncertainty over skull + scalp draws, {atlas}",
            label="SD / value",
        )
        paths[f"stable_{atlas}"] = figures.region_map(
            stable,
            atlas,
            folder / f"stable-{atlas}.png",
            title=f"Stable to head-model error (SD < 10 % of value), {atlas}",
            label=f"{method}",
        )
        paths[f"top_{atlas}"] = figures.top_regions(
            summary,
            folder / f"top-regions-{atlas}.png",
            title=f"Strongest regions ({atlas}), error bars = head-model SD",
        )
    values = baseline.window_values[MAP_CONDITION]
    paths["surface_map"] = figures.subject_surface_map(
        values,
        src,
        config.fs_subjects,
        config.subject,
        folder / "surface-map.png",
        title=f"Faces vs scrambled, {window}, subject's own cortex",
        label=f"{method}",
    )
    paths["surface_sd"] = figures.subject_surface_map(
        per_source_sd,
        src,
        config.fs_subjects,
        config.subject,
        folder / "surface-sd.png",
        title="Head-model SD per source",
        label=f"SD of {method}",
        cmap="viridis",
    )
    return {k: str(v) for k, v in paths.items() if v is not None}


__all__ = ["align", "run"]
