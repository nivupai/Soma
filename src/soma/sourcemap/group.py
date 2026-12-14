"""Group-level source map across subjects, with head-model uncertainty carried through.

Every subject's ``soma sourcemap run`` leaves, per atlas region:

* ``regions.json``: the faces - scrambled contrast map (baseline head model) and its spread
  over the head-model draws;
* ``regions-conditions.json``: each condition's source strength (baseline head model);
* ``uncertainty/draw-v3-XXX.json``: each condition's region values for every perturbed head
  model.

The group test is a paired faces vs scrambled comparison of the region source strength across
subjects. dSPM magnitudes are positive, so the contrast map itself cannot be tested against
zero; the paired condition difference can. P values come from an exact sign-flip permutation
test (2^n flips for n <= 16 subjects, else random flips), family-wise corrected with the max-|t|
distribution and also FDR corrected (Benjamini-Hochberg).

Trial counts: dSPM divides by the noise of the average, which shrinks with sqrt(trials), so a
condition with more trials gets larger dSPM values everywhere (ds000117 has about twice as many
face as scrambled trials). Unless the subject's run already equalised the counts, each
condition's values are rescaled to the smaller count of the pair: value * sqrt(n_min / n). This
is exact for the signal part (MNE scales noise and source covariances together, so only the
dSPM normaliser changes). The condition with fewer trials keeps a higher noise floor in the
magnitude, which makes this direction of the test (more trials vs fewer) conservative.

Head-model uncertainty: the same test is repeated once per head-model draw, using every
subject's draw ``k``. Each region then reports how often it stays significant and how much
its t value moves.
"""

import json
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from typing import Any

import numpy as np

CONTRAST = ("faces", "scrambled")


@dataclass
class SubjectRegions:
    subject: str
    contrast: dict[str, dict[str, float]]  # atlas -> region -> contrast map (baseline)
    conditions: dict[str, dict[str, dict[str, float]]]  # condition -> atlas -> region -> value
    draws: list[dict[str, dict[str, dict[str, float]]]]  # per draw, as ``conditions``
    summary: dict[str, Any]

    def count_scale(self, condition: str) -> float:
        """Factor that puts this condition's dSPM on the smaller trial count of the contrast."""
        eeg = self.summary.get("eeg", {})
        kept = eeg.get("epochs_kept") or {}
        if eeg.get("contrast_counts_equalized") or not all(c in kept for c in CONTRAST):
            return 1.0
        n_min = min(kept[c] for c in CONTRAST)
        return float(np.sqrt(n_min / kept[condition])) if kept[condition] else 1.0


def load_subject(folder: Path) -> SubjectRegions | None:
    """A subject's finished outputs, or None when its run is incomplete."""
    needed = [folder / n for n in ("regions.json", "regions-conditions.json", "summary.json")]
    if not all(p.exists() for p in needed):
        return None
    regions = json.loads((folder / "regions.json").read_text())
    draws = []
    for path in sorted((folder / "uncertainty").glob("draw-v3-*.json")):
        saved = json.loads(path.read_text())
        if "condition_regions" in saved:
            draws.append(saved["condition_regions"])
    return SubjectRegions(
        subject=folder.name,
        contrast={a: {n: v["baseline"] for n, v in r.items()} for a, r in regions.items()},
        conditions=json.loads((folder / "regions-conditions.json").read_text()),
        draws=draws,
        summary=json.loads((folder / "summary.json").read_text()),
    )


def sign_flips(n: int, max_exact: int = 16, n_random: int = 50000, seed: int = 0) -> Any:
    """Sign-flip matrix (flips x n). Exact for small n; the identity row is always first."""
    if n <= max_exact:
        flips = np.array(list(product((1.0, -1.0), repeat=n)))
    else:
        rng = np.random.default_rng(seed)
        flips = rng.choice((1.0, -1.0), size=(n_random, n))
        flips[0] = 1.0
    return flips


