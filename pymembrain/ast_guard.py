from __future__ import annotations
import ast
import inspect
from dataclasses import dataclass, field
from typing import Any

_NUMERIC_OPS = {ast.Gt, ast.GtE, ast.Lt, ast.LtE}

_ALL_CMP_OPS = {ast.Eq, ast.NotEq, ast.Gt, ast.GtE, ast.Lt, ast.LtE, ast.In, ast.NotIn, ast.Is, ast.IsNot}

_BINOP_MAP = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}

_CMP_OP_MAP = {
    ast.Eq: "=", ast.NotEq: "<>",
    ast.Gt: ">", ast.GtE: ">=", ast.Lt: "<", ast.LtE: "<=",
}


@dataclass
class GuardAnalysis:
    clauses: list[tuple[str, list[Any]]] = field(default_factory=list)
    required_attrs: dict[int, set[str]] = field(default_factory=dict)
    callback_fn: object = None
    mode: str = "python"  # "sql" | "mixed" | "python"


def find_lambda_ast(guard_fn) -> ast.Lambda | None:
    try:
        filepath = inspect.getfile(guard_fn)
        with open(filepath, encoding="utf-8") as f:
            source = f.read()
        tree = ast.parse(source)
    except (OSError, TypeError, SyntaxError):
        return None

    target_line = guard_fn.__code__.co_firstlineno
    arg_names = tuple(
        guard_fn.__code__.co_varnames[:guard_fn.__code__.co_argcount]
    )
    candidates = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Lambda)
        and node.lineno == target_line
        and tuple(a.arg for a in node.args.args) == arg_names
    ]
    return candidates[0] if len(candidates) == 1 else None


def resolve_name(name: str, guard_fn) -> tuple[bool, Any]:
    free_vars = guard_fn.__code__.co_freevars
    if name in free_vars and guard_fn.__closure__:
        idx = free_vars.index(name)
        try:
            value = guard_fn.__closure__[idx].cell_contents
        except ValueError:
            return False, None
        if isinstance(value, (bool, int, float, str, type(None))):
            return True, value
        return False, None
    if name in guard_fn.__globals__:
        value = guard_fn.__globals__[name]
        if isinstance(value, (bool, int, float, str, type(None))):
            return True, value
    return False, None


def _is_slot_attr(node, param_to_slot: dict) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in param_to_slot
    )


def _translate_value(node, guard_fn, param_to_slot: dict) -> tuple[str, list, dict] | None:
    """
    Translate one value node (atom or arithmetic) to (sql_template, params, required_attrs).
    Returns None if not translatable.
    sql_template uses {N} as slot placeholder (e.g. "{0}.a_v").
    """
    # slot.attr
    if _is_slot_attr(node, param_to_slot):
        slot_idx = param_to_slot[node.value.id]
        attr = node.attr
        return f"{{{slot_idx}}}.a_{attr}", [], {slot_idx: {attr}}

    # literal constant
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (bool, int, float, str, type(None))):
            return "?", [node.value], {}

    # resolved name (closure / global)
    if isinstance(node, ast.Name):
        ok, value = resolve_name(node.id, guard_fn)
        if ok:
            return "?", [value], {}

    # signed numeric literal: -N or +N
    if (isinstance(node, ast.UnaryOp)
            and isinstance(node.op, (ast.USub, ast.UAdd))
            and isinstance(node.operand, ast.Constant)
            and isinstance(node.operand.value, (int, float))):
        value = -node.operand.value if isinstance(node.op, ast.USub) else node.operand.value
        return "?", [value], {}

    # arithmetic binop: both sides must be translatable values
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOP_MAP:
        left = _translate_value(node.left, guard_fn, param_to_slot)
        right = _translate_value(node.right, guard_fn, param_to_slot)
        if left and right:
            sql_op = _BINOP_MAP[type(node.op)]
            merged_attrs = {**left[2]}
            for slot, attrs in right[2].items():
                merged_attrs.setdefault(slot, set()).update(attrs)
            template = f"({left[0]} {sql_op} {right[0]})"
            params = left[1] + right[1]
            return template, params, merged_attrs

    return None


def _typeof_guard(template: str, required_attrs: dict) -> str:
    """Prepend typeof guards for all slot.attr references in a numeric comparison."""
    guards = []
    for slot_idx, attrs in required_attrs.items():
        for attr in attrs:
            guards.append(f"typeof({{{slot_idx}}}.a_{attr}) IN ('integer','real')")
    if guards:
        return " AND ".join(guards) + " AND " + template
    return template


