"""Parallel execution infrastructure.

Data structures, helpers, and the forked worker function used by
PSystem._run_parallel(). This module is only active when sync=False.

Contents:
- ObjectEnvelope, ParallelDelivery, ParallelMembraneResult: IPC data.
- _ParallelSelectionContext: lightweight PSystem stand-in for workers.
- Path helpers: navigate the membrane tree by child-index tuples.
- _copy_pobject_state_in_place: restore forked object state to originals.
- _detach_for_ipc: clear _membrane before sending through pipes.
- _parallel_membrane_worker: the entry point for forked child processes.
"""
from dataclasses import dataclass, field

from .signals import PObject
from .rules import RuleSpec, MembraneBatch


# ══════════════════════════════════════════════════════
#  DATA STRUCTURES
# ══════════════════════════════════════════════════════

@dataclass
class ObjectEnvelope:
    origin_id: int | None
    obj: PObject


@dataclass
class ParallelDelivery:
    target_path: tuple[int, ...] | None
    item: ObjectEnvelope


@dataclass
class ParallelMembraneResult:
    """Complete delta computed by a parallel worker for one membrane."""
    path: tuple[int, ...]
    local_objects: list[ObjectEnvelope]
    deliveries: list[ParallelDelivery]
    fired: bool
    pending_dissolve: bool
    selected_rule_ids: list[int]
    halted_object: ObjectEnvelope | None = None


@dataclass
class _ParallelSelectionContext:
    """Lightweight stand-in for PSystem inside parallel workers.

    _select_maximal_batch() reads psystem.strategy and psystem._selection_tick.
    This context provides the same interface without the full PSystem object.
    """
    strategy: str
    _selection_tick: int


# ══════════════════════════════════════════════════════
#  PATH HELPERS
# ══════════════════════════════════════════════════════

def _membrane_at_path(root, path: tuple[int, ...]):
    """Navigate to a membrane by its child-index path from root."""
    mem = root
    for index in path:
        mem = mem._children[index]
    return mem


def _collect_membranes_preorder_with_paths(root) -> list[tuple[tuple[int, ...], object]]:
    """Like _collect_membranes_preorder() but yields (path, membrane) pairs."""
    result = []

    def visit(mem, path: tuple[int, ...]):
        result.append((path, mem))
        for i, child in enumerate(mem._children):
            visit(child, path + (i,))

    visit(root, ())
    return result


# ══════════════════════════════════════════════════════
#  OBJECT STATE HELPERS
# ══════════════════════════════════════════════════════

def _copy_pobject_state_in_place(dst: PObject, src: PObject) -> None:
    """Copy the state of a returned (forked-copy) object into the original object.

    Copies all attributes except _membrane, preserving external references
    to the original object.
    """
    if type(dst) is not type(src):
        raise TypeError(
            f"Cannot restore object state: expected {type(dst).__name__}, got {type(src).__name__}"
        )

    # Copy normal __dict__ attributes.
    if hasattr(dst, "__dict__") and hasattr(src, "__dict__"):
        for key in list(dst.__dict__.keys()):
            if key != "_membrane":
                delattr(dst, key)

        for key, value in src.__dict__.items():
            if key != "_membrane":
                setattr(dst, key, value)

    # Copy __slots__ attributes if subclasses use slots.
    for cls in reversed(type(dst).__mro__):
        slots = getattr(cls, "__slots__", ())
        if isinstance(slots, str):
            slots = (slots,)

        for slot in slots:
            if slot in ("_membrane", "__dict__", "__weakref__"):
                continue

            if hasattr(src, slot):
                setattr(dst, slot, getattr(src, slot))
            elif hasattr(dst, slot):
                try:
                    delattr(dst, slot)
                except AttributeError:
                    pass


def _detach_for_ipc(obj: PObject) -> PObject:
    obj._membrane = None
    return obj


# ══════════════════════════════════════════════════════
#  PARALLEL WORKER
# ══════════════════════════════════════════════════════

_PARALLEL_ROOT = None


def _parallel_membrane_worker(path, strategy, selection_tick, conn):
    """Forked worker function. Computes one membrane's maximal batch and returns the delta."""
    try:
        root = _PARALLEL_ROOT
        if root is None:
            raise RuntimeError("Parallel root was not initialized before forking worker.")

        mem = _membrane_at_path(root, path)


        if mem._sql_backend is not None:
            try:
                mem._sql_backend.close()
            finally:
                mem._sql_backend = None

        view = _ParallelSelectionContext(
            strategy=strategy,
            _selection_tick=selection_tick,
        )

        batch = mem._select_maximal_batch(view)
        result = mem._apply_batch_parallel_delta(batch, path)

        conn.send(("ok", result))

    except BaseException:
        import traceback
        conn.send(("err", path, traceback.format_exc()))

    finally:
        conn.close()
