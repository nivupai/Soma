"""The results website must quote the committed aggregates exactly (to 2 decimals)."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SITE = json.loads((ROOT / "site" / "data" / "results.json").read_text())
V2 = json.loads((ROOT / "experiments" / "milestone33" / "skull-v2-aggregate.json").read_text())
V31 = json.loads((ROOT / "experiments" / "milestone33" / "skull-v31-aggregate.json").read_text())


def test_sealed_boundaries_match_v2_aggregate() -> None:
    test = SITE["sealed_test"]
    assert test["evaluable"] == V2["primary"]["evaluable_cases"]
    assert test["requested"] == V2["requested"]
    assert test["readiness"] == V2["decision"]["readiness"]
    for b in test["boundaries"]:
        agg = V2["primary"]["metrics"][b["id"]]
        assert b["mean_abs_mm"] == round(agg["mean_abs_mm"]["mean"], 2)
        assert b["ci95_mm"] == [round(v, 2) for v in agg["mean_abs_mm"]["CI95"]]
        assert b["hd95_mm"] == round(agg["HD95_mm"]["mean"], 2)
        assert b["bar_mm"] == V2["decision"]["limits_mm"][b["id"]]["mean_abs_mm"]
        assert b["passes"] == V2["decision"]["checks"][b["id"]]


def test_by_centre_matches_v2_aggregate() -> None:
    c = SITE["sealed_test"]["by_centre"]
    for i, centre in enumerate(c["centres"]):
        agg = V2["by_centre"][centre]
        assert c["n"][i] == agg["inner_skull"]["mean_abs_mm"]["n_subjects"]
        for key in ("inner_skull", "outer_skull", "outer_scalp"):
            assert c[key][i] == round(agg[key]["mean_abs_mm"]["mean"], 2)


def test_headline_sealed_tiles_match_v2_aggregate() -> None:
    for tile in SITE["headline"]:
        if tile["evidence"] == "sealed":
            agg = V2["primary"]["metrics"][tile["id"]]["mean_abs_mm"]
            assert tile["value_mm"] == round(agg["mean"], 2)


def test_head_and_neck_test_reported_as_inconclusive() -> None:
    study = next(s for s in SITE["studies"] if s["id"] == "skull_v31")
    assert study["evidence"] == "inconclusive"
    assert V31["primary"]["evaluable_cases"] == 0
    assert f"{V31['requested']} cases" in study["dataset"]


def test_no_head_claimed_validated() -> None:
    assert all(s["outcome"] != "VALIDATED" for s in SITE["studies"])
    assert "No head model is VALIDATED" in SITE["status_note"]
