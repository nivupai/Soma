"""``soma sourcemap``: MRI + EEG in, brain map out (Soma head model -> inverse -> yabplot)."""

import json
from pathlib import Path
from typing import Annotated

import typer

app = typer.Typer(
    help="MRI + EEG source maps on brain atlases with head-model uncertainty",
    no_args_is_help=True,
)


@app.command("run")
def run_command(
    config: Annotated[Path | None, typer.Option(help="YAML config")] = None,
    subject: Annotated[str | None, typer.Option(help="BIDS subject, e.g. sub-01")] = None,
    draws: Annotated[int | None, typer.Option(help="Head-model uncertainty draws")] = None,
    figures: Annotated[bool, typer.Option(help="Render figures")] = True,
) -> None:
    """Run (or resume) the whole pipeline for one subject."""
    from dataclasses import replace

    from soma.sourcemap.config import load_config
    from soma.sourcemap.pipeline import run

    cfg = load_config(config, subject=subject)
    if draws is not None:
        cfg = replace(cfg, uncertainty=replace(cfg.uncertainty, draws=draws))
    summary = run(cfg, make_figures=figures)
    typer.echo(
        json.dumps(
            {"status": "ok", "output": str(cfg.out), "top_regions": summary["top_regions"]},
            indent=2,
        )
    )


@app.command("show-config")
def show_config(
    config: Annotated[Path | None, typer.Option(help="YAML config")] = None,
) -> None:
    """Print the resolved configuration (defaults + YAML)."""
    from soma.sourcemap.config import load_config

    typer.echo(json.dumps(load_config(config).as_dict(), indent=2, default=str))


@app.command("batch")
def batch_command(
    config: Annotated[Path | None, typer.Option(help="YAML config")] = None,
    subjects: Annotated[
        str, typer.Option(help="Comma list or range, e.g. sub-01,sub-02 or 1-16")
    ] = "1-16",
    dataset: Annotated[str, typer.Option(help="OpenNeuro dataset id")] = "ds000117",
    lock_dir: Annotated[
        Path | None, typer.Option(help="Shared heavy-job lock (default <bids parent>/locks)")
    ] = None,
    recon_threads: Annotated[int, typer.Option(help="recon-all -threads")] = 4,
    recon_extra: Annotated[str, typer.Option(help="Extra recon-all flags")] = "-no-v8",
    figures: Annotated[bool, typer.Option(help="Render figures")] = True,
    group: Annotated[bool, typer.Option(help="Run the group test at the end")] = True,
    draws: Annotated[int | None, typer.Option(help="Head-model draws per subject")] = None,
) -> None:
    """Download, recon-all and run every subject (resumable), then the group map."""
    from dataclasses import replace

    from soma.sourcemap.batch import run_batch
    from soma.sourcemap.config import load_config

    cfg = load_config(config)
    if draws is not None:
        cfg = replace(cfg, uncertainty=replace(cfg.uncertainty, draws=draws))
    result = run_batch(
        cfg,
        parse_subjects(subjects),
        dataset=dataset,
        lock_dir=lock_dir,
        recon_threads=recon_threads,
        recon_extra=recon_extra,
        make_figures=figures,
        group=group,
    )
    typer.echo(json.dumps(result.get("group", {}), indent=2))


@app.command("recon-worker")
def recon_worker_command(
    config: Annotated[Path | None, typer.Option(help="YAML config")] = None,
    subjects: Annotated[
        str, typer.Option(help="Comma list or range, in the order to run")
    ] = "16-1",
    dataset: Annotated[str, typer.Option(help="OpenNeuro dataset id")] = "ds000117",
    recon_threads: Annotated[int, typer.Option(help="recon-all -threads")] = 4,
    recon_extra: Annotated[str, typer.Option(help="Extra recon-all flags")] = "-no-v8",
) -> None:
    """Extra worker that runs download + recon-all ahead of ``batch`` (default: last first)."""
    from soma.sourcemap.batch import run_recon_worker
    from soma.sourcemap.config import load_config

    status = run_recon_worker(
        load_config(config),
        parse_subjects(subjects),
        dataset=dataset,
        recon_threads=recon_threads,
        recon_extra=recon_extra,
    )
    typer.echo(json.dumps(status, indent=2))


@app.command("group")
def group_command(
    config: Annotated[Path | None, typer.Option(help="YAML config")] = None,
    subjects: Annotated[str, typer.Option(help="Comma list or range")] = "1-16",
    figures: Annotated[bool, typer.Option(help="Render figures")] = True,
    equalize: Annotated[
        bool, typer.Option(help="Rescale dSPM to equal trial counts per subject")
    ] = True,
    name: Annotated[str, typer.Option(help="Output folder under the output root")] = "group",
) -> None:
    """Group test over the subjects that have finished (needs at least 3)."""
    from soma.sourcemap.config import expand, load_config
    from soma.sourcemap.group import run_group
    from soma.sourcemap.group_figures import group_figures

    cfg = load_config(config)
    root = expand(cfg.output)
    result = run_group(
        root,
        parse_subjects(subjects),
        list(cfg.regions.atlases),
        equalize=equalize,
        folder_name=name,
    )
    if figures:
        group_figures(result, root / name / "figures", cfg)
    typer.echo(
        json.dumps(
            {
                "subjects": result["subjects"],
                "missing": result["missing"],
                "significant_fwe": {
                    a: sorted(n for n, v in r["regions"].items() if v["p_fwe"] < r["alpha"])
                    for a, r in result["atlases"].items()
                },
            },
            indent=2,
        )
    )


def parse_subjects(text: str) -> list[str]:
    """``1-16`` -> sub-01..sub-16; ``sub-01,3`` -> sub-01, sub-03."""
    out: list[str] = []
    for part in (p.strip() for p in text.split(",") if p.strip()):
        if "-" in part and not part.startswith("sub-"):
            lo, hi = (int(x) for x in part.split("-", 1))
            step = 1 if hi >= lo else -1
            out.extend(f"sub-{i:02d}" for i in range(lo, hi + step, step))
        elif part.startswith("sub-"):
            out.append(part)
        else:
            out.append(f"sub-{int(part):02d}")
    return list(dict.fromkeys(out))


__all__ = ["app", "parse_subjects"]