def _translate_clause(node, guard_fn, param_to_slot: dict) -> tuple[str, list, dict] | None:
    """
    Translate one non-BoolOp(And) clause.
    Returns (sql_template, params, required_attrs) or None.
    """

    # BoolOp(Or): all values must be translatable
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        parts = [_translate_clause(v, guard_fn, param_to_slot) for v in node.values]
        if any(p is None for p in parts):
            return None
        merged_attrs: dict = {}
        merged_params: list = []
        sql_parts = []
        for tmpl, params, attrs in parts:
            sql_parts.append(f"({tmpl})")
            merged_params.extend(params)
            for slot, a in attrs.items():
                merged_attrs.setdefault(slot, set()).update(a)
        return " OR ".join(sql_parts), merged_params, merged_attrs

    # UnaryOp Not
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = _translate_clause(node.operand, guard_fn, param_to_slot)
        if inner is None:
            return None
        tmpl, params, attrs = inner
        return f"NOT ({tmpl})", params, attrs

    # Compare
    if isinstance(node, ast.Compare):
        # Only handle single comparator for simplicity
        if len(node.ops) != 1:
            return None
        op = node.ops[0]
        comparator = node.comparators[0]

        # IS None / IS NOT None
        if isinstance(op, ast.Is) and isinstance(comparator, ast.Constant) and comparator.value is None:
            lv = _translate_value(node.left, guard_fn, param_to_slot)
            if lv is None:
                return None
            return f"{lv[0]} IS NULL", lv[1], lv[2]
        if isinstance(op, ast.IsNot) and isinstance(comparator, ast.Constant) and comparator.value is None:
            lv = _translate_value(node.left, guard_fn, param_to_slot)
            if lv is None:
                return None
            return f"{lv[0]} IS NOT NULL", lv[1], lv[2]

        # IN / NOT IN with list/tuple of literals
        if isinstance(op, (ast.In, ast.NotIn)):
            lv = _translate_value(node.left, guard_fn, param_to_slot)
            if lv is None:
                return None
            elts = comparator.elts if isinstance(comparator, (ast.List, ast.Tuple)) else None
            if elts is None:
                return None
            params = []
            for elt in elts:
                if not isinstance(elt, ast.Constant):
                    return None
                params.append(elt.value)
            placeholders = ", ".join("?" * len(params))
            sql_op = "IN" if isinstance(op, ast.In) else "NOT IN"
            all_params = lv[1] + params
            return f"{lv[0]} {sql_op} ({placeholders})", all_params, lv[2]

        # Standard comparison
        if type(op) not in _CMP_OP_MAP:
            return None
        lv = _translate_value(node.left, guard_fn, param_to_slot)
        rv = _translate_value(comparator, guard_fn, param_to_slot)
        if lv is None or rv is None:
            return None
        sql_op = _CMP_OP_MAP[type(op)]
        merged_attrs: dict = {**lv[2]}
        for slot, attrs in rv[2].items():
            merged_attrs.setdefault(slot, set()).update(attrs)
        template = f"{lv[0]} {sql_op} {rv[0]}"
        params = lv[1] + rv[1]
        if type(op) in _NUMERIC_OPS:
            template = _typeof_guard(template, merged_attrs)
        return template, params, merged_attrs

    return None


def analyze_guard(guard_fn, param_names: list[str]) -> GuardAnalysis:
    param_to_slot = {name: idx for idx, name in enumerate(param_names)}
    lambda_node = find_lambda_ast(guard_fn)

    if lambda_node is None:
        return GuardAnalysis(callback_fn=guard_fn, mode="python")

    body = lambda_node.body
    and_values = body.values if (isinstance(body, ast.BoolOp) and isinstance(body.op, ast.And)) else [body]

    sql_clauses: list[tuple[str, list]] = []
    required_attrs: dict[int, set[str]] = {}
    has_callback = False

    for value in and_values:
        result = _translate_clause(value, guard_fn, param_to_slot)
        if result is not None:
            tmpl, params, attrs = result
            sql_clauses.append((tmpl, params))
            for slot, a in attrs.items():
                required_attrs.setdefault(slot, set()).update(a)
        else:
            has_callback = True

    if not sql_clauses:
        return GuardAnalysis(callback_fn=guard_fn, mode="python")

    callback_fn = guard_fn if has_callback else None
    mode = "mixed" if has_callback else "sql"
    return GuardAnalysis(
        clauses=sql_clauses,
        required_attrs=required_attrs,
        callback_fn=callback_fn,
        mode=mode,
    )
