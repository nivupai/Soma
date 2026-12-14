"""EEG side of the demo: BIDS runs -> clean epochs -> evoked responses and noise covariance.

ds000117 stores the 70 EEG channels inside the Elekta MEG FIF files, with the digitized
electrode positions and head-shape points in the FIF ``dig``. MEG channels are dropped: this is
an EEG demo of Soma's skull and scalp, and MEG barely sees the skull.
"""

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from soma.sourcemap.config import EegConfig


@dataclass(frozen=True)
class RunFiles:
    raw: Path
    events: Path
    channels: Path | None


def run_files(bids: Path, subject: str, cfg: EegConfig) -> list[RunFiles]:
    folder = bids / subject / f"ses-{cfg.session}" / "meg"
    out = []
    for run in cfg.runs:
        stem = f"{subject}_ses-{cfg.session}_task-{cfg.task}_run-{run:02d}"
        raw = folder / f"{stem}_meg.fif"
        events = folder / f"{stem}_events.tsv"
        if not raw.exists() or not events.exists():
            raise FileNotFoundError(f"Missing BIDS run {run}: {raw.name} / {events.name}")
        channels = folder / f"{stem}_channels.tsv"
        out.append(RunFiles(raw, events, channels if channels.exists() else None))
    return out


def read_tsv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def channel_types(channels_tsv: Path | None, fallback: dict[str, str]) -> dict[str, str]:
    """EOG/ECG/misc channel types from BIDS channels.tsv, else the configured fallback."""
    mapping = {"EOG": "eog", "HEOG": "eog", "VEOG": "eog", "ECG": "ecg", "MISC": "misc"}
    types: dict[str, str] = {}
    if channels_tsv is not None:
        for row in read_tsv(channels_tsv):
            kind = row.get("type", "").upper()
            if kind in mapping:
                types[row["name"]] = mapping[kind]
    return types or dict(fallback)


def bids_bad_channels(channels_tsv: Path | None) -> list[str]:
    if channels_tsv is None:
        return []
    return [r["name"] for r in read_tsv(channels_tsv) if r.get("status", "good").lower() == "bad"]


def events_from_tsv(
    path: Path,
    sfreq: float,
    first_samp: int,
    conditions: dict[str, tuple[int, ...]],
    delay_s: float,
) -> tuple[Any, dict[str, int]]:
    """MNE events array from BIDS events.tsv onsets (s, from the start of the recording).

    Rows are matched on the trigger ``value`` column; each condition gets code 1, 2, ...
    """
    codes = {name: i + 1 for i, name in enumerate(conditions)}
    lookup = {int(v): codes[name] for name, values in conditions.items() for v in values}
    rows = []
    for row in read_tsv(path):
        try:
            trial = int(float(row.get("value", "nan")))
        except ValueError:
            continue
        if trial not in lookup:
            continue
        onset = float(row["onset"]) + delay_s
        rows.append([int(round(onset * sfreq)) + first_samp, 0, lookup[trial]])
    if not rows:
        raise ValueError(f"No events of {sorted(lookup)} in {path.name}")
    events = np.array(sorted(rows), dtype=int)
    return events, codes


def robust_bad_channels(data: Any, names: list[str], z: float) -> list[str]:
    """Channels whose log-variance or mean |correlation| is a robust outlier (|z| > z)."""
    if len(names) < 4:
        return []
    logvar = np.log(np.var(data, axis=1) + 1e-30)
    corr = np.abs(np.corrcoef(data))
    np.fill_diagonal(corr, np.nan)
    mean_corr = np.nanmean(corr, axis=1)

    def zscore(v: Any) -> Any:
        med = np.median(v)
        mad = np.median(np.abs(v - med)) * 1.4826
        return (v - med) / max(mad, 1e-12)

    flagged = (np.abs(zscore(logvar)) > z) | (zscore(mean_corr) < -z) | ~np.isfinite(logvar)
    return [n for n, f in zip(names, flagged, strict=True) if f]


