
"""
RunEngine metadata normalizer for registering, validating, and injecting workflows.

Provides ``WorkflowManager`` for managing per-run workflow configurations across
``once``, ``greedy``, ``strict``, and shared ``common`` slots, resolving shared models
and workflow dependencies before attaching serialized payloads to ``md["workflows"]``.

expected runtime syntax:
------------------------
wf_man = WorkflowManager(force_input=True)
RE = RunEngine(md_normalizer=wf_man)

class NothingPipeline(BaseModel):
    a: int
    c: str
    d: float

@workflow(common=[NothingPipeline])
def something(run, a: int, b: float = 2):
    print(f"its da workflow: {a} {b}")

wf_man.strict[something] = {"b": 7}
wf_man.common[NothingPipeline] = {"a": 10, "c": "yep", "d": 10.5}

# Tie MetadataProjector subscriptions into common so greedy workflows run automatically
# only when matching detectors or pass-through metadata schemas are present:
wf_man.projector += XPCS
wf_man.projector.detectors["timepix"].subscriber = lambda: TimepixHeader(
    binning=tpx_dev.binning.get()
)

# gen_images_for_run depends on TimepixHeader in common: skipped below for det5,
# automatically synthesized and injected whenever "timepix" is in the detector list
wf_man.greedy[gen_images_for_run] = gen_images_for_run.schema(dt=1)  # or True / {}

# and the system then manages all the rest in the background of a RunEngine call
RE(bp.scan([system.det5], m1, -1, 1, m2, 0.5, 1, 5))
RE(bp.count([timepix]))
"""

from collections import UserDict
from collections.abc import Callable, Mapping
from typing import Any, TypeAlias

from pydantic import BaseModel

from .projection import MetadataProjector
from .workflow import Workflow

WorkflowKey: TypeAlias = Workflow | type[BaseModel] | BaseModel | str


class _WorkflowSlot(UserDict[str, BaseModel]):
    """Multi-modal dictionary normalizing workflow/model keys to names and validating payloads."""

    def __init__(self, registry: dict[str, Any] | None = None) -> None:
        super().__init__()
        self._registry = registry

    def _key(self, key: WorkflowKey) -> str:
        if isinstance(key, str):
            return key
        elif isinstance(key, BaseModel):
            return type(key).__name__.removesuffix("_SCHEMA")
        elif self._registry is not None:
            self._registry[key.__name__] = key
        return key.__name__

    def __getitem__(self, key: WorkflowKey) -> BaseModel:
        return super().__getitem__(self._key(key))

    def __setitem__(self, key: Workflow | type[BaseModel] | BaseModel, value: Any) -> None:  # type: ignore[override]
        if isinstance(key, str):
            raise KeyError("for validation purposes workflow registration using bare strings is prohibited")
        if isinstance(key, BaseModel):
            if self._registry:
                raise KeyError("This slot expects workflow items to generate a graph")
            value = key if isinstance(key, BaseModel) else value

        name = self._key(key)
        schema = key.schema if isinstance(key, Workflow) else key
        match value:
            case None | False:
                self.pop(name, None)
            case BaseModel():
                super().__setitem__(name, value)
            case True:
                super().__setitem__(name, schema())  # pyright: ignore[reportCallIssue]
            case _:
                super().__setitem__(name, schema.model_validate(value))

    def __delitem__(self, key: WorkflowKey) -> None:
        super().__delitem__(self._key(key))

    def __contains__(self, key: object) -> bool:
        return super().__contains__(key if isinstance(key, str) else getattr(key, "__name__", key))


class WorkflowManager:
    """
    Workflow Manager system used as a convenience to 'automagically' add validated workflows to each run.

    ...without having to do it every call.

    technical:
    is intended to be used in the md_normalizer slot of the RunEngine where it'll add workflows to the 'workflows'
    md element

    it has 4 different types of workflow slots:
        common:
            pydantic models which are not explicitly workflows which provide information which may be shared
            among workflows
        once:
            added to the next run plan if the workflow schema is fulfilled, then discarded. this is equivalent to a
            RunEngine call like RE(some_plan(),workflows={...}) but is more convenient for setting up more complex
            automations.
        greedy:
            added to all plans as long as the dependencies have been fulfilled, does nothing if not
        strict:
            used like greedy but either errors or forces input if schema is not fulfilled so that values that are
            truly expected to change per run are enforced
    """

    def __init__(
        self,
        projector: MetadataProjector | Callable[[Mapping[str, Any]], Mapping[str, BaseModel | None]] | None = None,
        force_input: bool = False,
    ) -> None:
        self._registry: dict[str, Workflow] = {}
        self._backcompat: dict[str, BaseModel | dict[str, Any]] = {}  # hidden back compat so old syntax still has qol.
        self.once = _WorkflowSlot(self._registry)
        self.greedy = _WorkflowSlot(self._registry)
        self.strict = _WorkflowSlot(self._registry)
        self.common = _WorkflowSlot()
        self.force_input = force_input
        # projector takes raw run md and synthesizes shared models for the common slot
        self.projector = projector if projector is not None else MetadataProjector()

    def _prompt_model(self, model_cls: type[BaseModel]) -> BaseModel:
        return model_cls.model_validate(
            {
                name: input(f"[{model_cls.__name__}] please input value for field {name}: ")
                for name, field in model_cls.model_fields.items()
                if field.is_required()
            }
        )

    def __call__(self, md: dict[str, Any]) -> dict[str, Any]:
        for scheme in self._backcompat.values():  # allows oneliner add and drop of legacy models
            md |= scheme.model_dump() if isinstance(scheme, BaseModel) else dict(scheme)

        workflows: dict[str, Any] = {}
        if 'workflows' in md:
            print('found workflows defined for run, attempting to include in task graph')
            match wf := md['workflows']:
                case list() | set():
                    for workflow in wf:
                        self.once[workflow] = True
                case dict():
                    for k, v in wf.items():
                        self.once[k] = v

        common = self.common.data | dict(self.projector(md))
        required = self.strict.data | self.once.data
        candidates = self.greedy.data | required

        for name, val in candidates.items():
            wf = self._registry[name]
            is_req = name in required
            if missing_common := {c for c in wf.common if c.__name__ not in common}:
                if not is_req:
                    print(f"workflow [{name}] skipped due to missing common element(s):\n",
                          *(f"\t{e.__name__ }" for e in missing_common))
                    continue
                if not self.force_input:
                    raise RuntimeError(
                        f"values could not be synthesized for workflow '{name}' "
                        "issue: missing common dataclass"
                    )
                for cls in missing_common:
                    common[cls.__name__] = self._prompt_model(cls)

            workflows[name] = val.model_dump(mode='json')

        while invalid := {
            name for name in workflows if not ({d.__name__ for d in self._registry[name].depends} <= workflows.keys())
        }:
            if failed := invalid & required.keys():
                raise RuntimeError(f"values could not be synthesized for workflow(s): {', '.join(failed)}")
            for name in invalid:
                del workflows[name]

        self.once.clear()
        workflows["common"] = {k: (v.model_dump(mode='json') if v else None) for k, v in common.items()}
        return md | {"workflows": workflows}
