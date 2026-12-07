"""
Metadata projection utilities for synthesizing shared workflow models from raw run metadata.

``MetadataProjector`` bridges flat Bluesky start-document metadata (such as ``detectors``,
``plan_name``, or legacy ``auto_pipeline`` keys) into validated Pydantic models placed
in the ``WorkflowManager`` ``common`` slot.

Fields defined on ``base_schema`` are exposed as dynamic attributes on the projector,
supporting both field-level subscriptions and member/key-indexed subscriptions without
manual subscription-ID management (unset via ``= None``, ``= False``, or ``del``).

expected runtime syntax:
------------------------
projector = MetadataProjector(schemas=[XPCS])
projector += ExtraPassThroughModel
projector -= XPCS

# Single or named field-level subscriptions (0, 1, or 2 args: (), (val,), (val, md))
projector.plan_name.subscriptions["things"] = lambda x: ScanConfig(a=1) if x in ("some","something") else None

# Exact scalar, list-member, or dict-key subscriptions
projector.plan_name["count"].subscriber = lambda: ScanConfig(a=1)
projector.detectors["eiger4m_single"].subscriber = lambda: DetConfig(...)
projector.detectors["eiger4m_single"].subscriptions["aux"] = make_aux_config

# Direct cleanup without tracking subscription IDs
projector.detectors["eiger4m_single"].subscriber = None
del projector.detectors["eiger4m_single"].subscriptions["aux"]

projected_common = projector(raw_md)
"""

import inspect
from collections.abc import Callable, Hashable, Iterable, Mapping
from typing import Any, Literal, Self, TypeAlias

from pydantic import BaseModel, ValidationError

from ..protocols import NSLS2MetaData, RunMetaData

ProjectedModels: TypeAlias = (
    BaseModel
    | list[BaseModel]
    | tuple[BaseModel, ...]
    | set[BaseModel]
    | Mapping[str | type[BaseModel], BaseModel | None]
    | None
)
SubscriberFn: TypeAlias = Callable[..., ProjectedModels]
SchemaInput: TypeAlias = type[BaseModel] | Iterable[type[BaseModel]]


class _BlueskyPreRun(NSLS2MetaData, RunMetaData):
    ...


class _SubscriptionMap(dict[str, SubscriberFn]):
    """User-keyed mapping of subscription names to metadata projection callbacks."""

    def __setitem__(self, key: str, callback: SubscriberFn | Literal[False] | None) -> None:  # type: ignore[override]
        if callback:
            super().__setitem__(key, callback)
        else:
            self.pop(key, None)


class _SubscriberNode:
    """Subscription endpoint holding an optional primary subscriber and named subscriptions."""

    __slots__ = ("_subscriber", "subscriptions")

    def __init__(self) -> None:
        self._subscriber: SubscriberFn | None = None
        self.subscriptions = _SubscriptionMap()

    @property
    def subscriber(self) -> SubscriberFn | None:
        """Primary unnamed callback for this endpoint."""
        return self._subscriber

    @subscriber.setter
    def subscriber(self, callback: SubscriberFn | Literal[False] | None) -> None:
        self._subscriber = callback if callback else None

    @subscriber.deleter
    def subscriber(self) -> None:
        self._subscriber = None

    def __bool__(self) -> bool:
        return bool(self._subscriber or self.subscriptions)

    def __call__(self, val: Any, ctx: Any) -> dict[str, BaseModel | None]:
        commons: dict[str, BaseModel | None] = {}
        for fn in filter(None, (self._subscriber, *self.subscriptions.values())):
            arity = sum(
                p.default is inspect.Parameter.empty
                for p in inspect.signature(fn).parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            )
            match result := fn(*(val, ctx)[:arity]):
                case None:
                    continue
                case BaseModel():
                    commons[type(result).__name__] = result
                case Mapping():
                    commons |= {(k if isinstance(k, str) else k.__name__): v for k, v in result.items()}
                case list() | tuple() | set():
                    commons |= {type(model).__name__: model for model in result}
                case _:
                    raise ValueError(f"Subscriber {fn!r} returned uninterpretable result: {result!r}")
        return commons


class _FieldNode(_SubscriberNode):
    """Field-level subscription endpoint supporting member- or key-indexed sub-nodes."""

    __slots__ = ("_members",)

    def __init__(self) -> None:
        super().__init__()
        self._members: dict[Hashable, _SubscriberNode] = {}

    def __getitem__(self, key: Hashable) -> _SubscriberNode:
        return self._members.setdefault(key, _SubscriberNode())

    def __delitem__(self, key: Hashable) -> None:
        del self._members[key]

    def __bool__(self) -> bool:
        return super().__bool__() or any(self._members.values())

    def __call__(self, val: Any, ctx: Any) -> dict[str, BaseModel | None]:
        commons = super().__call__(val, ctx)
        if not self._members:
            return commons
        match val:
            case Mapping():
                for key, node in self._members.items():
                    if key in val:
                        commons |= node(val[key], ctx)
            case list() | tuple() | set() | frozenset():
                for item in val:
                    if isinstance(item, Hashable) and (node := self._members.get(item)):
                        commons |= node(item, ctx)
            case Hashable() if node := self._members.get(val):
                commons |= node(val, ctx)
        return commons


