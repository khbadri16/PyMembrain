from __future__ import annotations
import re
import random
import sqlite3
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Sequence


_SHARED_TABLE = "pm_candidates"
SQL_RANDOM_BATCH = 8


@dataclass
class MatcherDiagnostics:
    queries_started: int = 0
    routed_to_sqlite: int = 0
    rows_inserted: int = 0
    rows_examined: int = 0
    callback_rejections: int = 0
    candidates_accepted: int = 0
    rows_deleted: int = 0
    selection_sessions_started: int = 0


@dataclass(frozen=True)
class CompiledSqlRule:
    rule_name: str
    required_attrs: Dict[int, tuple[str, ...]]
    exported_attrs: tuple[str, ...]
    select_sql: str
    select_batch_sql: str
    select_params: tuple[Any, ...]


@dataclass
class SelectionSession:
    oid_to_obj: dict[int, object]
    obj_id_to_oid: dict[int, int]
    exported_attrs: tuple[str, ...]


class SqlMatcherBackend:
    """Optimized SQLite matcher for high-arity + complex callback rules."""

    def __init__(self):
        self._conn = sqlite3.connect(":memory:")
        self._diag = MatcherDiagnostics()
        self._compiled_cache: Dict[Any, CompiledSqlRule] = {}
        self._active_session: SelectionSession | None = None

    @property
    def diagnostics(self) -> MatcherDiagnostics:
        return self._diag

    @property
    def has_active_selection(self) -> bool:
        return self._active_session is not None

    def close(self):
        self.end_selection()
        conn = getattr(self, "_conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        self._conn = None
        self._compiled_cache.clear()

    def _compile_rule(self, rule) -> CompiledSqlRule:
        required_attrs = rule.sql_required_attrs
        exported_attrs = tuple(sorted({attr for attrs in required_attrs.values() for attr in attrs}))

        aliases = [f"t{idx}" for idx in range(rule.arity)]
        where_parts: list[str] = []
        params: list[Any] = []

        # Distinctness
        for i in range(rule.arity):
            for j in range(i + 1, rule.arity):
                where_parts.append(f"{aliases[i]}.oid <> {aliases[j]}.oid")

        # Type checks — use pre-computed boolean columns, no LIKE scan
        for slot, typ in enumerate(rule.types):
            col = _type_col_name(typ)
            where_parts.append(f"{aliases[slot]}.{col} = 1")

        # AST-analyzed clauses
        for template, clause_params in rule.sql_clauses:
            rendered = template.format(*aliases)
            where_parts.append(rendered)
            params.extend(clause_params)

        select_cols = ", ".join(f"{alias}.oid" for alias in aliases)
        from_clause = ", ".join(f"{_SHARED_TABLE} {alias}" for alias in aliases)
        where_sql = " AND ".join(where_parts) if where_parts else "1=1"
        base_sql = f"SELECT {select_cols} FROM {from_clause} WHERE {where_sql}"

        return CompiledSqlRule(
            rule_name=rule.name,
            required_attrs=required_attrs,
            exported_attrs=exported_attrs,
            select_sql=f"{base_sql} LIMIT {SQL_RANDOM_BATCH}",
            select_batch_sql=f"{base_sql} LIMIT ? OFFSET ?",
            select_params=tuple(params),
        )

    def _ensure_compiled(self, rule) -> CompiledSqlRule:
        compiled = self._compiled_cache.get(rule)
        if compiled is None:
            compiled = self._compile_rule(rule)
            self._compiled_cache[rule] = compiled
        return compiled

    def begin_selection(self, rules: Sequence[object], objects: Sequence[object]):
        self.end_selection()

        exported_attrs = sorted({
            attr for rule in rules
            for attrs in getattr(rule, "sql_required_attrs", {}).values()
            for attr in attrs
        })

        # Collect all required types across rules; map to deterministic column names.
        # Sorted by col_name for a stable schema regardless of rule ordering.
        type_col_map: Dict[str, type] = {}
        for rule in rules:
            for typ in getattr(rule, "types", []):
                type_col_map[_type_col_name(typ)] = typ
        type_cols = sorted(type_col_map.items())   # [(col_name, type_obj), ...]

        # Schema: oid | is_<T>... | a_<attr>...
        cols = ["oid INTEGER PRIMARY KEY"]
        cols.extend(f"{col_name} INTEGER NOT NULL DEFAULT 0" for col_name, _ in type_cols)
        cols.extend(f"a_{attr}" for attr in exported_attrs)

        self._conn.execute(f"DROP TABLE IF EXISTS {_SHARED_TABLE}")
        self._conn.execute(f"CREATE TEMP TABLE {_SHARED_TABLE} ({', '.join(cols)})")

        shuffled_objects = list(objects)
        random.shuffle(shuffled_objects)

        oid_to_obj: dict[int, object] = {}
        obj_id_to_oid: dict[int, int] = {}

        type_col_names = [col_name for col_name, _ in type_cols]
        type_col_types = [typ        for _, typ  in type_cols]
        insert_cols = ["oid"] + type_col_names + [f"a_{attr}" for attr in exported_attrs]
        placeholders = ", ".join(["?"] * len(insert_cols))
        insert_sql = f"INSERT INTO {_SHARED_TABLE} ({', '.join(insert_cols)}) VALUES ({placeholders})"

        rows = []
        for oid, obj in enumerate(shuffled_objects):
            oid_to_obj[oid] = obj
            obj_id_to_oid[id(obj)] = oid
            row: list = [oid]
            for typ in type_col_types:
                row.append(1 if isinstance(obj, typ) else 0)
            for attr in exported_attrs:
                row.append(_sqlite_value(getattr(obj, attr, None)))
            rows.append(tuple(row))

        if rows:
            self._conn.executemany(insert_sql, rows)
            self._diag.rows_inserted += len(rows)

            if len(rows) > 100:
                # Composite covering indexes: (is_T, a_attr) per slot-type × attr
                # pair actually used together by a rule — keeps index count targeted.
                index_pairs: set[tuple[str, str]] = set()
                for rule in rules:
                    for slot_idx, typ in enumerate(getattr(rule, "types", [])):
                        col_name = _type_col_name(typ)
                        for attr in getattr(rule, "sql_required_attrs", {}).get(slot_idx, ()):
                            index_pairs.add((col_name, attr))
                for col_name, attr in sorted(index_pairs):
                    idx_name = f"idx_{col_name}_{attr}"
                    self._conn.execute(
                        f"CREATE INDEX {idx_name} ON {_SHARED_TABLE}({col_name}, a_{attr})"
                    )

        self._diag.selection_sessions_started += 1
        self._active_session = SelectionSession(
            oid_to_obj=oid_to_obj,
            obj_id_to_oid=obj_id_to_oid,
            exported_attrs=tuple(exported_attrs),
        )

    def end_selection(self):
        self._active_session = None

    def _candidate_passes_callbacks(self, rule, chosen: tuple[object, ...]) -> bool:
        if rule.callback_fn is None:
            return True
        if not bool(rule.callback_fn(*chosen)):
            self._diag.callback_rejections += 1
            return False
        return True

    def find_one_in_selection(self, rule) -> tuple[object, ...] | None:
        if rule.mode not in ("sql", "mixed") or self._active_session is None:
            return None

        self._diag.queries_started += 1
        self._diag.routed_to_sqlite += 1

        compiled = self._ensure_compiled(rule)
        session = self._active_session
        params_base = compiled.select_params

        if rule.callback_fn is None:
            rows = self._conn.execute(compiled.select_sql, params_base).fetchall()
            if not rows:
                return None
            self._diag.rows_examined += len(rows)
            row = random.choice(rows)
            chosen = tuple(session.oid_to_obj[int(oid)] for oid in row)
            self._diag.candidates_accepted += 1
            return chosen

        # === ADAPTIVE BATCH SIZE (big win for arity=6) ===
        arity = rule.arity
        batch_size = 512 if arity >= 5 else 256 if arity >= 3 else 64

        offset = 0
        while True:
            params = (*params_base, batch_size, offset)
            rows = self._conn.execute(compiled.select_batch_sql, params).fetchall()

            self._diag.rows_examined += len(rows)
            if not rows:
                return None

            valid_choices = []
            for row in rows:
                chosen = tuple(session.oid_to_obj[int(oid)] for oid in row)
                if self._candidate_passes_callbacks(rule, chosen):
                    valid_choices.append(chosen)

            if valid_choices:
                self._diag.candidates_accepted += 1
                return random.choice(valid_choices)

            offset += batch_size

    def delete_objects(self, objects: Iterable[object]):
        if self._active_session is None:
            return
        oids = [self._active_session.obj_id_to_oid.get(id(obj)) for obj in objects]
        oids = [oid for oid in oids if oid is not None]
        if not oids:
            return
        placeholders = ",".join("?" for _ in oids)
        self._conn.execute(f"DELETE FROM {_SHARED_TABLE} WHERE oid IN ({placeholders})", tuple(oids))
        self._diag.rows_deleted += len(oids)

    def find_one(self, rule, objects: List[object]) -> tuple[object, ...] | None:
        if rule.mode not in ("sql", "mixed"):
            return None
        self.begin_selection([rule], objects)
        try:
            return self.find_one_in_selection(rule)
        finally:
            self.end_selection()


def _type_col_name(typ: type) -> str:
    """Deterministic, sanitized SQLite column name for a type's boolean presence flag.

    Uses ``module.qualname`` to avoid collisions between same-named types from
    different modules.  Any character that is not a letter, digit, or underscore
    is replaced with ``_``, then the result is prefixed with ``is_``.

    Examples::

        A  in __main__          -> is___main___A
        Token  in mypkg.models  -> is_mypkg_models_Token
    """
    raw = f"{typ.__module__}.{typ.__qualname__}"
    safe = re.sub(r"[^a-zA-Z0-9_]", "_", raw)
    return f"is_{safe}"


def _sql_op(op: str) -> str:
    if op in {"==", "!=", "<", "<=", ">", ">="}:
        return {"==": "=", "!=": "<>"}.get(op, op)
    raise ValueError(f"Unsupported op: {op!r}")


def _sqlite_value(value: Any):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)