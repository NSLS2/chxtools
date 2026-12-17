from __future__ import annotations

import pytest
from pydantic import BaseModel

from chxtools.workflow import MetadataProjector, WorkflowManager, workflow


class SharedConfig(BaseModel):
    offset: int = 2


@pytest.fixture
def sample_workflow():
    @workflow(common=[SharedConfig], depends=[])
    def add_values(run, a: int, b: int, scale: float = 1.0):
        return (a + b + run["offset"]) * scale

    return add_values


def test_workflow_preserves_calling_behavior(sample_workflow):
    assert sample_workflow({"offset": 5}, 1, 2, scale=3) == 24


def test_workflow_schema_and_process_are_available(sample_workflow):
    schema = sample_workflow.schema
    assert schema.__name__.endswith("_SCHEMA")
    validated = schema.model_validate({"a": 3, "b": 4, "scale": 2.0})
    assert validated.model_dump() == {"a": 3, "b": 4, "scale": 2.0}

    result = sample_workflow.process(
        {"offset": 5},
        {SharedConfig.__name__: {"offset": 1}},
        {"a": 3, "b": 4, "scale": 2.0},
    )
    assert result == 24


def test_workflow_excludes_direct_dependency_common_fields():
    class SharedConfig(BaseModel):
        offset: int = 2

    @workflow(common=[SharedConfig], depends=[])
    def base_step(run, offset: int, a: int, b: int, scale: float = 1.0):
        return (a + b + offset + run["offset"]) * scale

    @workflow(common=[], depends=[base_step])
    def downstream_step(run, offset: int, c: int, scale: float = 1.0):
        return (c + offset + run["offset"]) * scale

    assert "offset" not in downstream_step.schema.model_fields
    assert set(downstream_step.schema.model_fields) == {"c", "scale"}


def test_workflow_excludes_common_fields_from_schema():
    class SharedConfig(BaseModel):
        offset: int = 2

    @workflow(common=[SharedConfig], depends=[])
    def add_values(run, offset: int, a: int, b: int, scale: float = 1.0):
        return (a + b + offset + run["offset"]) * scale

    schema = add_values.schema
    assert "offset" not in schema.model_fields
    assert set(schema.model_fields) == {"a", "b", "scale"}

    validated = schema.model_validate({"a": 3, "b": 4, "scale": 2.0})
    assert validated.model_dump() == {"a": 3, "b": 4, "scale": 2.0}


class _SampleRun(BaseModel):
    scan_id: int
    plan_name: str
    detectors: list[str] | None = None
    extra: dict[str, int] | None = None


class _DetConfig(BaseModel):
    exposure: float


class _AuxConfig(BaseModel):
    tag: str


class _DirectMeta(BaseModel):
    scan_id: int
    sample: str


def test_projector_field_and_member_subscriptions():
    projector = MetadataProjector(_SampleRun, schemas=[_DirectMeta])

    projector.plan_name.subscriptions["cond"] = lambda x: _AuxConfig(tag=x) if x == "scan" else None
    projector.plan_name["count"].subscriber = lambda: _AuxConfig(tag="counted")
    projector.detectors["det_a"].subscriber = lambda: _DetConfig(exposure=0.5)
    projector.detectors["det_a"].subscriptions["shared"] = lambda det, md: {
        SharedConfig: SharedConfig(offset=md["scan_id"])
    }
    projector.extra["gain"].subscriber = lambda v: SharedConfig(offset=v)

    projected = projector({"scan_id": 7, "plan_name": "count", "detectors": ["det_a", "det_b"], "sample": "Si"})
    assert projected == {
        "_DirectMeta": None,
        "_AuxConfig": _AuxConfig(tag="counted"),
        "_DetConfig": _DetConfig(exposure=0.5),
        "SharedConfig": SharedConfig(offset=7),
    }

    projected_dict = projector({"scan_id": 8, "plan_name": "scan", "extra": {"gain": 42}})
    assert projected_dict == {
        "_AuxConfig": _AuxConfig(tag="scan"),
        "SharedConfig": SharedConfig(offset=42),
    }


def test_projector_unsubscribe_and_guards():
    projector = MetadataProjector(_SampleRun, validating=True)
    projector.detectors["det_a"].subscriber = lambda: _DetConfig(exposure=1.0)
    projector.detectors["det_a"].subscriptions["aux"] = lambda _, run: _AuxConfig(tag=run.plan_name)

    assert set(projector({"scan_id": 1, "plan_name": "count", "detectors": ["det_a"]})) == {"_DetConfig", "_AuxConfig"}

    projector.detectors["det_a"].subscriber = None
    del projector.detectors["det_a"].subscriptions["aux"]
    assert projector({"scan_id": 1, "plan_name": "count", "detectors": ["det_a"]}) == {}

    projector.plan_name["count"].subscriber = lambda: _AuxConfig(tag="x")
    del projector.plan_name
    assert projector({"scan_id": 1, "plan_name": "count"}) == {}

    with pytest.raises(AttributeError):
        _ = projector.nonexistent

    with pytest.raises(AttributeError):
        projector.detectors = lambda: None  # type: ignore[assignment]


def test_projector_schema_dunders_and_namespace_isolation():
    class _CollidingRun(BaseModel):
        schemas: list[str]
        base_schema: str
        validating: bool

    projector = MetadataProjector(_CollidingRun)
    projector += _DirectMeta
    assert _DirectMeta in projector

    projector.schemas["xpcs"].subscriber = lambda: _AuxConfig(tag="from_schemas_field")
    projector.base_schema["v1"].subscriber = lambda: _DetConfig(exposure=0.1)

    md = {"schemas": ["xpcs"], "base_schema": "v1", "validating": True, "scan_id": 3, "sample": "Au"}
    assert projector(md) == {
        "_DirectMeta": None,
        "_AuxConfig": _AuxConfig(tag="from_schemas_field"),
        "_DetConfig": _DetConfig(exposure=0.1),
    }

    projector -= _DirectMeta
    assert _DirectMeta not in projector
    assert "_DirectMeta" not in projector(md)

    with pytest.raises(TypeError):
        projector += "not_a_model"  # type: ignore[arg-type]


def test_workflow_manager_with_projected_detector_config():
    projector = MetadataProjector(_SampleRun)
    projector.detectors["timepix"].subscriber = lambda: SharedConfig(offset=10)

    @workflow(common=[SharedConfig])
    def tpx_step(run, offset: int, dt: float = 1.0):
        return offset * dt

    wf_man = WorkflowManager(projector=projector)
    wf_man.greedy[tpx_step] = {"dt": 0.25}

    skipped = wf_man({"scan_id": 1, "plan_name": "count", "detectors": ["eiger"]})
    assert "tpx_step" not in skipped["workflows"]

    matched = wf_man({"scan_id": 2, "plan_name": "count", "detectors": ["timepix"]})
    assert matched["workflows"]["tpx_step"] == {"dt": 0.25}
    assert matched["workflows"]["common"]["SharedConfig"] == {"offset": 10}
