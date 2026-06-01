"""Rule specification, batch planning, and decorator functions.

This module defines:
- RuleSpec: metadata for a single membrane rule (arity, types, guard, etc.)
- PlannedApplication: a rule matched to specific objects.
- MembraneBatch: a collection of planned applications for one step.
- @when() and @when_py() decorators for declaring rules.
"""
from dataclasses import dataclass, field
from .signals import PObject


class RuleSpec:
    """Metadata for a single membrane rule.

    Created automatically when a Membrane subclass is instantiated.
    Each decorated method becomes one RuleSpec.
    """
    __slots__ = (
        "arity",
        "types",
        "param_names",
        "guard",
        "action",
        "name",
        "internal_id",
        "mode",
        "sql_clauses",
        "sql_required_attrs",
        "callback_fn",
        "priority",
        "last_used_tick",
    )

    def __init__(self, arity: int, types: list, param_names: list[str], guard, action, name: str, internal_id: int,
                 mode: str = "python", priority: int = 1):
        self.arity = arity
        self.types = types
        self.param_names = param_names
        self.guard = guard
        self.action = action
        self.name = name
        self.internal_id = internal_id
        self.mode = mode
        self.priority = priority
        self.last_used_tick = None
        self.sql_clauses = []
        self.sql_required_attrs = {}
        self.callback_fn = None


    def __repr__(self):
        return (
            f"RuleSpec(name={self.name!r}, mode={self.mode}, priority={self.priority}, arity={self.arity}, "
            f"types={[t.__name__ for t in self.types]})"
        )


@dataclass
class PlannedApplication:
    """A rule matched to specific objects, ready to execute."""
    rule: RuleSpec
    match: tuple[PObject, ...]


@dataclass
class MembraneBatch:
    """A collection of planned rule applications for one membrane step."""
    applications: list[PlannedApplication] = field(default_factory=list)


# ── Decorators ───────────────────────────────────────

def when_py(guard_fn, priority: int = 1):
    """Declare a pure-Python rule. Bypasses SQL analysis entirely."""
    def decorator(method):
        method._p_rule_mode = "python"
        method._p_guard = guard_fn
        method._p_priority = priority
        return method
    return decorator


def when(guard_fn, priority: int = 1):
    """Declare an auto-analyzed rule. Guard is compiled to SQL where possible."""
    def decorator(method):
        method._p_rule_mode = "auto"
        method._p_guard = guard_fn
        method._p_priority = priority
        return method
    return decorator
