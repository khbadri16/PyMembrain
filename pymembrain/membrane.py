"""The Membrane container: core data structure of the P system.

A Membrane holds PObjects, child membranes, and rules.
It handles rule matching, maximal batch selection, signal execution,
dissolution, inbox management, and tree printing.
"""
import copy
import random
import inspect
from typing import get_type_hints

from .signals import (
    PObject, _Signal, _Stay, _Vanish, _Out, _Into, _Clone, _Halt,
    OUT, STAY, HERE, VANISH, CLONE, INTO, HALT,
)
from .rules import RuleSpec, PlannedApplication, MembraneBatch
from .PExceptions import (
    RootDissolveError, MembraneCycleError, ElementaryMembraneError,
    ObjectAlreadyPlacedError, InvalidObjectTypeError, ActionReturnedNoneError,
)
from .sql_backend import SqlMatcherBackend
from .ast_guard import analyze_guard


# ── Helper ───────────────────────────────────────────

def _deepcopy_pobject_without_membrane(obj: PObject) -> PObject:
    """Deep-copy a PObject, ensuring the clone's _membrane is None.

    Prevents stale membrane references from leaking into forked copies
    or newly-cloned objects.
    """
    saved = obj._membrane
    obj._membrane = None
    try:
        clone = copy.deepcopy(obj)
    finally:
        obj._membrane = saved
    clone._membrane = None
    return clone


# ── Membrane ─────────────────────────────────────────

