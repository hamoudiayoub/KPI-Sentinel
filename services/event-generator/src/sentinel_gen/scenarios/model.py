"""Scenario templates, scenario instances and their ground truth.

A template describes one type of anomaly and the ranges of its parameters
(evaluation/scenarios/templates/*.yaml). An instance is one concrete anomaly: a window,
a scope named with the ERP's natural keys, parameters, and what an investigation is expected
to find. Instances are validated by evaluation/scenarios/scenario.schema.json.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

REPO_ROOT = Path(__file__).resolve().parents[5]
TEMPLATES_DIR = REPO_ROOT / "evaluation" / "scenarios" / "templates"
GROUND_TRUTH_DIR = REPO_ROOT / "evaluation" / "ground_truth"

ScenarioType = Literal[
    "stockout",
    "rep_departure",
    "price_increase",
    "promo_end",
    "delivery_delay",
    "channel_competitor",
    "returns_spike",
    "mix_shift",
    "pipeline_fault",
    "seasonal_control",
]
SCENARIO_TYPES: tuple[str, ...] = ScenarioType.__args__
CauseType = Literal["business", "data_quality", "seasonal"]
Dimension = Literal["region", "city", "channel", "category", "brand", "sales_rep", "warehouse"]
Value = str | int | float


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Parameter(Frozen):
    """How a parameter is drawn: a uniform float, an integer range, or a weighted choice."""

    uniform: tuple[float, float] | None = None
    integers: tuple[int, int] | None = None
    choice: dict[str, float] | None = None

    @model_validator(mode="after")
    def exactly_one_kind(self) -> Parameter:
        if sum(kind is not None for kind in (self.uniform, self.integers, self.choice)) != 1:
            raise ValueError("a parameter is either uniform, integers or choice")
        return self


class Template(Frozen):
    type: ScenarioType
    description: str
    cause_type: CauseType
    metric: str
    dimension_path: list[Dimension]
    duration_days: tuple[int, int]
    # Days after the window before another instance may touch the same regions and categories,
    # for the business to settle.
    calm_days: int = Field(default=7, ge=0)
    parameters: dict[str, Parameter] = Field(default_factory=dict)


class Window(Frozen):
    start: date
    end: date  # exclusive

    @model_validator(mode="after")
    def ends_after_start(self) -> Window:
        if self.end <= self.start:
            raise ValueError("a window ends after it starts")
        return self

    def contains(self, day: date) -> bool:
        return self.start <= day < self.end


class PathStep(Frozen):
    dimension: Dimension
    value: str


class Expected(Frozen):
    """What an investigation of this anomaly should find."""

    metric: str
    cause_type: CauseType
    dimension_path: list[PathStep]
    # Expected relative change of the metric in the scope over the window, against what it
    # would have been without the cause; None when no abnormal change is expected.
    magnitude: float | None


class Instance(Frozen):
    id: str
    type: ScenarioType
    description: str
    window: Window
    scope: dict[str, str]
    parameters: dict[str, Value]
    expected: Expected


class GroundTruth(Frozen):
    run_id: str
    scenario_id: str
    type: ScenarioType
    metric: str
    window: Window
    cause_type: CauseType
    dimension_path: list[PathStep]
    expected_magnitude: float | None


def load_templates(directory: Path = TEMPLATES_DIR) -> dict[str, Template]:
    templates = {}
    for path in sorted(directory.glob("*.yaml")):
        template = Template.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        if path.stem != template.type:
            raise ValueError(f"{path.name} describes {template.type}: name it {template.type}.yaml")
        templates[template.type] = template
    missing = set(SCENARIO_TYPES) - set(templates)
    if missing:
        raise ValueError(f"no template for {', '.join(sorted(missing))} in {directory}")
    return templates


def _dump(model: BaseModel) -> str:
    return json.dumps(model.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"


def save_instances(instances: list[Instance], directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for instance in instances:
        (directory / f"{instance.id}.json").write_bytes(_dump(instance).encode("utf-8"))


def load_instances(directory: Path) -> list[Instance]:
    paths = sorted(directory.glob("*.json"))
    if not paths:
        raise ValueError(f"no scenario instance in {directory}")
    return [Instance.model_validate_json(p.read_text(encoding="utf-8")) for p in paths]


def run_id(instances: list[Instance]) -> str:
    """Identifies a set of instances: the same instances always give the same run id."""
    canonical = json.dumps(
        [i.model_dump(mode="json") for i in sorted(instances, key=lambda i: i.id)],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def ground_truth(instance: Instance, run: str) -> GroundTruth:
    return GroundTruth(
        run_id=run,
        scenario_id=instance.id,
        type=instance.type,
        metric=instance.expected.metric,
        window=instance.window,
        cause_type=instance.expected.cause_type,
        dimension_path=instance.expected.dimension_path,
        expected_magnitude=instance.expected.magnitude,
    )


def write_ground_truth(instances: list[Instance], root: Path = GROUND_TRUTH_DIR) -> Path:
    """Writes <root>/<run_id>/<scenario_id>.json for every instance; returns the run folder."""
    run = run_id(instances)
    folder = root / run
    folder.mkdir(parents=True, exist_ok=True)
    for instance in instances:
        (folder / f"{instance.id}.json").write_bytes(
            _dump(ground_truth(instance, run)).encode("utf-8")
        )
    return folder