def load_run(files: RunFiles, cfg: EegConfig) -> tuple[Any, Any, dict[str, int], dict[str, Any]]:
    """Read one run: channel types, events, band-pass filter and BIDS bad channels."""
    import mne

    raw = mne.io.read_raw_fif(files.raw, preload=False, verbose="ERROR")
    types = {
        k: v
        for k, v in channel_types(files.channels, cfg.channel_types).items()
        if k in raw.ch_names
    }
    raw.set_channel_types(types, verbose="ERROR")
    raw.pick(["eeg", "eog", "ecg", "stim"], exclude=[], verbose="ERROR")
    raw.load_data(verbose="ERROR")
    events, codes = events_from_tsv(
        files.events, raw.info["sfreq"], raw.first_samp, cfg.conditions, cfg.stimulus_delay_s
    )
    raw.filter(cfg.l_freq, cfg.h_freq, picks=["eeg", "eog"], verbose="ERROR")
    raw.info["bads"] = sorted(set(raw.info["bads"]) | set(bids_bad_channels(files.channels)))
    receipt = {
        "file": files.raw.name,
        "channel_types_set": types,
        "bads_bids": bids_bad_channels(files.channels),
        "events": {name: int(np.sum(events[:, 2] == code)) for name, code in codes.items()},
    }
    return raw, events, codes, receipt


@dataclass
class EegResult:
    evokeds: dict[str, Any]
    noise_cov: Any
    info: Any
    receipt: dict[str, Any]


def regress_eog(epochs: Any) -> Any:
    """Least-squares EOG regression per EEG channel, on whatever reference the data has.

    Regression is linear and so is the average reference, so regressing first and adding
    the reference afterwards equals MNE's reference-then-``EOGRegression`` (checked on
    ds000117 run 1 to 1e-13 uV). MNE's own class refuses EEG without an average reference,
    which here must wait until the bad channels of all runs are known.
    """
    import mne

    out = epochs.copy()
    eeg = mne.pick_types(out.info, eeg=True, exclude="bads")
    eog = mne.pick_types(out.info, eog=True)
    data = out.get_data(copy=True)
    artifact = data[:, eog] - data[:, eog].mean(-1, keepdims=True)
    signal = data[:, eeg] - data[:, eeg].mean(-1, keepdims=True)
    a = artifact.transpose(1, 0, 2).reshape(len(eog), -1)
    y = signal.transpose(1, 0, 2).reshape(len(eeg), -1)
    coef = np.linalg.solve(a @ a.T, a @ y.T)  # (n_eog, n_eeg)
    data[:, eeg] -= np.einsum("ac,tas->tcs", coef, artifact)
    out._data = data
    return out


def epoch_bad_channels(epochs: Any, z: float) -> list[str]:
    """Robust outlier channels on epoched EEG (after eye-artifact regression)."""
    import mne

    picks = mne.pick_types(epochs.info, eeg=True, exclude="bads")
    names = [epochs.ch_names[i] for i in picks]
    data = epochs.get_data(picks=picks)
    return robust_bad_channels(np.transpose(data, (1, 0, 2)).reshape(len(picks), -1), names, z)


