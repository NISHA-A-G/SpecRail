"""Shared fixtures use disposable paths and require no external services."""

import json
from pathlib import Path, PurePath

import pytest

from specrail.config import ProjectConfig, load_config
from specrail.schemas import Plan, Step

ROOT = Path(__file__).resolve().parents[1]


def render_config(repo: PurePath) -> str:
    template = (ROOT / "config.example.toml").read_text(encoding="utf-8")
    return template.replace(
        '"/home/dev/work/orders_api"', json.dumps(repo.as_posix(), ensure_ascii=False)
    )


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    repo = tmp_path / "orders_api"
    repo.mkdir()
    path = tmp_path / "orders.toml"
    path.write_text(render_config(repo), encoding="utf-8")
    return path


@pytest.fixture
def project_config(config_file: Path) -> ProjectConfig:
    return load_config(config_file)


@pytest.fixture
def sample_plan() -> Plan:
    return Plan.model_validate_json((ROOT / "examples/plan.json").read_bytes())


@pytest.fixture
def sample_step(sample_plan: Plan) -> Step:
    return sample_plan.steps[0]
