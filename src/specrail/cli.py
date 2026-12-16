"""Developer commands. Dev B owns extensions to this CLI."""

import json
import os
import tempfile
from pathlib import Path
from typing import Annotated

import typer

from specrail.schemas import Plan

app = typer.Typer(no_args_is_help=True)


@app.callback()
def main() -> None:
    """SpecRail development and project setup."""


@app.command()
def export_schema(
    output: Annotated[Path, typer.Option("--output", "-o")] = Path(
        ".claude/skills/spec/plan_schema.json"
    ),
) -> None:
    """Generate the planner's JSON Schema from the shared contract."""
    schema = json.dumps(Plan.model_json_schema(), indent=2) + "\n"
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(schema)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, output)
    finally:
        tmp.unlink(missing_ok=True)