class Membrane:
    def __init__(self, name: str):
        self._name = name
        self._objects: list = []
        self._children: list = []
        self._parent = None
        self._rules: list[RuleSpec] = []
        self._last_fired: bool = True
        self._woke_up_from_inbox: bool = False
        self._pending_dissolve: bool = False
        self._inbox: list = []
        self._sql_backend = None

        for attr_name, method in type(self).__dict__.items():
            if not callable(method):
                continue
            mode = getattr(method, "_p_rule_mode", None)
            if mode not in {"python", "auto"}:
                continue

            sig = inspect.signature(method)
            params = list(sig.parameters.keys())
            obj_params = params[1:]
            arity = len(obj_params)
            if arity <= 0:
                continue

            try:
                hints = get_type_hints(method, globalns=method.__globals__, localns=vars(type(self)))
            except Exception:
                hints = {}

            types = []
            for p in obj_params:
                t = hints.get(p, PObject)
                if not isinstance(t, type):
                    t = PObject
                types.append(t)

            bound_action = method.__get__(self, type(self))
            priority = getattr(method, "_p_priority", 1)
            if type(priority) is not int:
                raise ValueError(f"Priority must be an integer, got {type(priority).__name__}")
            if priority < 1:
                raise ValueError(f"Priority must be >= 1, got {priority}")

            rule = RuleSpec(
                arity=arity,
                types=types,
                param_names=obj_params,
                guard=getattr(method, "_p_guard", None),
                action=bound_action,
                name=attr_name,
                internal_id=len(self._rules),
                mode=mode,
                priority=priority,
            )
            self._validate_rule(rule, getattr(method, "_p_sql_constraints", ()))
            self._rules.append(rule)

    def _validate_rule(self, rule: RuleSpec, sql_constraints=()):
        if rule.mode == "python":
            if not callable(rule.guard):
                raise ValueError(f"Python rule '{rule.name}' requires @when_py(callable_guard)")
            return

        if rule.mode == "auto":
            if not callable(rule.guard):
                raise ValueError(f"Rule '{rule.name}' requires a callable guard")
            analysis = analyze_guard(rule.guard, rule.param_names)
            rule.mode = analysis.mode
            rule.sql_clauses = analysis.clauses
            rule.sql_required_attrs = {
                slot: tuple(sorted(attrs))
                for slot, attrs in sorted(analysis.required_attrs.items())
            }
            rule.callback_fn = analysis.callback_fn
            return

        raise ValueError(f"Unknown rule mode {rule.mode!r} for rule '{rule.name}'")


    def __iadd__(self, obj: PObject):
        if not isinstance(obj, PObject):
            raise InvalidObjectTypeError(obj)
        if obj._membrane is not None and obj._membrane is not self:
            raise ObjectAlreadyPlacedError(obj, obj._membrane, self)
        if obj._membrane is self and obj in self._objects:
            raise ValueError(
                f"Object {obj!r} is already present in membrane '{self._name}'. "
                f"An object cannot appear twice in the same membrane."
            )
        obj._membrane = self
        self._objects.append(obj)
        return self

    def __lshift__(self, child: "Membrane"):
        if child is self:
            raise MembraneCycleError(self._name, self._name)
        if self._is_ancestor(child):
            raise MembraneCycleError(self._name, child._name)
        if child._parent is not None:
            raise ValueError(
                f"Membrane '{child._name}' already has parent '{child._parent._name}'. "
                f"Detach it first before re-parenting."
            )
        child._parent = self
        self._children.append(child)
        return self

    def _is_ancestor(self, other: "Membrane") -> bool:
        cursor = self._parent
        while cursor is not None:
            if cursor is other:
                return True
            cursor = cursor._parent
        return False

    def stay(self) -> _Stay:
        return STAY

    def vanish(self) -> _Vanish:
        return VANISH

    def out(self) -> _Out:
        return OUT

    def clone(self) -> _Clone:
        return CLONE

    def into(self, child=None) -> _Into:
        if child is None:
            return INTO()
        if isinstance(child, Membrane):
            if child not in self._children:
                raise ValueError(
                    f"Membrane '{child._name}' is not a direct child of '{self._name}'. "
                    f"Add it first with self << child."
                )
            return INTO(child._name)
        return INTO(child)

    def has_children(self) -> bool:
        return bool(self._children)

    def has_child(self, name: str) -> bool:
        return any(c._name == name for c in self._children)

    def child(self, name: str) -> "Membrane":
        for c in self._children:
            if c._name == name:
                return c
        raise KeyError(f"No child named '{name}'")

    def close(self):
        for child in self._children:
            child.close()
        if self._sql_backend is not None:
            try:
                self._sql_backend.close()
            finally:
                self._sql_backend = None

    def _sql(self):
        if self._sql_backend is None:
            self._sql_backend = SqlMatcherBackend()
        return self._sql_backend

    def _flush_inbox(self):
        self._woke_up_from_inbox = bool(self._inbox)
        if self._inbox:
            for obj in self._inbox:
                obj._membrane = self
            self._objects.extend(self._inbox)
            self._inbox.clear()
        for child in self._children:
            child._flush_inbox()

    @property
    def is_idle(self) -> bool:
        """A membrane is idle if it didn't fire last step and received no new objects."""
        return not self._last_fired and not self._woke_up_from_inbox



    def _parse_result(self, result, arity: int, rule: RuleSpec, objs: list):
        if result is None:
            raise ActionReturnedNoneError(rule.name, repr(objs))
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], list):
            signals_part, produced = result
        else:
            signals_part, produced = result, []
        if arity == 1:
            if not isinstance(signals_part, _Signal):
                raise ValueError(
                    f"Rule '{rule.name}' (arity=1) must return a Signal or (Signal, produced_list). "
                    f"Got: {signals_part!r}"
                )
            signals = [signals_part]
        else:
            try:
                signals = list(signals_part)
            except TypeError as e:
                raise ValueError(
                    f"Rule '{rule.name}' (arity={arity}) must return an iterable of {arity} Signals "
                    f"or (signals_iterable, produced_list). Got: {signals_part!r}"
                ) from e
            if len(signals) != arity:
                raise ValueError(
                    f"Rule '{rule.name}' (arity={arity}) returned {len(signals)} signals; "
                    f"expected exactly {arity}."
                )
        for s in signals:
            if not isinstance(s, _Signal):
                raise ValueError(f"Rule '{rule.name}' returned non-Signal element in signals: {s!r}")
        return signals, produced

    def _normalize_produced(self, produced: list) -> list[tuple[PObject, _Signal]]:
        items = []
        seen_produced_ids = set()
        
        for item in produced:
            if isinstance(item, tuple):
                if len(item) != 2:
                    raise ValueError(f"Produced tuple must be exactly (PObject, target), got {item}")
                obj, target = item
                if not isinstance(target, _Signal):
                    raise ValueError(f"Produced object target must be a signal, got {type(target).__name__}")
            else:
                obj = item
                target = HERE

            if not isinstance(obj, PObject):
                raise InvalidObjectTypeError(obj)

            if obj._membrane is not None:
                raise ObjectAlreadyPlacedError(obj, obj._membrane, self)

            obj_id = id(obj)
            if obj_id in seen_produced_ids:
                raise ValueError("The same produced object instance cannot appear more than once in the produced list. Create a new object or use CLONE.times(n).")
            seen_produced_ids.add(obj_id)

            if target._diss:
                raise ValueError("Produced object target cannot be a dissolve signal")

            if isinstance(target, _Vanish):
                raise ValueError("Produced object target cannot be VANISH")

            if isinstance(target, (_Stay, _Out, _Into)):
                items.append((obj, target))
            elif isinstance(target, _Clone):
                if type(target._n) is not int or target._n < 1:
                    raise ValueError(f"CLONE.times(n) for produced objects requires an integer n >= 1, got {target._n}")
                for _ in range(target._n):
                    cloned_obj = _deepcopy_pobject_without_membrane(obj)
                    if target._fn:
                        target._fn(cloned_obj)
                    items.append((cloned_obj, HERE))
            else:
                raise ValueError(f"Invalid produced object target: {target}")

        return items

    def _commit_produced(self, obj: PObject, target: _Signal, to_add: list):
        if isinstance(target, _Stay):
            obj._membrane = self
            to_add.append(obj)
        elif isinstance(target, _Out):
            if self._parent is not None:
                obj._membrane = self._parent
                self._parent._inbox.append(obj)
            else:
                obj._membrane = None
        elif isinstance(target, _Into):
            if not self._children:
                raise ElementaryMembraneError(self._name, target.child_name or "<random>")
            if target.child_name is None:
                dest = random.choice(self._children)
            else:
                dest = next((c for c in self._children if c._name == target.child_name), None)
                if dest is None:
                    raise KeyError(f"No child named '{target.child_name}' in membrane '{self._name}'")
            obj._membrane = dest
            dest._inbox.append(obj)
        else:
            raise ValueError(f"Unsupported produced target: {target}")

    def _commit_signal(self, obj: PObject, sig: _Signal, to_add: list):
        if isinstance(sig, _Stay):
            return
        if isinstance(sig, _Halt):
            # HALT leaves the object in place (like STAY). The PSystem
            # captures the halting object and stops the run.
            return
        if isinstance(sig, _Vanish):
            if obj in self._objects:
                self._objects.remove(obj)
            obj._membrane = None
            return
        if isinstance(sig, _Out):
            if obj in self._objects:
                self._objects.remove(obj)
            if self._parent is not None:
                obj._membrane = self._parent
                self._parent._inbox.append(obj)
            else:
                obj._membrane = None
            return
        if isinstance(sig, _Into):
            if not self._children:
                raise ElementaryMembraneError(self._name, sig.child_name or "<random>")
            if sig.child_name is None:
                dest = random.choice(self._children)
            else:
                dest = next((c for c in self._children if c._name == sig.child_name), None)
                if dest is None:
                    raise KeyError(f"No child named '{sig.child_name}' in membrane '{self._name}'")
            if obj in self._objects:
                self._objects.remove(obj)
            obj._membrane = dest
            dest._inbox.append(obj)
            return
        if isinstance(sig, _Clone):
            for _ in range(sig._n):
                new_obj = _deepcopy_pobject_without_membrane(obj)
                new_obj._membrane = self
                if sig._fn:
                    sig._fn(new_obj)
                to_add.append(new_obj)
            return
        raise ValueError(f"Unknown signal type: {sig!r}")

    def _python_find_one(self, rule: RuleSpec, objects: list[PObject]) -> tuple[PObject, ...] | None:
        shuffled = list(objects)
        random.shuffle(shuffled)

        slot_candidates = []
        for i in range(rule.arity):
            t = rule.types[i]
            cands = [obj for obj in shuffled if isinstance(obj, t)]
            if not cands:
                return None
            slot_candidates.append(cands)

        if rule.arity == 1:
            for obj in slot_candidates[0]:
                if rule.guard(obj):
                    return (obj,)
            return None

        chosen = [None] * rule.arity
        chosen_ids = set()

        def fill(slot: int) -> bool:
            if slot == rule.arity:
                candidate = tuple(chosen)
                if rule.guard(*candidate):
                    return True
                return False
            for cand in slot_candidates[slot]:
                cand_id = id(cand)
                if cand_id in chosen_ids:
                    continue
                chosen[slot] = cand
                chosen_ids.add(cand_id)
                if fill(slot + 1):
                    return True
                chosen_ids.remove(cand_id)
                chosen[slot] = None
            return False

        if fill(0):
            return tuple(chosen)
        return None

    def _find_one_match(self, rule: RuleSpec, objects: list[PObject]) -> tuple[PObject, ...] | None:
        if rule.mode == "python":
            return self._python_find_one(rule, objects)
        if rule.mode in ("sql", "mixed"):
            backend = self._sql()
            if backend.has_active_selection:
                return backend.find_one_in_selection(rule)
            return backend.find_one(rule, objects)
        raise RuntimeError(f"Unknown rule mode: {rule.mode!r}")

    def _choose_application(self, applicable: list[PlannedApplication], strategy: str) -> PlannedApplication:
        best_priority = min(app.rule.priority for app in applicable)
        best_apps = [app for app in applicable if app.rule.priority == best_priority]

        if strategy == "FIFO":
            best_apps.sort(key=lambda app: app.rule.internal_id)
            return best_apps[0]
        elif strategy == "LRU":
            def lru_key(app):
                tick = app.rule.last_used_tick
                return (-1 if tick is None else tick)
            
            min_key = min(lru_key(app) for app in best_apps)
            lru_apps = [app for app in best_apps if lru_key(app) == min_key]
            return random.choice(lru_apps)
        else:
            return random.choice(best_apps)

    def _select_maximal_batch(self, psystem=None) -> MembraneBatch:
        remaining = list(self._objects)
        batch = MembraneBatch()
        sql_rules = [rule for rule in self._rules if rule.mode in ("sql", "mixed")]
        backend = self._sql() if sql_rules else None
        strategy = psystem.strategy if psystem else "RANDOM"

        if backend is not None:
            backend.begin_selection(sql_rules, remaining)

        try:
            while True:
                applicable = []
                for rule in self._rules:
                    match = self._find_one_match(rule, remaining)
                    if match is not None:
                        applicable.append(PlannedApplication(rule=rule, match=tuple(match)))
                if not applicable:
                    break
                selected = self._choose_application(applicable, strategy)
                if psystem is not None and strategy == "LRU":
                    selected.rule.last_used_tick = psystem._selection_tick
                    psystem._selection_tick += 1

                batch.applications.append(selected)
                selected_ids = {id(obj) for obj in selected.match}
                remaining = [obj for obj in remaining if id(obj) not in selected_ids]
                if backend is not None:
                    backend.delete_objects(selected.match)
            return batch
        finally:
            if backend is not None:
                backend.end_selection()

    def _apply_batch(self, batch: MembraneBatch, psystem=None) -> bool:
        fired = False
        dissolve_after = False
        to_add = []
        halting_object = None

        for application in batch.applications:
            rule = application.rule
            match = list(application.match)
            result = rule.action(*match)
            signals, produced = self._parse_result(result, rule.arity, rule, match)

            produced_items = self._normalize_produced(produced)
            for obj, target in produced_items:
                self._commit_produced(obj, target, to_add)

            for obj, sig in zip(match, signals):
                if sig._diss:
                    dissolve_after = True
                if isinstance(sig, _Halt) and halting_object is None:
                    halting_object = obj
                self._commit_signal(obj, sig, to_add)
            fired = True

            if halting_object is not None:
                # Stop processing further applications in this batch.
                break

        self._objects.extend(to_add)
        if dissolve_after:
            self._pending_dissolve = True
        if halting_object is not None and psystem is not None:
            psystem._halted_object = halting_object
        return fired

    def _apply_batch_parallel_delta(
        self,
        batch: MembraneBatch,
        path: tuple[int, ...],
    ):
        from .parallel import (
            ObjectEnvelope, ParallelDelivery, ParallelMembraneResult,
            _detach_for_ipc,
        )

        initial_ids = {id(obj) for obj in self._objects}
        local_objects = list(self._objects)
        deliveries = []
        fired = False
        dissolve_after = False
        selected_rule_ids = []
        halting_object = None

        def remove_identity(items, target):
            return [obj for obj in items if obj is not target]

        def envelope(obj: PObject) -> ObjectEnvelope:
            origin_id = id(obj) if id(obj) in initial_ids else None
            _detach_for_ipc(obj)
            return ObjectEnvelope(origin_id=origin_id, obj=obj)

        def target_path_for_into(sig: _Into) -> tuple[int, ...]:
            if not self._children:
                raise ElementaryMembraneError(self._name, sig.child_name or "<random>")

            if sig.child_name is None:
                idx = random.randrange(len(self._children))
                return path + (idx,)

            for idx, child in enumerate(self._children):
                if child._name == sig.child_name:
                    return path + (idx,)

            raise KeyError(f"No child named '{sig.child_name}' in membrane '{self._name}'")

        is_root = len(path) == 0

        for application in batch.applications:
            rule = application.rule
            match = list(application.match)
            result = rule.action(*match)
            signals, produced = self._parse_result(result, rule.arity, rule, match)

            produced_items = self._normalize_produced(produced)
            for obj, target in produced_items:
                if isinstance(target, _Stay):
                    obj._membrane = self
                    local_objects.append(obj)
                elif isinstance(target, _Out):
                    if is_root:
                        tp = None
                    else:
                        tp = path[:-1]
                    deliveries.append(ParallelDelivery(
                        target_path=tp,
                        item=envelope(obj),
                    ))
                elif isinstance(target, _Into):
                    tp = target_path_for_into(target)
                    deliveries.append(ParallelDelivery(
                        target_path=tp,
                        item=envelope(obj),
                    ))
                else:
                    raise ValueError(f"Unsupported produced target: {target}")

            for obj, sig in zip(match, signals):
                if sig._diss:
                    dissolve_after = True

                if isinstance(sig, _Stay):
                    # Object remains in local_objects (already there).
                    pass
                elif isinstance(sig, _Halt):
                    # Object stays in place; halt is signalled to parent process.
                    if halting_object is None:
                        halting_object = obj
                elif isinstance(sig, _Vanish):
                    local_objects = remove_identity(local_objects, obj)
                elif isinstance(sig, _Out):
                    local_objects = remove_identity(local_objects, obj)
                    if is_root:
                        tp = None
                    else:
                        tp = path[:-1]
                    deliveries.append(ParallelDelivery(
                        target_path=tp,
                        item=envelope(obj),
                    ))
                elif isinstance(sig, _Into):
                    local_objects = remove_identity(local_objects, obj)
                    tp = target_path_for_into(sig)
                    deliveries.append(ParallelDelivery(
                        target_path=tp,
                        item=envelope(obj),
                    ))
                elif isinstance(sig, _Clone):
                    # Original stays in local_objects.
                    for _ in range(sig._n):
                        new_obj = _deepcopy_pobject_without_membrane(obj)
                        new_obj._membrane = self
                        if sig._fn:
                            sig._fn(new_obj)
                        local_objects.append(new_obj)
                else:
                    raise ValueError(f"Unknown signal type: {sig!r}")

            fired = True
            selected_rule_ids.append(rule.internal_id)

            if halting_object is not None:
                # Stop processing further applications in this batch.
                break

        # Capture origin_id BEFORE local_objects are enveloped (which detaches
        # them); origin_id only depends on id(), so order doesn't actually
        # matter, but we compute it explicitly here for clarity.
        halted_origin_id = None
        if halting_object is not None:
            halted_origin_id = id(halting_object) if id(halting_object) in initial_ids else None

        local_envelopes = [envelope(obj) for obj in local_objects]

        halted_envelope = None
        if halting_object is not None:
            halted_envelope = ObjectEnvelope(origin_id=halted_origin_id, obj=halting_object)

        return ParallelMembraneResult(
            path=path,
            local_objects=local_envelopes,
            deliveries=deliveries,
            fired=fired,
            pending_dissolve=dissolve_after,
            selected_rule_ids=selected_rule_ids,
            halted_object=halted_envelope,
        )

    def _dissolve(self):
        if self._parent is None:
            raise RootDissolveError(self._name)
        for obj in self._objects + self._inbox:
            obj._membrane = self._parent
        self._parent._inbox.extend(self._objects)
        self._parent._inbox.extend(self._inbox)
        self._objects.clear()
        self._inbox.clear()
        for child in self._children:
            child._parent = self._parent
            self._parent._children.append(child)
        self._children.clear()
        self._parent._children.remove(self)
        self._parent = None
        self._rules = []
        self._last_fired = False
        if self._sql_backend is not None:
            try:
                self._sql_backend.close()
            finally:
                self._sql_backend = None

    def is_halted(self) -> bool:
        no_pending = not self._inbox
        return (not self._last_fired) and no_pending and all(c.is_halted() for c in self._children)

    def __repr__(self):
        return f"[{self._name}]  {self._objects} {self._inbox}"

    def tree_str(self, indent: int = 0) -> str:
        pad = "    " * indent
        lines = [pad + repr(self)]
        for child in self._children:
            lines.append(child.tree_str(indent + 1))
        return "\n".join(lines)
