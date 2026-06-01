"""PSystem: the simulation orchestrator.

PSystem manages the global clock and dispatches between
the sequential engine (sync=True, default) and the
parallel engine (sync=False, requires fork).
"""
import os

from .membrane import Membrane
from .parallel import (
    ObjectEnvelope, ParallelDelivery, ParallelMembraneResult,
    _ParallelSelectionContext,
    _membrane_at_path, _collect_membranes_preorder_with_paths,
    _copy_pobject_state_in_place,
    _parallel_membrane_worker, _PARALLEL_ROOT,
)
from . import parallel as _parallel_mod  # for setting _PARALLEL_ROOT


class PSystem:
    def __init__(
        self,
        root: Membrane,
        strategy: str = "RANDOM",
        sync: bool = True,
        workers: int | None = None,
    ):
        self.root = root
        self._step_count = 0
        self._closed = False
        self._halted_object = None
        
        if not isinstance(strategy, str):
            raise ValueError(f"Strategy must be a string, got {type(strategy).__name__}")
        strategy = strategy.upper()
        if strategy not in ("RANDOM", "FIFO", "LRU"):
            raise ValueError(f"Invalid strategy {strategy!r}")
            
        self.strategy = strategy
        self._selection_tick = 0
        self._reset_rule_usage_state()

        if type(sync) is not bool:
            raise ValueError(f"sync must be a boolean, got {type(sync).__name__}")

        if workers is not None:
            if type(workers) is not int or workers < 1:
                raise ValueError("workers must be None or an integer >= 1")

        self.sync = sync
        self.workers = workers

    @property
    def halted_object(self):
        """The object that triggered HALT, or None if run() terminated normally."""
        return self._halted_object

    def _reset_rule_usage_state(self):
        membranes = self._collect_membranes_preorder()
        for mem in membranes:
            for rule in mem._rules:
                rule.last_used_tick = None

    def close(self):
        if self._closed:
            return
        self.root.close()
        self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def run(self, verbose: bool = True, max_steps: int = 500):
        if self.sync:
            self._run_sequential(verbose=verbose, max_steps=max_steps)
        else:
            self._run_parallel(verbose=verbose, max_steps=max_steps)
        return self._halted_object

    def _run_sequential(self, verbose: bool = True, max_steps: int = 500) -> None:
        if verbose:
            print(f"  init:\n{self.root.tree_str(2)}")
        while self._step_count < max_steps:
            self._step_count += 1
            self.root._flush_inbox()
            membranes = self._collect_membranes_preorder()
            batches = [(mem, mem._select_maximal_batch(self)) for mem in membranes]
            fired = False
            for mem, batch in batches:
                fired |= mem._apply_batch(batch, psystem=self)
                mem._last_fired = bool(batch.applications)
                if self._halted_object is not None:
                    break
            self._commit_pending_dissolutions_bottom_up()
            if fired and verbose:
                print(f"  step {self._step_count:>2}:\n{self.root.tree_str(2)}")
            if self._halted_object is not None:
                if verbose:
                    print(f"  HALT triggered by {self._halted_object!r}")
                break
            if self.root.is_halted():
                break

    def _run_parallel(self, verbose: bool = True, max_steps: int = 500) -> None:
        import multiprocessing as mp
        from multiprocessing.connection import wait

        methods = mp.get_all_start_methods()
        if "fork" not in methods:
            raise RuntimeError(
                "PSystem parallel mode sync=False requires multiprocessing start method 'fork'. "
                "This first implementation does not support spawn/Windows because rule guards "
                "and membrane methods may not be pickleable."
            )

        ctx = mp.get_context("fork")

        if verbose:
            print(f"  init:\n{self.root.tree_str(2)}")

        while self._step_count < max_steps:
            self._step_count += 1

            self.root._flush_inbox()

            path_mem_pairs = _collect_membranes_preorder_with_paths(self.root)
            
            active_paths = []
            for path, mem in path_mem_pairs:
                if not mem.is_idle:
                    active_paths.append(path)
                    
            paths = active_paths

            if not paths:
                self._commit_pending_dissolutions_bottom_up()
                if self.root.is_halted():
                    break
                continue

            # ── Build origin object map ──────────────────────────
            origin_objects = {}
            for _, mem in path_mem_pairs:
                for obj in mem._objects:
                    oid = id(obj)
                    if oid in origin_objects:
                        raise RuntimeError(
                            "Internal ownership error: same object appears in multiple membranes."
                        )
                    origin_objects[oid] = obj

            # ── Choose worker count ──────────────────────────────
            cpu_count = os.cpu_count() or 1
            max_workers = self.workers or cpu_count
            max_workers = max(1, min(max_workers, len(paths)))

            # ── Fork workers in chunks ───────────────────────────
            _parallel_mod._PARALLEL_ROOT = self.root

            all_results = []
            errors = []

            try:
                for chunk_start in range(0, len(paths), max_workers):
                    chunk = paths[chunk_start:chunk_start + max_workers]

                    processes = []
                    conns = []

                    for p in chunk:
                        parent_conn, child_conn = ctx.Pipe(duplex=False)
                        proc = ctx.Process(
                            target=_parallel_membrane_worker,
                            args=(p, self.strategy, self._selection_tick, child_conn),
                        )
                        proc.start()
                        child_conn.close()

                        processes.append(proc)
                        conns.append(parent_conn)

                    remaining = set(conns)

                    while remaining:
                        ready = wait(remaining)
                        for conn in ready:
                            remaining.remove(conn)
                            try:
                                msg = conn.recv()
                                status = msg[0]
                                payload = msg[1:]
                            except EOFError:
                                errors.append("Worker exited without sending a result.")
                                continue

                            if status == "ok":
                                all_results.append(payload[0])
                            else:
                                w_path, tb = payload
                                errors.append(
                                    f"Worker failed for membrane path {w_path}:\n{tb}"
                                )

                    for proc in processes:
                        proc.join()

                    for proc in processes:
                        if proc.exitcode != 0:
                            errors.append(
                                f"Worker process exited with code {proc.exitcode}."
                            )

                    for conn in conns:
                        conn.close()

            finally:
                _parallel_mod._PARALLEL_ROOT = None

            if errors:
                raise RuntimeError(
                    "Parallel membrane step failed:\n" + "\n".join(errors)
                )

            # ── Commit parallel results in parent process ────────

            # Sort results by membrane preorder path.
            path_order = {path: i for i, path in enumerate(paths)}
            all_results.sort(key=lambda r: path_order[r.path])

            active_origin_ids = set()

            def restore_item(item: ObjectEnvelope, target_mem):
                if item.origin_id is not None:
                    if item.origin_id not in origin_objects:
                        raise RuntimeError(
                            f"Unknown original object id returned by worker: {item.origin_id}"
                        )

                    obj = origin_objects[item.origin_id]
                    _copy_pobject_state_in_place(obj, item.obj)
                    active_origin_ids.add(item.origin_id)
                else:
                    obj = item.obj

                obj._membrane = target_mem
                return obj

            # 1. Commit local objects first.
            fired = False

            for result in all_results:
                mem = _membrane_at_path(self.root, result.path)

                restored_objects = []
                for item in result.local_objects:
                    restored_objects.append(restore_item(item, mem))

                mem._objects = restored_objects
                mem._last_fired = result.fired
                mem._pending_dissolve = mem._pending_dissolve or result.pending_dissolve

                fired = fired or result.fired

            # 2. Commit deliveries second.
            for result in all_results:
                for delivery in result.deliveries:
                    if delivery.target_path is None:
                        # Sent OUT from root; object leaves the system.
                        if delivery.item.origin_id is not None:
                            obj = origin_objects[delivery.item.origin_id]
                            _copy_pobject_state_in_place(obj, delivery.item.obj)
                            obj._membrane = None
                            active_origin_ids.add(delivery.item.origin_id)
                        continue

                    dest = _membrane_at_path(self.root, delivery.target_path)
                    obj = restore_item(delivery.item, dest)
                    dest._inbox.append(obj)

            # 3. Clear vanished objects.
            for oid, obj in origin_objects.items():
                if oid not in active_origin_ids:
                    obj._membrane = None

            # 4. Update LRU usage state.
            if self.strategy == "LRU":
                for result in all_results:
                    mem = _membrane_at_path(self.root, result.path)
                    for rule_id in result.selected_rule_ids:
                        mem._rules[rule_id].last_used_tick = self._selection_tick
                        self._selection_tick += 1

            # 5. Commit dissolutions.
            self._commit_pending_dissolutions_bottom_up()

            # 6. Check whether any worker hit a HALT signal.
            for result in all_results:
                if result.halted_object is not None:
                    env = result.halted_object
                    if env.origin_id is not None and env.origin_id in origin_objects:
                        self._halted_object = origin_objects[env.origin_id]
                    else:
                        self._halted_object = env.obj
                    break

            if fired and verbose:
                print(f"  step {self._step_count:>2}:\n{self.root.tree_str(2)}")

            if self._halted_object is not None:
                if verbose:
                    print(f"  HALT triggered by {self._halted_object!r}")
                break

            if self.root.is_halted():
                break

    def _collect_membranes_preorder(self) -> list[Membrane]:
        ordered = []

        def visit(mem: Membrane):
            ordered.append(mem)
            for child in mem._children:
                visit(child)

        visit(self.root)
        return ordered

    def _commit_pending_dissolutions_bottom_up(self):
        for mem in reversed(self._collect_membranes_preorder()):
            if mem._pending_dissolve:
                mem._pending_dissolve = False
                mem._dissolve()
