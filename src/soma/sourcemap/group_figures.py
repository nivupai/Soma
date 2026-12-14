"""Figures for the group result: mean map, t map, significant regions and their stability."""

from pathlib import Path
from typing import Any

import numpy as np

from soma.sourcemap import figures
from soma.sourcemap.config import SourceMapConfig


def _t_bars(atlas_result: dict[str, Any], path: Path, title: str, n: int = 20) -> Path:
    plt = figures._matplotlib()
    regions = atlas_result["regions"]
    items = sorted(regions.items(), key=lambda kv: abs(kv[1]["t"]), reverse=True)[:n][::-1]
    names = [k for k, _ in items]
    t = np.array([v["t"] for _, v in items])
    # the baseline t can sit outside the range over draws, so widen the range to include it
    lo = np.minimum(np.array([v.get("t_draw_min", v["t"]) for _, v in items]), t)
    hi = np.maximum(np.array([v.get("t_draw_max", v["t"]) for _, v in items]), t)
    fwe = [v["p_fwe"] < atlas_result["alpha"] for _, v in items]
    colours = ["#c0392b" if s else "#95a5a6" for s in fwe]
    fig, ax = plt.subplots(figsize=(7.5, 0.3 * len(names) + 1.4))
    ax.barh(names, t, color=colours)
    ax.errorbar(t, names, xerr=[t - lo, hi - t], fmt="none", ecolor="#2c3e50", capsize=2, lw=1)
    ax.axvline(0, color="black", lw=0.6)
    ax.set_xlabel("paired t, faces vs scrambled (bars: range over head-model draws)")
    ax.set_title(title + "\nred = family-wise corrected p < 0.05", fontsize=10)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=200)
    plt.close(fig)
    return path


def group_figures(result: dict[str, Any], folder: Path, config: SourceMapConfig) -> dict[str, str]:
    lo, hi = config.inverse.window_s
    window = f"{int(lo * 1000)}-{int(hi * 1000)} ms"
    method = config.inverse.method
    paths: dict[str, Path | None] = {}
    for atlas, res in result["atlases"].items():
        regions = res["regions"]
        n = res["n_subjects"]
        alpha = res["alpha"]
        t = {k: v["t"] for k, v in regions.items()}
        tmax = float(np.nanmax(np.abs(list(t.values())))) if t else 1.0
        paths[f"mean_{atlas}"] = figures.region_map(
            {k: v["contrast_mean"] for k, v in regions.items()},
            atlas,
            folder / f"group-mean-{atlas}.png",
            title=f"Faces vs scrambled, {window}, mean of {n} subjects, {atlas}",
            label=method,
        )
        paths[f"t_{atlas}"] = figures.region_map(
            t,
            atlas,
            folder / f"group-t-{atlas}.png",
            cmap="RdBu_r",
            vmin=-tmax,
            vmax=tmax,
            title=f"Faces vs scrambled source strength, paired t over {n} subjects, {atlas}",
            label="t",
        )
        paths[f"significant_{atlas}"] = figures.region_map(
            {k: (v["t"] if v["p_fwe"] < alpha else float("nan")) for k, v in regions.items()},
            atlas,
            folder / f"group-significant-{atlas}.png",
            cmap="RdBu_r",
            vmin=-tmax,
            vmax=tmax,
            title=f"Significant regions (family-wise p < {alpha}), {n} subjects, {atlas}",
            label="t",
        )
        if res["n_draws"]:
            paths[f"stability_{atlas}"] = figures.region_map(
                {
                    k: (
                        v["significant_fwe_fraction"]
                        if (v["p_fwe"] < alpha or v["significant_fwe_fraction"] > 0)
                        else float("nan")
                    )
                    for k, v in regions.items()
                },
                atlas,
                folder / f"group-significance-stability-{atlas}.png",
                cmap="viridis",
                vmin=0.0,
                vmax=1.0,
                title=f"Share of {res['n_draws']} head models in which the region stays "
                f"significant, {atlas}",
                label="share of draws",
            )
        paths[f"bars_{atlas}"] = _t_bars(
            res, folder / f"group-top-{atlas}.png", f"Strongest face effects ({atlas}, n={n})"
        )
    return {k: str(v) for k, v in paths.items() if v is not None}


__all__ = ["group_figures"]
