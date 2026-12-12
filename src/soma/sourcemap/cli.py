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


__all__ = ["app"]