class MetadataProjector:
    """
    Callable metadata projector binding field and member subscriptions to ``base_schema``.

    Accessing any field of ``base_schema`` as an attribute returns a subscription node
    supporting ``.subscriber``, ``.subscriptions[name]``, and ``[member_or_key]`` indexing.
    Pass-through ``schemas`` can be supplied at initialization or modified in place via
    ``+=`` and ``-=`` without competing with ``base_schema`` field names.
    When called with raw run metadata ``md``, ``md`` is validated against ``base_schema``,
    any brute-force ``schemas`` matching ``md`` directly are marked ``{SchemaName: None}``,
    and active field/member subscribers synthesize ``{ModelName: model_instance}`` entries
    for ``WorkflowManager.common``.
    """

    __slots__ = ("_allowed_fields", "_base_schema", "_fields", "_schemas", "_validating")

    def __init__(
        self,
        base_schema: type[BaseModel] = _BlueskyPreRun,
        schemas: SchemaInput | None = None,
        validating: bool = False,
    ) -> None:
        self._base_schema = base_schema
        self._schemas: set[type[BaseModel]] = self._as_schemas(schemas) if schemas is not None else set()
        self._validating = validating
        self._allowed_fields: dict[str, str] = (
            {name: name for name in base_schema.model_fields}
            | {name: name for name in base_schema.model_computed_fields}
            | {f.alias: name for name, f in base_schema.model_fields.items() if f.alias}
        )
        self._fields: dict[str, _FieldNode] = {}

    @staticmethod
    def _as_schemas(target: SchemaInput) -> set[type[BaseModel]]:
        items = (target,) if isinstance(target, type) or not isinstance(target, Iterable) else tuple(target)
        if not all(isinstance(s, type) and issubclass(s, BaseModel) for s in items):
            raise TypeError(f"Expected BaseModel subclass(es), got {target!r}")
        return set(items)  # pyright: ignore[reportReturnType]

    def __iadd__(self, schemas: SchemaInput) -> Self:
        """Register one or more pass-through ``BaseModel`` schemas on the projector."""
        self._schemas |= self._as_schemas(schemas)
        return self

    def __isub__(self, schemas: SchemaInput) -> Self:
        """Remove one or more pass-through ``BaseModel`` schemas from the projector."""
        self._schemas -= self._as_schemas(schemas)
        return self

    def __contains__(self, schema: object) -> bool:
        """Return whether ``schema`` is registered as a pass-through model."""
        return schema in self._schemas

    def __getattr__(self, name: str) -> _FieldNode:
        """Return the subscription node for a valid ``base_schema`` field."""
        if canonical := self._allowed_fields.get(name):
            return self._fields.setdefault(canonical, _FieldNode())
        raise AttributeError(f"{self._base_schema.__name__!r} has no field {name!r}")

    def __setattr__(self, name: str, value: Any) -> None:
        """Guard schema fields against accidental direct callback assignment."""
        if name in MetadataProjector.__slots__:
            super().__setattr__(name, value)
        elif name in self._allowed_fields:
            raise AttributeError(
                f"Cannot assign directly to field {name!r}; "
                f"assign to '{name}.subscriber' or '{name}.subscriptions[...]' instead"
            )
        else:
            raise AttributeError(f"{type(self).__name__!r} has no attribute {name!r}")

    def __delattr__(self, name: str) -> None:
        """Clear all subscriptions registered on a ``base_schema`` field."""
        if canonical := self._allowed_fields.get(name):
            self._fields.pop(canonical, None)
        else:
            raise AttributeError(f"{self._base_schema.__name__!r} has no field {name!r}")

    def __dir__(self) -> list[str]:
        """Include ``base_schema`` field names in interactive attribute discovery."""
        return sorted({*super().__dir__(), *self._allowed_fields})

    def __call__(self, md: Mapping[str, Any]) -> dict[str, BaseModel | None]:
        """Validate ``md`` and execute active schema and field/member projections."""
        try:
            data = self._base_schema.model_validate(md)
        except Exception as e:
            raise RuntimeError("Bluesky metadata is not of expected syntax for CHX runs") from e

        commons: dict[str, BaseModel | None] = {}

        for schema in self._schemas:
            try:
                schema.model_validate(md)
            except ValidationError:
                continue
            commons[schema.__name__] = None

        ctx = data if self._validating else md
        for field, node in self._fields.items():
            if node and (val := getattr(data, field)) is not None:
                commons |= node(val, ctx)
        return commons