def t_values(diffs: Any) -> Any:
    """One-sample t of each column (subjects x regions); NaN where the SD is zero."""
    n = diffs.shape[0]
    mean = diffs.mean(axis=0)
    sd = diffs.std(axis=0, ddof=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(sd > 0, mean / (sd / np.sqrt(n)), np.nan)


def fdr_bh(p: Any) -> Any:
    """Benjamini-Hochberg adjusted p values (NaN kept)."""
    p = np.asarray(p, dtype=float)
    out = np.full_like(p, np.nan)
    ok = np.isfinite(p)
    vals = p[ok]
    if not len(vals):
        return out
    order = np.argsort(vals)
    ranked = vals[order] * len(vals) / np.arange(1, len(vals) + 1)
    ranked = np.minimum.accumulate(ranked[::-1])[::-1]
    adjusted = np.empty_like(vals)
    adjusted[order] = np.minimum(ranked, 1.0)
    out[ok] = adjusted
    return out


def permutation_test(diffs: Any, flips: Any) -> dict[str, Any]:
    """Two-sided sign-flip test per region with max-|t| FWER and BH-FDR correction."""
    observed = t_values(diffs)
    n_flips = flips.shape[0]
    centred = np.nan_to_num(diffs)
    n = diffs.shape[0]
    ok = np.isfinite(observed)
    # flipped means and SDs without building a (flips x subjects x regions) array
    mean = flips @ centred / n
    sq = (centred**2).sum(axis=0) / n  # sign does not change squares
    var = (sq - mean**2) * n / (n - 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        t_null = np.where(var > 0, mean / np.sqrt(var / n), 0.0)
    abs_null = np.abs(t_null[:, ok])
    abs_obs = np.abs(observed[ok])
    p_unc = np.full(observed.shape, np.nan)
    p_fwe = np.full(observed.shape, np.nan)
    p_unc[ok] = (abs_null >= abs_obs - 1e-12).sum(axis=0) / n_flips
    max_null = abs_null.max(axis=1) if abs_null.size else np.zeros(n_flips)
    p_fwe[ok] = (max_null[:, None] >= abs_obs - 1e-12).sum(axis=0) / n_flips
    return {"t": observed, "p": p_unc, "p_fwe": p_fwe, "p_fdr": fdr_bh(p_unc)}


def region_matrix(rows: list[dict[str, float]], names: list[str]) -> Any:  # subjects x regions
    return np.array([[r.get(n, np.nan) for n in names] for r in rows], dtype=float)


def complete_names(rows: list[dict[str, float]]) -> list[str]:
    """Regions with a finite value in every subject (sorted)."""
    names = set(rows[0])
    for r in rows[1:]:
        names &= set(r)
    return sorted(n for n in names if all(np.isfinite(r[n]) for r in rows))


def group_atlas(
    subjects: list[SubjectRegions], atlas: str, alpha: float = 0.05, equalize: bool = True
) -> dict[str, Any]:
    a, b = CONTRAST

    def scaled(s: SubjectRegions, values: dict[str, float], condition: str) -> dict[str, float]:
        f = s.count_scale(condition) if equalize else 1.0
        return {k: v * f for k, v in values.items()}

    cond_a = [scaled(s, s.conditions[a][atlas], a) for s in subjects]
    cond_b = [scaled(s, s.conditions[b][atlas], b) for s in subjects]
    contrast = [s.contrast[atlas] for s in subjects]
    names = complete_names(cond_a + cond_b + contrast)
    diffs = region_matrix(cond_a, names) - region_matrix(cond_b, names)
    flips = sign_flips(len(subjects))
    base = permutation_test(diffs, flips)
    contrast_m = region_matrix(contrast, names)

    n_draws = min((len(s.draws) for s in subjects), default=0)
    draw_t, draw_sig_fwe, draw_sig_fdr = [], [], []
    for k in range(n_draws):
        da = region_matrix([scaled(s, s.draws[k][a][atlas], a) for s in subjects], names)
        db = region_matrix([scaled(s, s.draws[k][b][atlas], b) for s in subjects], names)
        res = permutation_test(da - db, flips)
        draw_t.append(res["t"])
        draw_sig_fwe.append(res["p_fwe"] < alpha)
        draw_sig_fdr.append(res["p_fdr"] < alpha)
    t_draws = np.array(draw_t) if draw_t else np.empty((0, len(names)))

    out: dict[str, Any] = {}
    for i, name in enumerate(names):
        entry = {
            "contrast_mean": float(contrast_m[:, i].mean()),
            "contrast_sd": float(contrast_m[:, i].std(ddof=1)),
            "faces_minus_scrambled_mean": float(diffs[:, i].mean()),
            "t": float(base["t"][i]),
            "p": float(base["p"][i]),
            "p_fwe": float(base["p_fwe"][i]),
            "p_fdr": float(base["p_fdr"][i]),
        }
        if n_draws:
            entry.update(
                {
                    "t_draw_sd": float(np.nanstd(t_draws[:, i], ddof=1)) if n_draws > 1 else 0.0,
                    "t_draw_min": float(np.nanmin(t_draws[:, i])),
                    "t_draw_max": float(np.nanmax(t_draws[:, i])),
                    "significant_fwe_fraction": float(np.mean([d[i] for d in draw_sig_fwe])),
                    "significant_fdr_fraction": float(np.mean([d[i] for d in draw_sig_fdr])),
                }
            )
        out[name] = entry
    return {
        "regions": out,
        "n_subjects": len(subjects),
        "n_regions": len(names),
        "n_flips": int(flips.shape[0]),
        "n_draws": n_draws,
        "alpha": alpha,
        "trial_count_scaling": {
            s.subject: {c: s.count_scale(c) if equalize else 1.0 for c in CONTRAST}
            for s in subjects
        },
    }


def subject_qc(s: SubjectRegions) -> dict[str, Any]:
    summary = s.summary
    eeg = summary.get("eeg", {})
    coreg = summary.get("coregistration", {})
    kept = eeg.get("epochs_kept", {})
    return {
        "subject": s.subject,
        "readiness": summary.get("readiness"),
        "eeg_channels": eeg.get("n_eeg_channels_used"),
        "bad_channels": eeg.get("bad_channels"),
        "epochs_before_rejection": eeg.get("epochs_before_rejection"),
        "epochs_kept": kept,
        "coreg_fit": coreg.get("chosen"),
        "coreg_fiducial_error_mean_mm": coreg.get("fiducial_error_mean_mm"),
        "coreg_eeg_to_scalp_median_mm": (coreg.get("eeg_to_scalp_mm") or {}).get("median"),
        "contrast_peak": summary.get("inverse", {}).get("contrast_peak"),
        "median_region_cv": summary.get("uncertainty", {}).get("median_region_cv"),
        "draws": len(s.draws),
    }


def run_group(
    output_root: Path,
    subjects: list[str],
    atlases: list[str],
    alpha: float = 0.05,
    equalize: bool = True,
    folder_name: str = "group",
) -> dict[str, Any]:
    loaded, missing = [], []
    for subject in subjects:
        s = load_subject(output_root / subject)
        if s is None:
            missing.append(subject)
        else:
            loaded.append(s)
    if len(loaded) < 3:
        raise RuntimeError(f"Need at least 3 finished subjects, have {len(loaded)}")
    result = {
        "subjects": [s.subject for s in loaded],
        "missing": missing,
        "test": "paired faces vs scrambled region source strength, exact sign-flip "
        "permutation (max-|t| FWER and BH-FDR), repeated over head-model draws",
        "trial_counts": "rescaled to the smaller count per subject (sqrt(n_min / n))"
        if equalize
        else "as run",
        "atlases": {a: group_atlas(loaded, a, alpha, equalize) for a in atlases},
        "qc": [subject_qc(s) for s in loaded],
    }
    folder = output_root / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "group.json").write_text(json.dumps(result, indent=1, default=_json_default))
    return result


def _json_default(value: Any) -> Any:
    if isinstance(value, np.generic):
        return value.item()
    return str(value)


__all__ = [
    "SubjectRegions",
    "complete_names",
    "fdr_bh",
    "group_atlas",
    "load_subject",
    "permutation_test",
    "run_group",
    "sign_flips",
    "t_values",
]
