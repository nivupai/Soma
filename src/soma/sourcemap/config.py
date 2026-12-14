"""Configuration for the source-map pipeline (one YAML file, every free choice in one place)."""

import os
from dataclasses import MISSING, asdict, dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

import yaml


def expand(value: str | Path) -> Path:
    """``~`` and ``$VAR`` expansion so configs never hard-code a home directory."""
    return Path(os.path.expandvars(os.path.expanduser(str(value))))


@dataclass(frozen=True)
class SkullConfig:
    """How Soma's head surfaces are built from the T1 (see ``soma.sourcemap.headmodel``)."""

    # Improved inner-skull model: one gradient-boosted cascade per leave-one-centre-out fold
    # (training centres A, B, C). The demo averages the three folds' predictions.
    fold_models: tuple[str, ...] = ()
    # Simpler v3.2 model (all 180 cases, base features) used when the fold models are absent.
    fallback_model: str | None = None
    synthseg_command: str = (
        "~/soma-tools/run-synthseg.sh --i {input} --o {output} --robust --threads 4"
    )
    freesurfer_home: str = "/Applications/freesurfer/8.1.0"
    fs_license: str = "~/Downloads/license.txt"
    inner_outer_gap_mm: float = 1.0  # MNE BEM needs strictly nested, non-touching surfaces
    outer_scalp_gap_mm: float = 1.0


@dataclass(frozen=True)
class BemConfig:
    ico: int = 4
    conductivities_scalp_skull_brain_S_m: tuple[float, float, float] = (0.3, 0.006, 0.3)


@dataclass(frozen=True)
class EegConfig:
    task: str = "facerecognition"
    session: str = "meg"
    runs: tuple[int, ...] = (1, 2)
    l_freq: float = 1.0
    h_freq: float = 40.0
    resample_hz: float = 200.0
    tmin: float = -0.2
    tmax: float = 0.8
    baseline: tuple[float, float] = (-0.2, 0.0)
    reject_peak_to_peak_uV: float = 150.0
    # Extra shift added to events.tsv onsets. 0: in ds000117 the BIDS onsets already sit
    # 37 samples (33.6 ms) after the STI101 trigger, i.e. the projector delay is included.
    stimulus_delay_s: float = 0.0
    # BIDS events.tsv ``value`` trigger codes -> condition (dataset README): famous 5-7,
    # unfamiliar 13-15, scrambled 17-19 (initial, immediate and delayed repeats).
    conditions: dict[str, tuple[int, ...]] = field(
        default_factory=lambda: {
            "faces": (5, 6, 7, 13, 14, 15),
            "scrambled": (17, 18, 19),
        }
    )
    contrast: tuple[str, str] = ("faces", "scrambled")
    # ds000117 records EOG/ECG on EEG061-EEG064; channels.tsv says so, this is the fallback.
    channel_types: dict[str, str] = field(
        default_factory=lambda: {
            "EEG061": "eog",
            "EEG062": "eog",
            "EEG063": "ecg",
            "EEG064": "misc",
        }
    )
    bad_channel_z: float = 5.0
    eog_regression: bool = True
    # randomly drop trials so both contrast conditions average the same number (dSPM scales
    # with sqrt(trials), so unequal counts bias a faces vs scrambled comparison)
    equalize_contrast_counts: bool = False


@dataclass(frozen=True)
class InverseConfig:
    method: str = "dSPM"
    snr: float = 3.0
    loose: float = 0.2
    depth: float = 0.8
    spacing: str = "oct6"
    mindist_mm: float = 5.0
    window_s: tuple[float, float] = (0.13, 0.20)  # face-sensitive N170 / M170 window


@dataclass(frozen=True)
class RegionConfig:
    atlases: tuple[str, ...] = ("aparc", "schaefer200", "schaefer400")
    schaefer_dir: str = "/Volumes/YOTUO/soma-data/atlases/schaefer2018"
    schaefer_networks: int = 7


