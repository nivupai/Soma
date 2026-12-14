"""Forward model on the Soma BEM and a minimum-norm inverse on the subject's cortex."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from soma.sourcemap.config import InverseConfig


def source_space(subject: str, subjects_dir: Path, spacing: str, cache: Path) -> Any:
    import mne

    path = cache / f"{subject}-{spacing}-src.fif"
    if path.exists():
        return mne.read_source_spaces(path, verbose="ERROR")
    src = mne.setup_source_space(
        subject,
        spacing=spacing,
        surface="white",
        subjects_dir=subjects_dir,
        add_dist=False,
        verbose="ERROR",
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    mne.write_source_spaces(path, src, overwrite=True, verbose="ERROR")
    return src


def forward(info: Any, trans: Any, src: Any, bem: Any, mindist_mm: float) -> Any:
    import mne

    return mne.make_forward_solution(
        info,
        trans=trans,
        src=src,
        bem=bem,
        meg=False,
        eeg=True,
        mindist=mindist_mm,
        n_jobs=1,
        verbose="ERROR",
    )


@dataclass
class InverseResult:
    stcs: dict[str, Any]  # condition -> SourceEstimate (dSPM magnitude by default)
    window_values: dict[str, Any]  # condition -> per-source mean over the window
    inverse_operator: Any
    receipt: dict[str, Any]


def window_mean(stc: Any, window: tuple[float, float]) -> Any:
    times = stc.times
    mask = (times >= window[0]) & (times <= window[1])
    if not mask.any():
        raise ValueError(f"No source time points in window {window}")
    return np.asarray(stc.data[:, mask].mean(axis=1))


def invert(
    evokeds: dict[str, Any],
    fwd: Any,
    noise_cov: Any,
    cfg: InverseConfig,
    inverse_operator: Any = None,
) -> InverseResult:
    """Apply one fixed inverse operator to every condition (and the contrast)."""
    import mne
    from mne.minimum_norm import apply_inverse, make_inverse_operator

    info = evokeds["contrast"].info
    if inverse_operator is None:
        inverse_operator = make_inverse_operator(
            info, fwd, noise_cov, loose=cfg.loose, depth=cfg.depth, verbose="ERROR"
        )
    lambda2 = 1.0 / cfg.snr**2
    stcs = {
        name: apply_inverse(
            ev, inverse_operator, lambda2, method=cfg.method, pick_ori=None, verbose="ERROR"
        )
        for name, ev in evokeds.items()
    }
    values = {name: window_mean(stc, cfg.window_s) for name, stc in stcs.items()}
    peak = stcs["contrast"]
    vertex, time = peak.get_peak(tmin=cfg.window_s[0], tmax=cfg.window_s[1], vert_as_index=True)
    hemi = "lh" if vertex < len(peak.vertices[0]) else "rh"
    receipt = {
        "method": cfg.method,
        "snr": cfg.snr,
        "lambda2": lambda2,
        "loose": cfg.loose,
        "depth": cfg.depth,
        "window_s": list(cfg.window_s),
        "n_sources": int(sum(len(v) for v in peak.vertices)),
        "contrast_peak": {
            "hemisphere": hemi,
            "time_s": float(time),
            "value": float(peak.data[vertex].max()),
        },
        "mne": mne.__version__,
    }
    return InverseResult(stcs, values, inverse_operator, receipt)


def source_positions_mm(src: Any) -> Any:
    return np.vstack([s["rr"][s["vertno"]] for s in src]) * 1000.0


__all__ = [
    "InverseResult",
    "forward",
    "invert",
    "source_positions_mm",
    "source_space",
    "window_mean",
]
