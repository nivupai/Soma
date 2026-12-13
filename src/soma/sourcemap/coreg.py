"""EEG-to-MRI coregistration: BIDS anatomical landmarks, then ICP on Soma's scalp.

The MRI fiducials come from the T1w sidecar (``AnatomicalLandmarkCoordinates``, voxel indices
of the T1 file); the head-frame fiducials, EEG electrodes and extra head-shape points come from
the FIF digitization. The fiducial fit gives the starting transform, ICP on the digitized
head-shape points against the Soma scalp surface refines it, and the residual distances are
reported per point.
"""

import json
from pathlib import Path
from typing import Any

import nibabel as nib
import numpy as np
from scipy.spatial import cKDTree

from soma.anatomy.fs_skull import tkr_to_scanner

FIDUCIALS = ("LPA", "NAS", "RPA")


def mri_fiducials_m(t1_json: Path, t1_nifti: Path, recon_t1_mgz: Path) -> dict[str, Any]:
    """BIDS voxel landmarks -> FreeSurfer surface-RAS (MNE 'mri' frame), metres."""
    landmarks = json.loads(t1_json.read_text()).get("AnatomicalLandmarkCoordinates")
    if not landmarks or not set(FIDUCIALS) <= set(landmarks):
        raise ValueError(f"{t1_json.name} has no LPA/NAS/RPA AnatomicalLandmarkCoordinates")
    affine = nib.load(t1_nifti).affine  # type: ignore[attr-defined]
    to_tkr = np.linalg.inv(tkr_to_scanner(recon_t1_mgz))
    out = {}
    for name in FIDUCIALS:
        voxel = np.r_[np.asarray(landmarks[name], dtype=float), 1.0]
        scanner_mm = affine @ voxel
        out[name] = (to_tkr @ scanner_mm)[:3] / 1000.0
    return out


def head_points(info: Any) -> dict[str, Any]:
    """Head-frame fiducials, EEG electrode and extra head-shape points from ``info['dig']``."""
    from mne.io.constants import FIFF

    fid_names = {
        FIFF.FIFFV_POINT_LPA: "LPA",
        FIFF.FIFFV_POINT_NASION: "NAS",
        FIFF.FIFFV_POINT_RPA: "RPA",
    }
    fids: dict[str, Any] = {}
    eeg, extra = [], []
    for d in info["dig"] or []:
        if d["coord_frame"] != FIFF.FIFFV_COORD_HEAD:
            continue
        if d["kind"] == FIFF.FIFFV_POINT_CARDINAL:
            fids[fid_names[d["ident"]]] = np.asarray(d["r"], dtype=float)
        elif d["kind"] == FIFF.FIFFV_POINT_EEG:
            eeg.append(d["r"])
        elif d["kind"] == FIFF.FIFFV_POINT_EXTRA:
            extra.append(d["r"])
    if set(fids) != set(FIDUCIALS):
        raise ValueError("Digitization lacks the three head fiducials")
    return {
        "fiducials": fids,
        "eeg": np.asarray(eeg, float).reshape(-1, 3),
        "extra": np.asarray(extra, float).reshape(-1, 3),
    }


def rigid_fit(source: Any, target: Any, *, scale: bool = False) -> Any:
    """Least-squares rigid (Kabsch) 4x4 map taking ``source`` points onto ``target``."""
    src, dst = np.asarray(source, float), np.asarray(target, float)
    mu_s, mu_d = src.mean(axis=0), dst.mean(axis=0)
    h = (src - mu_s).T @ (dst - mu_d)
    u, s, vt = np.linalg.svd(h)
    d = np.sign(np.linalg.det(vt.T @ u.T))
    rotation = vt.T @ np.diag([1.0, 1.0, d]) @ u.T
    factor = float(np.sum(s * [1.0, 1.0, d]) / np.sum((src - mu_s) ** 2)) if scale else 1.0
    out = np.eye(4)
    out[:3, :3] = factor * rotation
    out[:3, 3] = mu_d - factor * rotation @ mu_s
    return out


def apply(matrix: Any, points: Any) -> Any:
    pts = np.asarray(points, float).reshape(-1, 3)
    return pts @ matrix[:3, :3].T + matrix[:3, 3]


def icp(
    points: Any,
    surface: Any,
    start: Any,
    *,
    iterations: int = 50,
    trim_mm: float = 20.0,
    fiducials: tuple[Any, Any] | None = None,
    fiducial_weight: float = 1.0,
) -> tuple[Any, list[float]]:
    """Point-to-nearest-vertex ICP, rigid, with outlier trimming and optional fiducial anchor.

    ``fiducials`` = (head-frame, MRI-frame) arrays kept in the fit with ``fiducial_weight``
    copies each, so the nose and ears stop the head sliding along the smooth scalp.
    """
    tree = cKDTree(surface)
    matrix = np.array(start, float)
    history = []
    for _ in range(iterations):
        moved = apply(matrix, points)
        distance, index = tree.query(moved)
        keep = distance < trim_mm / 1000.0
        src, dst = np.asarray(points)[keep], surface[index[keep]]
        if fiducials is not None and fiducial_weight > 0:
            reps = max(int(round(fiducial_weight)), 1)
            src = np.vstack([src] + [fiducials[0]] * reps)
            dst = np.vstack([dst] + [fiducials[1]] * reps)
        update = rigid_fit(src, dst)
        history.append(float(np.mean(distance[keep]) * 1000))
        if np.allclose(update, matrix, atol=1e-7):
            break
        matrix = update
    return matrix, history


