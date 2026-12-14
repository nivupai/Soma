"""Figures: yabplot region maps, subject-surface maps, head model, evoked and top regions.

yabplot and pyvista render off-screen; on Linux without a display run under ``xvfb-run``. Every
figure function returns the path it wrote, or None when its optional dependency is missing, so
the numeric pipeline never fails because of plotting.
"""

from pathlib import Path
from typing import Any

import numpy as np

VIEWS = ["left_lateral", "right_lateral", "left_medial", "right_medial"]


def _matplotlib() -> Any:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    return plt


def region_map(
    values: dict[str, float],
    atlas: str,
    path: Path,
    *,
    title: str,
    cmap: str = "YlOrRd",
    vmin: float | None = None,
    vmax: float | None = None,
    label: str = "",
) -> Path | None:
    try:
        import yabplot
    except ImportError:
        return None
    plt = _matplotlib()
    regions = yabplot.get_atlas_regions(atlas, "cortical")
    data = {r: values.get(r, float("nan")) for r in regions}
    finite = np.array([v for v in data.values() if np.isfinite(v)])
    if not len(finite):
        return None
    lo = float(np.nanpercentile(finite, 2)) if vmin is None else vmin
    hi = float(np.nanpercentile(finite, 98)) if vmax is None else vmax
    path.parent.mkdir(parents=True, exist_ok=True)
    yabplot.plot_cortical(
        data=data,
        atlas=atlas,
        views=VIEWS,
        layout=(1, 4),
        figsize=(14, 3.6),
        cmap=cmap,
        vminmax=[lo, hi],
        nan_color=(0.85, 0.85, 0.85),
        display_type="matplotlib",
        cbar_kwargs={"label": label},
    )
    fig = plt.gcf()
    fig.suptitle(title, fontsize=11)
    fig.savefig(path, dpi=200, bbox_inches="tight")
    plt.close(fig)
    return path


def subject_surface_map(
    values: Any,
    src: Any,
    subjects_dir: Path,
    subject: str,
    path: Path,
    *,
    title: str,
    surface: str = "inflated",
    cmap: str = "YlOrRd",
    label: str = "",
) -> Path | None:
    """Per-source values painted on the subject's own surface (nearest source vertex)."""
    try:
        import pyvista as pv
        import yabplot
        from nibabel.freesurfer.io import read_geometry
    except ImportError:
        return None
    from scipy.spatial import cKDTree

    plt = _matplotlib()
    meshes = []
    offset = 0
    for hemi, s in zip(("lh", "rh"), src, strict=True):
        n = len(s["vertno"])
        hemi_values = np.asarray(values[offset : offset + n], float)
        offset += n
        white = s["rr"]  # all white-surface vertices of this hemisphere (metres)
        _, nearest = cKDTree(white[s["vertno"]]).query(white)
        coords, faces = read_geometry(str(subjects_dir / subject / "surf" / f"{hemi}.{surface}"))
        mesh = pv.PolyData(coords, np.c_[np.full(len(faces), 3), faces].ravel())
        mesh["Data"] = hemi_values[nearest]
        meshes.append(mesh)
    finite = np.asarray(values, float)
    path.parent.mkdir(parents=True, exist_ok=True)
    yabplot.plot_vertexwise(
        meshes[0],
        meshes[1],
        views=VIEWS,
        layout=(1, 4),
        figsize=(14, 3.6),
        cmap=cmap,
        vminmax=[float(np.nanpercentile(finite, 50)), float(np.nanpercentile(finite, 99.5))],
        display_type="matplotlib",
        cbar_kwargs={"label": label},
    )
    fig = plt.gcf()
    fig.suptitle(title, fontsize=11)
    fig.savefig(path, dpi=200, bbox_inches="tight")
    plt.close(fig)
    return path


def head_model(
    surfaces: dict[str, Any], tris: dict[str, Any], electrodes_mri_m: Any, path: Path
) -> Path | None:
    try:
        import pyvista as pv
    except ImportError:
        return None
    pv.OFF_SCREEN = True
    plotter = pv.Plotter(off_screen=True, shape=(1, 2), window_size=[1600, 800])
    colours = {
        "outer_scalp": ("#e8c4a8", 0.25),
        "outer_skull": ("#f2efe6", 0.45),
        "inner_skull": ("#8fb8de", 1.0),
    }
    for col, label in enumerate(("left", "front")):
        plotter.subplot(0, col)
        for name, (colour, opacity) in colours.items():
            rr, t = surfaces[name] * 1000, tris[name]
            mesh = pv.PolyData(rr, np.c_[np.full(len(t), 3), t].ravel())
            plotter.add_mesh(mesh, color=colour, opacity=opacity, smooth_shading=True)
        plotter.add_points(
            np.asarray(electrodes_mri_m) * 1000,
            color="#c0392b",
            point_size=9,
            render_points_as_spheres=True,
        )
        plotter.camera_position = "yz" if label == "left" else "xz"
        plotter.add_text(f"Soma head model ({label})", font_size=10)
    path.parent.mkdir(parents=True, exist_ok=True)
    plotter.screenshot(str(path))
    plotter.close()
    return path


def evoked_panel(
    evokeds: dict[str, Any], window: tuple[float, float], path: Path, conditions: tuple[str, str]
) -> Path:
    plt = _matplotlib()
    fig, axes = plt.subplots(1, 2, figsize=(11, 3.6))
    contrast = evokeds["contrast"]
    times = contrast.times * 1000
    axes[0].plot(times, contrast.data.T * 1e6, color="#555", lw=0.6, alpha=0.6)
    axes[0].set_title(f"{contrast.comment}: all EEG channels")
    axes[0].set_ylabel("µV")
    for name, colour in zip(conditions, ("#c0392b", "#2c3e50"), strict=True):
        gfp = evokeds[name].data.std(axis=0) * 1e6
        axes[1].plot(times, gfp, color=colour, label=name)
    axes[1].set_title("Global field power")
    axes[1].legend(frameon=False)
    for ax in axes:
        ax.axvspan(window[0] * 1000, window[1] * 1000, color="#f1c40f", alpha=0.25, lw=0)
        ax.axvline(0, color="k", lw=0.5)
        ax.set_xlabel("ms after face onset")
        ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=200)
    plt.close(fig)
    return path


def top_regions(
    summary: dict[str, dict[str, float]], path: Path, *, title: str, n: int = 15
) -> Path:
    plt = _matplotlib()
    items = sorted(summary.items(), key=lambda kv: kv[1]["baseline"], reverse=True)[:n]
    names = [k for k, _ in items][::-1]
    base = np.array([v["baseline"] for _, v in items])[::-1]
    sd = np.array([v["sd"] for _, v in items])[::-1]
    fig, ax = plt.subplots(figsize=(7, 0.32 * len(names) + 1.2))
    ax.barh(names, base, xerr=sd, color="#e67e22", ecolor="#2c3e50", capsize=2)
    ax.set_xlabel("mean source strength in window (± SD over head-model draws)")
    ax.set_title(title, fontsize=10)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=200)
    plt.close(fig)
    return path


__all__ = ["evoked_panel", "head_model", "region_map", "subject_surface_map", "top_regions"]
