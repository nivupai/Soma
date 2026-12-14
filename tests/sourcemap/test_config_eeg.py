"""Source-map config and EEG helpers on synthetic inputs (no participant data)."""

from pathlib import Path

import numpy as np
import pytest

from soma.sourcemap.config import load_config
from soma.sourcemap.eeg import (
    bids_bad_channels,
    channel_types,
    events_from_tsv,
    robust_bad_channels,
)

CONFIGS = Path(__file__).resolve().parents[2] / "configs"


def test_shipped_config_loads_and_expands(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SOMA_CHECKOUT", str(tmp_path))
    cfg = load_config(CONFIGS / "sourcemap-ds000117.yaml")
    assert cfg.subject == "sub-01"
    assert cfg.eeg.conditions["faces"] == (5, 6, 7, 13, 14, 15)
    assert cfg.eeg.runs == (1, 2)
    assert cfg.t1.name == "sub-01_ses-mri_T1w.nii.gz"
    assert len(cfg.skull.fold_models) == 3


def test_config_rejects_unknown_keys_and_bad_window(tmp_path) -> None:
    bad = tmp_path / "c.yaml"
    bad.write_text("eeg:\n  nonsense: 1\n")
    with pytest.raises(ValueError, match="Unknown EegConfig"):
        load_config(bad)
    bad.write_text("inverse:\n  window_s: [0.2, 0.1]\n")
    with pytest.raises(ValueError, match="increasing"):
        load_config(bad)


def test_overrides_and_output_path(tmp_path) -> None:
    cfg = load_config(None, subject="sub-07", output=str(tmp_path))
    assert cfg.out == tmp_path / "sub-07"


def test_events_from_bids_values(tmp_path) -> None:
    tsv = tmp_path / "events.tsv"
    tsv.write_text(
        "onset\tduration\ttrial_type\tvalue\tsample\n"
        "1.0\t0\tIniFF\t5\t1100\n"
        "2.0\t0\tbtnL\t256\t2200\n"
        "3.0\t0\tIniSF\t17\t3300\n"
        "4.0\t0\tDelUF\t15\t4400\n"
    )
    events, codes = events_from_tsv(
        tsv, 1100.0, 500, {"faces": (5, 15), "scrambled": (17,)}, delay_s=0.0345
    )
    assert codes == {"faces": 1, "scrambled": 2}
    assert events[:, 2].tolist() == [1, 2, 1]
    assert events[0, 0] == round((1.0 + 0.0345) * 1100) + 500


def test_channel_types_from_tsv_and_fallback(tmp_path) -> None:
    tsv = tmp_path / "channels.tsv"
    tsv.write_text("name\ttype\tstatus\nEEG001\tEEG\tgood\nEEG061\tEOG\tgood\nEEG063\tECG\tbad\n")
    assert channel_types(tsv, {}) == {"EEG061": "eog", "EEG063": "ecg"}
    assert bids_bad_channels(tsv) == ["EEG063"]
    assert channel_types(None, {"EEG064": "misc"}) == {"EEG064": "misc"}


def test_robust_bad_channels_flags_noisy_and_flat() -> None:
    rng = np.random.default_rng(0)
    common = rng.standard_normal(5000)
    data = common + 0.3 * rng.standard_normal((20, 5000))
    data[3] *= 40.0  # very noisy
    data[7] = 1e-9 * rng.standard_normal(5000)  # flat and uncorrelated
    names = [f"EEG{i:03d}" for i in range(20)]
    flagged = robust_bad_channels(data, names, 5.0)
    assert "EEG003" in flagged and "EEG007" in flagged
    assert len(flagged) == 2


def test_group_config_uses_all_runs_and_own_output(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SOMA_CHECKOUT", str(tmp_path))
    cfg = load_config(CONFIGS / "sourcemap-ds000117-group.yaml", subject="sub-07")
    assert cfg.eeg.runs == (1, 2, 3, 4, 5, 6)
    assert cfg.eeg.stimulus_delay_s == 0.0  # events.tsv onsets already include the ~34 ms
    assert cfg.out.name == "sub-07" and cfg.out.parent.name == "soma-sourcemap-group"
