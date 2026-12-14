"""Source values per atlas region, named the way yabplot names them.

* ``aparc`` (Desikan-Killiany) uses the subject's own recon-all annotation, so no
  registration error is added. yabplot calls the regions ``L_bankssts`` ... ``R_insula``.
* ``schaeferN`` (Schaefer 2018, 7 networks) lives on fsaverage: the source estimate is morphed
  to fsaverage (ico-5) with MNE's spherical registration, then averaged per parcel.
  yabplot names match the annotation names without the ``-lh`` / ``-rh`` suffix.
"""

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

SCHAEFER = re.compile(r"^schaefer(\d+)$")


def yabplot_name(label_name: str, atlas: str) -> str | None:
    """MNE label name -> yabplot region name (None for background/unknown)."""
    base, _, hemi = label_name.rpartition("-")
    if hemi not in ("lh", "rh"):
        base, hemi = label_name, ""
    if not base or base.lower() in ("unknown", "???") or base.startswith("Background"):
        return None
    if atlas == "aparc":
        return ("L_" if hemi == "lh" else "R_") + base
    return base


@dataclass(frozen=True)
class Atlas:
    name: str
    labels: list[Any]  # MNE Label objects in the space of the values they are applied to
    space: str  # "subject" or "fsaverage"


def ensure_fsaverage(subjects_dir: Path, freesurfer_home: Path) -> None:
    target = subjects_dir / "fsaverage"
    if not target.exists():
        source = freesurfer_home / "subjects" / "fsaverage"
        if not source.exists():
            raise FileNotFoundError(f"fsaverage not found at {source}")
        os.symlink(source, target)


def load_atlas(
    name: str, subject: str, subjects_dir: Path, schaefer_dir: Path, networks: int = 7
) -> Atlas:
    import mne

    if name == "aparc":
        labels = mne.read_labels_from_annot(
            subject, "aparc", subjects_dir=subjects_dir, verbose="ERROR"
        )
        return Atlas(name, labels, "subject")
    match = SCHAEFER.match(name)
    if not match:
        raise ValueError(f"Unknown atlas {name!r}; use aparc or schaeferN")
    parcels = int(match.group(1))
    labels = []
    for hemi in ("lh", "rh"):
        name_ = f"{hemi}.Schaefer2018_{parcels}Parcels_{networks}Networks_order.annot"
        annot = schaefer_dir / name_
        labels += mne.read_labels_from_annot(
            "fsaverage",
            annot_fname=str(annot),
            hemi=hemi,
            subjects_dir=subjects_dir,
            verbose="ERROR",
        )
    return Atlas(name, labels, "fsaverage")


def label_indices(vertices: list[Any], label: Any) -> Any:
    """Row indices into a SourceEstimate's data for the vertices inside ``label``."""
    hemi = 0 if label.hemi == "lh" else 1
    offset = 0 if hemi == 0 else len(vertices[0])
    _, idx, _ = np.intersect1d(vertices[hemi], label.vertices, return_indices=True)
    return idx + offset


def region_values(values: Any, vertices: list[Any], atlas: Atlas) -> dict[str, float]:
    """Mean of per-source ``values`` within each atlas region (NaN where no sources fall)."""
    out: dict[str, float] = {}
    for label in atlas.labels:
        name = yabplot_name(label.name, atlas.name)
        if name is None:
            continue
        idx = label_indices(vertices, label)
        inside = np.asarray(values)[idx]
        inside = inside[np.isfinite(inside)]
        out[name] = float(np.mean(inside)) if len(inside) else float("nan")
    return out


@dataclass
class Morph:
    morph: Any

    def vertices_to(self) -> list[Any]:
        return list(self.morph.vertices_to)

    def apply(self, values: Any, vertices: list[Any], subject: str) -> Any:
        import mne

        stc = mne.SourceEstimate(
            np.asarray(values)[:, None], vertices, tmin=0.0, tstep=1.0, subject=subject
        )
        return self.morph.apply(stc).data[:, 0]


def fsaverage_morph(src: Any, subject: str, subjects_dir: Path) -> Morph:
    import mne

    return Morph(
        mne.compute_source_morph(
            src,
            subject_from=subject,
            subject_to="fsaverage",
            subjects_dir=subjects_dir,
            spacing=5,
            verbose="ERROR",
        )
    )


def all_region_values(
    values: Any,
    vertices: list[Any],
    atlases: list[Atlas],
    morph: Morph | None,
    subject: str,
    fill: Any = None,
) -> dict[str, dict[str, float]]:
    """Region values per atlas. NaN sources (dropped by a perturbed forward model) are left
    out of subject-space regions; the fsaverage morph needs complete data, so there they take
    ``fill`` (the baseline values)."""
    out = {}
    morphed = None
    for atlas in atlases:
        if atlas.space == "subject":
            out[atlas.name] = region_values(values, vertices, atlas)
        else:
            if morph is None:
                raise ValueError("fsaverage atlas needs a morph")
            if morphed is None:
                complete = np.asarray(values, dtype=float)
                if fill is not None:
                    complete = np.where(np.isfinite(complete), complete, fill)
                morphed = morph.apply(complete, vertices, subject)
            out[atlas.name] = region_values(morphed, morph.vertices_to(), atlas)
    return out


__all__ = [
    "Atlas",
    "Morph",
    "all_region_values",
    "ensure_fsaverage",
    "fsaverage_morph",
    "label_indices",
    "load_atlas",
    "region_values",
    "yabplot_name",
]
