"""``soma validate``: Soma's outputs against external ground truth."""

import json
from pathlib import Path
from typing import Annotated

import typer

app = typer.Typer(help="Validation against external ground truth", no_args_is_help=True)


@app.callback()
def main() -> None:
    """Keep ``localize-mi`` a named subcommand."""


@app.command("localize-mi")
def localize_mi_command(
    subjects: Annotated[str, typer.Option(help="Comma list or range, e.g. 1 or 1-7")] = "1-7",
    draws: Annotated[int, typer.Option(help="Monte Carlo head models per person (0: none)")] = 20,
    models: Annotated[str, typer.Option(help="Head models to run")] = "soma,dataset,template",
    root: Annotated[Path | None, typer.Option(help="Localize-MI BIDS folder")] = None,
    corrected: Annotated[Path | None, typer.Option(help="Authors' corrected files")] = None,
    output: Annotated[Path | None, typer.Option(help="Results folder (outside git)")] = None,
    summary_only: Annotated[bool, typer.Option(help="Only rebuild the summary")] = False,
) -> None:
    """EEG localization error against intracerebral stimulation sites (resumable)."""
    from soma.sourcemap.cli import parse_subjects
    from soma.validation.localize_mi import (
        MODELS,
        LocalizeConfig,
        run,
        with_overrides,
        write_summary,
    )

    chosen = tuple(m.strip() for m in models.split(",") if m.strip())
    unknown = set(chosen) - set(MODELS)
    if unknown or draws < 0:
        raise typer.BadParameter(f"unknown models {sorted(unknown)} or negative draws")
    cfg = with_overrides(LocalizeConfig(), root=root, corrected=corrected, output=output)
    result = (
        write_summary(cfg)
        if summary_only
        else run(cfg, parse_subjects(subjects), draws=draws, models=chosen)
    )
    typer.echo(json.dumps(result.get("overall", {}), indent=2))


__all__ = ["app"]