def fit_metrics(
    matrix: Any, points: dict[str, Any], shape: Any, head_f: Any, mri_f: Any, tree: Any
) -> dict[str, Any]:
    eeg = tree.query(apply(matrix, points["eeg"]))[0] * 1000 if len(points["eeg"]) else []
    dist = tree.query(apply(matrix, shape))[0] * 1000
    fid = np.linalg.norm(apply(matrix, head_f) - mri_f, axis=1) * 1000
    return {
        "fiducial_error_mm": dict(zip(FIDUCIALS, fid.round(2).tolist(), strict=True)),
        "fiducial_error_mean_mm": float(fid.mean()),
        "head_shape_to_scalp_mm": {
            "mean": float(np.mean(dist)),
            "median": float(np.median(dist)),
            "p95": float(np.percentile(dist, 95)),
        },
        "eeg_to_scalp_mm": {
            "median": float(np.median(eeg)) if len(eeg) else None,
            "p95": float(np.percentile(eeg, 95)) if len(eeg) else None,
            "max": float(np.max(eeg)) if len(eeg) else None,
        },
    }


def coregister(
    info: Any,
    mri_fids: dict[str, Any],
    scalp_rr: Any,
    *,
    min_height_m: float = 0.01,
    fiducial_weights: tuple[float, ...] = (2.0, 10.0),
    max_fiducial_error_mm: float = 10.0,
) -> tuple[Any, dict[str, Any]]:
    """head -> MRI rigid transform (4x4, metres) and a receipt with residuals in mm.

    Only points at least ``min_height_m`` above the fiducial plane (head-frame z) enter the
    ICP and the residuals: ds000117 T1s are defaced, so nose/face digitization (and the nose
    reference electrode) has no scalp to match. Candidates are the fiducial-only fit and ICP
    at each fiducial weight; the one with the smallest median head-shape distance whose mean
    fiducial error stays under ``max_fiducial_error_mm`` is used, and all are reported.
    """
    points = head_points(info)
    head_f = np.array([points["fiducials"][n] for n in FIDUCIALS])
    mri_f = np.array([mri_fids[n] for n in FIDUCIALS])
    start = rigid_fit(head_f, mri_f)
    everything = np.vstack([points["extra"], points["eeg"]])
    shape = everything[everything[:, 2] >= min_height_m]
    upper = {**points, "eeg": points["eeg"][points["eeg"][:, 2] >= min_height_m]}
    tree = cKDTree(scalp_rr)
    candidates: dict[str, Any] = {"fiducials_only": (start, [])}
    for weight in fiducial_weights:
        matrix, history = icp(
            shape, np.asarray(scalp_rr), start, fiducials=(head_f, mri_f), fiducial_weight=weight
        )
        candidates[f"icp_fiducial_weight_{weight:g}"] = (matrix, history)
    report = {
        name: {**fit_metrics(m, upper, shape, head_f, mri_f, tree), "icp_history_mm": h}
        for name, (m, h) in candidates.items()
    }
    allowed = [n for n, r in report.items() if r["fiducial_error_mean_mm"] <= max_fiducial_error_mm]
    chosen = min(
        allowed or ["fiducials_only"], key=lambda n: report[n]["head_shape_to_scalp_mm"]["median"]
    )
    matrix = candidates[chosen][0]
    receipt = {
        "method": "BIDS landmark fiducial fit, then trimmed rigid ICP on digitized head shape "
        "+ EEG points above the fiducial plane against the Soma scalp (fiducials as anchors)",
        "n_head_shape_points": int(len(points["extra"])),
        "n_eeg_points": int(len(points["eeg"])),
        "n_points_used": int(len(shape)),
        "min_height_above_fiducial_plane_m": min_height_m,
        "chosen": chosen,
        **report[chosen],
        "candidates": report,
        "all_eeg_to_scalp_mm_including_low": fit_metrics(
            matrix, points, everything, head_f, mri_f, tree
        )["eeg_to_scalp_mm"],
        "head_to_mri": matrix.tolist(),
    }
    return matrix, receipt


def to_mne_trans(matrix: Any) -> Any:
    import mne

    return mne.transforms.Transform("head", "mri", np.asarray(matrix, float))


__all__ = [
    "apply",
    "coregister",
    "fit_metrics",
    "head_points",
    "icp",
    "mri_fiducials_m",
    "rigid_fit",
    "to_mne_trans",
]