@dataclass(frozen=True)
class UncertaintyConfig:
    draws: int = 20
    seed: int = 20261212
    # Correlation length of the random surface displacement (geodesic smoothing steps on ico-4).
    smoothing_iterations: int = 8
    # Mean absolute surface error (mm). Inner skull uses the per-vertex map when available.
    inner_skull_mm: float = 1.35
    outer_skull_mm: float = 1.58
    outer_scalp_mm: float = 1.13
    use_inner_vertex_map: bool = True
    # Optional skull conductivity spread (log-normal sigma); 0 keeps geometry-only uncertainty.
    skull_conductivity_log_sd: float = 0.0
    # Deterministic sensitivity check: rerun with the outer skull moved along its normal by this
    # much (negative = inward, thinner skull). On ds000117 sub-01 the T1 bone band ends ~2.5 mm
    # inside the calibrated outer skull over the upper head. 0 disables the check.
    outer_skull_shift_mm: float = -2.5


@dataclass(frozen=True)
class SourceMapConfig:
    subject: str = "sub-01"
    bids_root: str = "/Volumes/YOTUO/soma-data/ds000117"
    mri_session: str = "mri"
    subjects_dir: str = "/Volumes/YOTUO/soma-data/ds000117/derivatives/freesurfer"
    output: str = "/Volumes/YOTUO/soma-data/ds000117/soma-sourcemap"
    skull: SkullConfig = field(default_factory=SkullConfig)
    bem: BemConfig = field(default_factory=BemConfig)
    eeg: EegConfig = field(default_factory=EegConfig)
    inverse: InverseConfig = field(default_factory=InverseConfig)
    regions: RegionConfig = field(default_factory=RegionConfig)
    uncertainty: UncertaintyConfig = field(default_factory=UncertaintyConfig)

    @property
    def out(self) -> Path:
        return expand(self.output) / self.subject

    @property
    def fs_subjects(self) -> Path:
        return expand(self.subjects_dir)

    @property
    def bids(self) -> Path:
        return expand(self.bids_root)

    @property
    def t1(self) -> Path:
        anat = self.bids / self.subject / f"ses-{self.mri_session}" / "anat"
        return anat / f"{self.subject}_ses-{self.mri_session}_T1w.nii.gz"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _build(cls: Any, values: dict[str, Any]) -> Any:
    known = {f.name: f for f in fields(cls)}
    unknown = set(values) - set(known)
    if unknown:
        raise ValueError(f"Unknown {cls.__name__} keys: {sorted(unknown)}")
    kwargs: dict[str, Any] = {}
    for name, value in values.items():
        factory = known[name].default_factory
        default = factory() if factory is not MISSING else None
        if is_dataclass(default) and isinstance(value, dict):
            kwargs[name] = _build(type(default), value)
        elif isinstance(value, list):
            kwargs[name] = tuple(tuple(v) if isinstance(v, list) else v for v in value)
        elif isinstance(value, dict):
            kwargs[name] = {k: tuple(v) if isinstance(v, list) else v for k, v in value.items()}
        else:
            kwargs[name] = value
    return cls(**kwargs)


def load_config(path: Path | None = None, **overrides: Any) -> SourceMapConfig:
    """Read a YAML config (all keys optional) and apply top-level overrides."""
    values: dict[str, Any] = {}
    if path is not None:
        loaded = yaml.safe_load(Path(path).read_text()) or {}
        if not isinstance(loaded, dict):
            raise ValueError("Source-map config must be a mapping")
        values.update(loaded)
    values.update({k: v for k, v in overrides.items() if v is not None})
    config: SourceMapConfig = _build(SourceMapConfig, values)
    if config.uncertainty.draws < 0 or config.bem.ico not in (3, 4, 5):
        raise ValueError("draws must be >= 0 and BEM ico 3, 4 or 5")
    low, high = config.inverse.window_s
    if not low < high:
        raise ValueError("Inverse window must be increasing")
    return config


__all__ = [
    "BemConfig",
    "EegConfig",
    "InverseConfig",
    "RegionConfig",
    "SkullConfig",
    "SourceMapConfig",
    "UncertaintyConfig",
    "expand",
    "load_config",
]
