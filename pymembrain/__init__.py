"""PyMembrain — a nondeterministic membrane-computing (P systems) simulator.

Public API
----------
Import everything you need directly from the package:

    from pymembrain import (
        Membrane, PObject, PSystem,
        when, when_py,
        STAY, HERE, VANISH, OUT, INTO, CLONE, DISSOLVE, HALT,
    )

Internal building blocks (RuleSpec, the signal classes, the SQL backend,
the parallel infrastructure, …) remain importable from their submodules,
e.g. ``from pymembrain.rules import RuleSpec``.
"""

# ── Object model, signals & constants ────────────────────────────────
from .signals import (
    PObject,
    INTO, OUT, STAY, HERE, VANISH, CLONE, DISSOLVE, HALT,
)

# ── Rule decorators ──────────────────────────────────────────────────
from .rules import when, when_py

# ── Core containers ──────────────────────────────────────────────────
from .membrane import Membrane
from .psystem import PSystem

# ── Exceptions ───────────────────────────────────────────────────────
from .PExceptions import (
    RootDissolveError,
    ElementaryMembraneError,
    ActionReturnedNoneError,
    MembraneCycleError,
    InvalidObjectTypeError,
    ObjectAlreadyPlacedError,
)

__version__ = "0.1.0"

__all__ = [
    # core
    "Membrane", "PObject", "PSystem",
    # decorators
    "when", "when_py",
    # signals
    "STAY", "HERE", "VANISH", "OUT", "INTO", "CLONE", "DISSOLVE", "HALT",
    # exceptions
    "RootDissolveError", "ElementaryMembraneError", "ActionReturnedNoneError",
    "MembraneCycleError", "InvalidObjectTypeError", "ObjectAlreadyPlacedError",
    # meta
    "__version__",
]
