"""Validates the semantic layer: metric files, dimensions and the metric tree.

Checks that go beyond the JSON Schema of one file:
- a metric's name matches its file name;
- every dimension a metric uses is declared, and available in the metric's table;
- every decomposition child and every metric used in a derived expression exists;
- the metric tree has no cycle;
- hierarchy levels are declared dimensions.

    uv run python scripts/validate_semantic.py [semantic-directory]
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

DEFAULT_ROOT = Path(__file__).resolve().parents[1] / "semantic"
IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*")


@dataclass(frozen=True)
class Semantic:
    metrics: dict[str, dict]  # name -> definition
    files: dict[str, str]  # name -> file stem
    dimensions: dict[str, dict]
    hierarchies: list[dict]
    schema: dict


def load(root: Path = DEFAULT_ROOT) -> Semantic:
    metrics, files = {}, {}
    for path in sorted((root / "metrics").glob("*.yaml")):
        definition = yaml.safe_load(path.read_text(encoding="utf-8"))
        key = definition.get("name", path.stem) if isinstance(definition, dict) else path.stem
        metrics[key] = definition
        files[key] = path.stem
    document = yaml.safe_load((root / "dimensions.yaml").read_text(encoding="utf-8"))
    schema = json.loads((root / "schema" / "metric.schema.json").read_text(encoding="utf-8"))
    return Semantic(
        metrics=metrics,
        files=files,
        dimensions={d["name"]: d for d in document["dimensions"]},
        hierarchies=document.get("hierarchies", []),
        schema=schema,
    )


def table_of(definition: dict) -> str | None:
    for kind in ("base", "ratio"):
        if isinstance(definition.get(kind), dict):
            return definition[kind].get("table")
    return None


def children_of(definition: dict) -> list[str]:
    """Metrics a definition depends on: decomposition children and derived operands."""
    names = []
    for child in definition.get("decomposition", {}).get("children", []):
        names.append(child["metric"] if isinstance(child, dict) else child)
    expression = definition.get("derived", {}).get("expression", "")
    names += IDENTIFIER.findall(expression)
    return names


def find_cycles(graph: dict[str, list[str]]) -> list[list[str]]:
    cycles, state = [], {}

    def visit(node: str, path: list[str]) -> None:
        state[node] = "visiting"
        for child in graph.get(node, []):
            if state.get(child) == "visiting":
                cycles.append([*path[path.index(child) :], child])
            elif child in graph and child not in state:
                visit(child, [*path, child])
        state[node] = "done"

    for node in sorted(graph):
        if node not in state:
            visit(node, [node])
    return cycles


def validate(semantic: Semantic) -> list[str]:
    errors: list[str] = []
    validator = Draft202012Validator(semantic.schema)
    for name, definition in semantic.metrics.items():
        where = f"{semantic.files[name]}.yaml"
        if not isinstance(definition, dict):
            errors.append(f"{where}: not a mapping")
            continue
        for error in sorted(validator.iter_errors(definition), key=lambda e: list(e.path)):
            location = "/".join(map(str, error.path)) or "(root)"
            errors.append(f"{where}: {location}: {error.message}")
        if definition.get("name") != semantic.files[name]:
            errors.append(f"{where}: name '{definition.get('name')}' differs from the file name")
        table = table_of(definition)
        for dimension in definition.get("dimensions", []):
            declared = semantic.dimensions.get(dimension)
            if declared is None:
                errors.append(
                    f"{where}: dimension '{dimension}' is not declared in dimensions.yaml"
                )
            elif table and table not in declared.get("available_in", []):
                errors.append(f"{where}: dimension '{dimension}' is not available in {table}")
        for child in children_of(definition):
            if child not in semantic.metrics:
                errors.append(f"{where}: unknown metric '{child}'")

    graph = {name: children_of(d) for name, d in semantic.metrics.items() if isinstance(d, dict)}
    for cycle in find_cycles(graph):
        errors.append("cycle in the metric tree: " + " -> ".join(cycle))

    for hierarchy in semantic.hierarchies:
        for level in hierarchy.get("levels", []):
            if level not in semantic.dimensions:
                errors.append(f"hierarchy '{hierarchy['name']}': unknown dimension '{level}'")
    return errors


def main() -> int:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_ROOT
    semantic = load(root)
    errors = validate(semantic)
    for error in errors:
        print(f"error: {error}", file=sys.stderr)
    counts = f"{len(semantic.metrics)} metrics, {len(semantic.dimensions)} dimensions"
    print(f"{counts}, {len(errors)} error(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
