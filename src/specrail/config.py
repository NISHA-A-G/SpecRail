"""Load trusted project settings separately from all planner input."""

import tomllib
from pathlib import Path
from typing import Annotated, Self

from pydantic import AfterValidator, Field, JsonValue, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from specrail.paths import relative_path, under
from specrail.schemas import Contract, Plan

RelativePath = Annotated[str, AfterValidator(relative_path)]
Positive = Annotated[int, Field(gt=0)]
Size = Annotated[str, Field(pattern=r"^[1-9][0-9]*[kKmMgG]?$")]


class DockerConfig(Contract):
    image: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9./_:@-]*$")
    workdir: str = Field(default="/workspace", pattern=r"^/[a-zA-Z0-9_/-]+$")
    python_import_paths: tuple[RelativePath, ...] = Field(min_length=1)
    verify_import_module: str = Field(pattern=r"^[a-zA-Z_]\w*(\.[a-zA-Z_]\w*)*$")
    container_user: str = Field(default="65534:65534", pattern=r"^[1-9][0-9]*:[1-9][0-9]*$")
    cpus: float = Field(default=2.0, gt=0, allow_inf_nan=False)
    memory: Size = "2g"
    pids_limit: Positive = 256
    tmpfs_size: Size = "256m"
    test_timeout_s: Positive = 120

    @field_validator("workdir")
    @classmethod
    def check_workdir(cls, value: str) -> str:
        relative_path(value[1:])
        return value


class InferenceConfig(Contract):
    base_url: str = Field(pattern=r"^https?://[^\s/?#@]+(/[^\s?#]*)?$")
    api_key: SecretStr = SecretStr("EMPTY")
    model_id: str = Field(pattern=r"\S")
    context_window: Positive
    max_output_tokens: Positive = 4096
    request_timeout_s: Positive = 300
    temperature: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    top_p: float | None = Field(default=None, gt=0, le=1)
    extra_body: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_window(self) -> Self:
        if self.context_window <= self.max_output_tokens + 2048:
            raise ValueError("Context must accommodate input, output and 2048 reserved tokens")
        return self


class Budgets(Contract):
    max_failed_attempts: int = Field(default=3, ge=1, le=3)
    step_active_budget_s: Positive = 900
    max_tool_turns_without_edit: Positive = 25


class ProjectConfig(Contract):
    project_name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")
    repo_path: Path
    allowed_source_roots: tuple[RelativePath, ...] = Field(min_length=1)
    protected_test_roots: tuple[RelativePath, ...] = Field(min_length=1)
    protected_extra_paths: tuple[RelativePath, ...] = ()
    docker: DockerConfig
    inference: InferenceConfig
    budgets: Budgets = Budgets()

    @field_validator("repo_path")
    @classmethod
    def absolute_repo(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("repo_path must be absolute")
        return value.resolve()

    def check_plan_paths(self, plan: Plan) -> None:
        """Static authorization only. Recheck actual targets in the private worktree."""
        errors: list[str] = []
        for step in plan.steps:
            for write in step.writes:
                path = write.path
                if (
                    not under(path, self.allowed_source_roots)
                    or path in self.allowed_source_roots
                    or under(path, self.protected_test_roots + self.protected_extra_paths)
                    or Path(path).name
                    in {"conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"}
                ):
                    errors.append(f"{step.id}: Unauthorized source write: {path}")
            for test in step.new_tests:
                if (
                    not under(test.path, self.protected_test_roots)
                    or under(test.path, self.protected_extra_paths)
                    or Path(test.path).name in {"conftest.py", "__init__.py"}
                ):
                    errors.append(f"{step.id}: Unauthorized new test: {test.path}")
        if errors:
            if len(errors) == 1:
                raise ValueError(errors[0])
            raise ValueError("Unauthorized plan paths:\n" + "\n".join(errors))


class Environment(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SPECRAIL_", extra="forbid", frozen=True)
    config: Path | None = None
    inference__api_key: SecretStr | None = None


def load_config(path: Path | None = None) -> ProjectConfig:
    env = Environment()
    path = path or env.config
    if path is None:
        raise ValueError("Provide a config path or set SPECRAIL_CONFIG")
    path = path.expanduser().resolve(strict=True)
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    # Adapt TOML containers explicitly without coercing numbers or booleans.
    if isinstance(data.get("repo_path"), str) and data["repo_path"]:
        data["repo_path"] = Path(data["repo_path"]).expanduser()
    for field in ("allowed_source_roots", "protected_test_roots", "protected_extra_paths"):
        if isinstance(data.get(field), list):
            data[field] = tuple(data[field])
    docker = data.get("docker")
    if isinstance(docker, dict) and isinstance(docker.get("python_import_paths"), list):
        docker["python_import_paths"] = tuple(docker["python_import_paths"])
    if isinstance(data.get("inference"), dict) and env.inference__api_key is not None:
        data["inference"]["api_key"] = env.inference__api_key
    config = ProjectConfig.model_validate(data)
    if path.is_relative_to(config.repo_path):
        raise ValueError("Config must be outside the target checkout")
    return config