def prepare_eeg(bids: Path, subject: str, cfg: EegConfig) -> EegResult:
    """Epoch every run, pool them, and return evoked responses per condition + contrast.

    Order matters: eye artifacts are regressed out first (frontal channels otherwise look
    "bad" because they carry blinks), bad channels are then found on the cleaned epochs and
    pooled over runs, and only then is the average reference added, so every run carries the
    same reference projector and the runs can be concatenated.
    """
    import mne

    epochs_list = []
    receipts = []
    for files in run_files(bids, subject, cfg):
        raw, events, codes, receipt = load_run(files, cfg)
        epochs = mne.Epochs(
            raw,
            events,
            event_id=codes,
            tmin=cfg.tmin,
            tmax=cfg.tmax,
            baseline=None,
            picks=["eeg", "eog"],
            reject=None,
            preload=True,
            proj=False,
            verbose="ERROR",
        )
        if cfg.eog_regression and len(mne.pick_types(epochs.info, eog=True)):
            epochs = regress_eog(epochs)
            receipt["eog_regression"] = True
        receipt["bads_detected"] = epoch_bad_channels(epochs, cfg.bad_channel_z)
        receipts.append(receipt)
        epochs_list.append(epochs)
    bads = sorted(
        {b for e in epochs_list for b in e.info["bads"]}
        | {b for r in receipts for b in r["bads_detected"]}
    )
    for epochs in epochs_list:
        epochs.info["bads"] = list(bads)
        epochs.set_eeg_reference("average", projection=True, verbose="ERROR")
        epochs.apply_baseline(cfg.baseline, verbose="ERROR")
        epochs.resample(cfg.resample_hz, verbose="ERROR")
    # Device-to-head transforms differ per run but EEG lives in head coordinates already.
    epochs_all = mne.concatenate_epochs(epochs_list, on_mismatch="ignore", verbose="ERROR")
    epochs_all.pick("eeg", exclude="bads")
    epochs_all.apply_proj(verbose="ERROR")
    before = len(epochs_all)
    epochs_all.drop_bad(reject={"eeg": cfg.reject_peak_to_peak_uV * 1e-6}, verbose="ERROR")
    noise_cov = mne.compute_covariance(
        epochs_all, tmax=0.0, method="shrunk", rank="info", verbose="ERROR"
    )
    first, second = cfg.contrast
    if cfg.equalize_contrast_counts:
        epochs_all.equalize_event_counts([first, second], method="random", random_state=0)
    evokeds = {name: epochs_all[name].average() for name in cfg.conditions}
    evokeds["contrast"] = mne.combine_evoked([evokeds[first], evokeds[second]], weights=[1, -1])
    evokeds["contrast"].comment = f"{first} - {second}"
    receipt = {
        "runs": receipts,
        "bad_channels": bads,
        "n_eeg_channels_used": len(epochs_all.ch_names),
        "epochs_before_rejection": before,
        "epochs_kept": {name: len(epochs_all[name]) for name in cfg.conditions},
        "contrast_counts_equalized": cfg.equalize_contrast_counts,
        "reject_peak_to_peak_uV": cfg.reject_peak_to_peak_uV,
        "reference": "average (projection), added after bad-channel pooling",
        "stimulus_delay_s": cfg.stimulus_delay_s,
        "noise_covariance": "pre-stimulus baseline, shrunk",
    }
    return EegResult(evokeds, noise_cov, epochs_all.info, receipt)


def save_eeg(result: EegResult, folder: Path) -> None:
    import json

    import mne

    folder.mkdir(parents=True, exist_ok=True)
    mne.write_evokeds(
        folder / "ave.fif", list(result.evokeds.values()), overwrite=True, verbose="ERROR"
    )
    result.noise_cov.save(folder / "noise-cov.fif", overwrite=True, verbose="ERROR")
    (folder / "eeg.json").write_text(
        json.dumps({**result.receipt, "conditions": list(result.evokeds)}, indent=2)
    )


def load_eeg(folder: Path) -> EegResult | None:
    import json

    import mne

    if not (folder / "eeg.json").exists():
        return None
    receipt = json.loads((folder / "eeg.json").read_text())
    evokeds = mne.read_evokeds(folder / "ave.fif", verbose="ERROR")
    named = dict(zip(receipt.pop("conditions"), evokeds, strict=True))
    cov = mne.read_cov(folder / "noise-cov.fif", verbose="ERROR")
    return EegResult(named, cov, named["contrast"].info, receipt)


__all__ = [
    "EegResult",
    "RunFiles",
    "channel_types",
    "events_from_tsv",
    "load_eeg",
    "prepare_eeg",
    "robust_bad_channels",
    "run_files",
    "save_eeg",
]
