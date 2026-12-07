"""Pure-Python sandboxed Luau AST micro-evaluator (port of src/eval.rs).

Used to concretely evaluate:
1. Fulcrum bootstrap `for` loops (extracting env table constants & inner function).
2. Fulcrum string decryptor functions (works on ALL decryptor variants automatically).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Dict, List, Optional, Tuple, Union

from .ast_nodes import (
    ArrayField,
    AssignStmt,
    BinaryExpr,
    BoolExpr,
    BreakStmt,
    CallExpr,
    ComputedField,
    ContinueStmt,
    DoStmt,
    Expr,
    ExprStmt,
    FieldExpr,
    FunctionExpr,
    IdentExpr,
    IfExpr,
    IfStmt,
    IndexExpr,
    LocalAssignStmt,
    NamedField,
    NilExpr,
    NumberExpr,
    NumericForStmt,
    Param,
    ParenExpr,
    RepeatStmt,
    ReturnStmt,
    SourceSpan,
    Stmt,
    StringExpr,
    TableExpr,
    UnaryExpr,
    VarArgExpr,
    WhileStmt,
    dummy_span,
    make_param,
)


class BuiltinFn(Enum):
    STRING_CHAR = auto()
    UNPACK = auto()
    TABLE_CONCAT = auto()
    TABLE_CREATE = auto()
    GETFENV = auto()
    STRING_LIB = auto()
    TABLE_LIB = auto()
    BIT32_LIB = auto()
    BIT32_BXOR = auto()


@dataclass
class FuncDef:
    params: List[str]
    has_vararg: bool
    body: List[Stmt]


@dataclass(frozen=True)
class TableKeyInt:
    value: int


@dataclass(frozen=True)
class TableKeyStr:
    value: str


TableKey = Union[TableKeyInt, TableKeyStr]


@dataclass
class ValNil:
    pass


@dataclass
class ValBool:
    value: bool


@dataclass
class ValNum:
    value: float


@dataclass
class ValStr:
    value: bytes


@dataclass
class ValTable:
    entries: Dict[TableKey, Val] = field(default_factory=dict)


@dataclass
class ValFunc:
    func: FuncDef


@dataclass
class ValBuiltin:
    builtin: BuiltinFn


Val = Union[ValNil, ValBool, ValNum, ValStr, ValTable, ValFunc, ValBuiltin]

NIL_VAL = ValNil()


def val_is_truthy(v: Val) -> bool:
    if isinstance(v, ValNil):
        return False
    if isinstance(v, ValBool) and not v.value:
        return False
    return True


def val_as_num(v: Val) -> float:
    if isinstance(v, ValNum):
        return v.value
    raise RuntimeError(f"Expected number, got {v!r}")


def val_as_i64(v: Val) -> int:
    return int(val_as_num(v))


def val_as_bytes(v: Val) -> bytes:
    if isinstance(v, ValStr):
        return v.value
    raise RuntimeError(f"Expected string, got {v!r}")


def val_to_key(v: Val) -> TableKey:
    if isinstance(v, ValNum):
        return TableKeyInt(int(v.value))
    if isinstance(v, ValStr):
        return TableKeyStr(v.value.decode("utf-8", errors="replace"))
    raise RuntimeError(f"Unsupported table key: {v!r}")


def val_lua_eq(a: Val, b: Val) -> bool:
    if isinstance(a, ValNil) and isinstance(b, ValNil):
        return True
    if isinstance(a, ValBool) and isinstance(b, ValBool):
        return a.value == b.value
    if isinstance(a, ValNum) and isinstance(b, ValNum):
        return a.value == b.value
    if isinstance(a, ValStr) and isinstance(b, ValStr):
        return a.value == b.value
    return False


# --- ConstVal & BootstrapInfo ---

@dataclass(frozen=True)
class ConstNil:
    pass


@dataclass(frozen=True)
class ConstBool:
    value: bool


@dataclass(frozen=True)
class ConstNum:
    value: float


@dataclass(frozen=True)
class ConstStr:
    value: str


ConstVal = Union[ConstNil, ConstBool, ConstNum, ConstStr]


@dataclass
class BootstrapInfo:
    env_table_name: str
    env_consts: Dict[int, ConstVal]
    inner_func: FuncDef


# --- Control Flow ---

class _FlowNormal:
    pass


class _FlowBreak:
    pass


class _FlowContinue:
    pass


@dataclass
class _FlowReturn:
    values: List[Val]


@dataclass
class _FlowBootstrapEntry:
    func: FuncDef


_Flow = Union[_FlowNormal, _FlowBreak, _FlowContinue, _FlowReturn, _FlowBootstrapEntry]
_FLOW_NORMAL = _FlowNormal()
_FLOW_BREAK = _FlowBreak()
_FLOW_CONTINUE = _FlowContinue()


def _table_len(entries: Dict[TableKey, Val]) -> int:
    n = 0
    while TableKeyInt(n + 1) in entries:
        n += 1
    return n


class MicroEval:
    def __init__(self, max_steps: int) -> None:
        globals_scope: Dict[str, Val] = {
            "string": ValBuiltin(BuiltinFn.STRING_LIB),
            "table": ValBuiltin(BuiltinFn.TABLE_LIB),
            "bit32": ValBuiltin(BuiltinFn.BIT32_LIB),
            "unpack": ValBuiltin(BuiltinFn.UNPACK),
            "getfenv": ValBuiltin(BuiltinFn.GETFENV),
        }
        self.scopes: List[Dict[str, Val]] = [globals_scope]
        self.steps: int = 0
        self.max_steps: int = max_steps
        self.bootstrap_mode: bool = False
        self.varargs: List[Val] = []

    def set_var(self, name: str, val: Val) -> None:
        for scope in reversed(self.scopes):
            if name in scope:
                scope[name] = val
                return
        if self.scopes:
            self.scopes[-1][name] = val

    def define_local(self, name: str, val: Val) -> None:
        if self.scopes:
            self.scopes[-1][name] = val

    def get_var(self, name: str) -> Val:
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        return NIL_VAL

    def _push_scope(self) -> None:
        self.scopes.append({})

    def _pop_scope(self) -> None:
        if len(self.scopes) > 1:
            self.scopes.pop()

    def _tick(self) -> None:
        self.steps += 1
        if self.steps > self.max_steps:
            raise RuntimeError(f"MicroEval step limit ({self.max_steps}) exceeded")

    @staticmethod
    def eval_bootstrap(stmts: List[Stmt]) -> Optional[BootstrapInfo]:
        if not any(isinstance(s, NumericForStmt) for s in stmts):
            return None
        ev = MicroEval(500_000)
        ev.bootstrap_mode = True
        ev._push_scope()
        flow: _Flow = _FLOW_NORMAL
        for stmt in stmts:
            flow = ev._exec_stmt(stmt)
            if not isinstance(flow, _FlowNormal):
                break
        if not isinstance(flow, _FlowBootstrapEntry):
            return None
        inner_func = flow.func

        local_scope = ev.scopes[-1]
        best_table: Optional[Tuple[str, Dict[TableKey, Val]]] = None
        for name, val in local_scope.items():
            if isinstance(val, ValTable):
                if best_table is None or len(val.entries) > len(best_table[1]):
                    best_table = (name, val.entries)
        if best_table is None:
            return None
        env_table_name, tbl = best_table

        env_consts: Dict[int, ConstVal] = {}
        for k, v in tbl.items():
            if isinstance(k, TableKeyInt):
                if isinstance(v, ValNil):
                    env_consts[k.value] = ConstNil()
                elif isinstance(v, ValBool):
                    env_consts[k.value] = ConstBool(v.value)
                elif isinstance(v, ValNum):
                    env_consts[k.value] = ConstNum(v.value)
                elif isinstance(v, ValStr):
                    env_consts[k.value] = ConstStr(v.value.decode("utf-8", errors="replace"))

        return BootstrapInfo(
            env_table_name=env_table_name,
            env_consts=env_consts,
            inner_func=inner_func,
        )

    @staticmethod
    def eval_decryptor(
        func: FuncDef,
        env_table_name: str,
        char_keys: List[int],
        bytes_arg: List[int],
        params_arg: List[int],
        seed_arg: int,
    ) -> str:
        ev = MicroEval(5_000_000)
        env_tbl: Dict[TableKey, Val] = {}
        for ck in char_keys:
            env_tbl[TableKeyInt(ck)] = ValBuiltin(BuiltinFn.STRING_CHAR)
        ev.define_local(env_table_name, ValTable(env_tbl))

        arr1: Dict[TableKey, Val] = {TableKeyInt(i + 1): ValNum(float(b)) for i, b in enumerate(bytes_arg)}
        arr2: Dict[TableKey, Val] = {TableKeyInt(i + 1): ValNum(float(p)) for i, p in enumerate(params_arg)}
        args: List[Val] = [ValTable(arr1), ValTable(arr2), ValNum(float(seed_arg))]
        ret = ev._call_func(func, args)
        val = ret[0] if ret else NIL_VAL
        if isinstance(val, ValStr):
            try:
                return val.value.decode("utf-8")
            except UnicodeDecodeError:
                return val.value.decode("latin-1")
        raise RuntimeError(f"Decryptor did not return string, got {val!r}")

    def _call_func(self, func: FuncDef, args: List[Val]) -> List[Val]:
        self._push_scope()
        for idx, pname in enumerate(func.params):
            v = args[idx] if idx < len(args) else NIL_VAL
            self.define_local(pname, v)
        saved_varargs = self.varargs
        if func.has_vararg and len(args) > len(func.params):
            self.varargs = list(args[len(func.params) :])
        else:
            self.varargs = []
        flow = self._exec_block(func.body)
        self.varargs = saved_varargs
        self._pop_scope()
        if isinstance(flow, _FlowReturn):
            return flow.values
        return []

    def _exec_block(self, stmts: List[Stmt]) -> _Flow:
        self._push_scope()
        for stmt in stmts:
            flow = self._exec_stmt(stmt)
            if not isinstance(flow, _FlowNormal):
                self._pop_scope()
                return flow
        self._pop_scope()
        return _FLOW_NORMAL

    def _exec_stmt(self, stmt: Stmt) -> _Flow:
        self._tick()
        if isinstance(stmt, LocalAssignStmt):
            evaled = self._eval_expr_list(stmt.values)
            for i, p in enumerate(stmt.names):
                v = evaled[i] if i < len(evaled) else NIL_VAL
                self.define_local(p.name, v)
            return _FLOW_NORMAL
        if isinstance(stmt, AssignStmt):
            evaled = self._eval_expr_list(stmt.values)
            for i, target in enumerate(stmt.targets):
                v = evaled[i] if i < len(evaled) else NIL_VAL
                self._assign_target(target, v)
            return _FLOW_NORMAL
        if isinstance(stmt, DoStmt):
            return self._exec_block(stmt.body)
        if isinstance(stmt, IfStmt):
            if val_is_truthy(self._eval_expr(stmt.cond)):
                return self._exec_block(stmt.then_body)
            for br in stmt.elseifs:
                if val_is_truthy(self._eval_expr(br.cond)):
                    return self._exec_block(br.body)
            if stmt.else_body is not None:
                return self._exec_block(stmt.else_body)
            return _FLOW_NORMAL
        if isinstance(stmt, NumericForStmt):
            cur = val_as_num(self._eval_expr(stmt.start))
            limit = val_as_num(self._eval_expr(stmt.end))
            st = val_as_num(self._eval_expr(stmt.step)) if stmt.step is not None else 1.0
            if st == 0.0:
                raise RuntimeError("Numeric for loop step is 0")
            while True:
                self._tick()
                if (st > 0.0 and cur > limit) or (st < 0.0 and cur < limit):
                    break
                self._push_scope()
                self.define_local(stmt.var.name, ValNum(cur))
                flow = self._exec_block(stmt.body)
                self._pop_scope()
                if isinstance(flow, (_FlowNormal, _FlowContinue)):
                    pass
                elif isinstance(flow, _FlowBreak):
                    break
                elif isinstance(flow, (_FlowReturn, _FlowBootstrapEntry)):
                    return flow
                cur += st
            return _FLOW_NORMAL
        if isinstance(stmt, WhileStmt):
            while val_is_truthy(self._eval_expr(stmt.cond)):
                self._tick()
                flow = self._exec_block(stmt.body)
                if isinstance(flow, (_FlowNormal, _FlowContinue)):
                    pass
                elif isinstance(flow, _FlowBreak):
                    break
                elif isinstance(flow, (_FlowReturn, _FlowBootstrapEntry)):
                    return flow
            return _FLOW_NORMAL
        if isinstance(stmt, RepeatStmt):
            while True:
                self._tick()
                self._push_scope()
                stop = False
                for s in stmt.body:
                    flow = self._exec_stmt(s)
                    if isinstance(flow, _FlowNormal):
                        pass
                    elif isinstance(flow, _FlowContinue):
                        break
                    elif isinstance(flow, _FlowBreak):
                        stop = True
                        break
                    elif isinstance(flow, (_FlowReturn, _FlowBootstrapEntry)):
                        self._pop_scope()
                        return flow
                if not stop:
                    if val_is_truthy(self._eval_expr(stmt.cond)):
                        stop = True
                self._pop_scope()
                if stop:
                    break
            return _FLOW_NORMAL
        if isinstance(stmt, ReturnStmt):
            if self.bootstrap_mode and len(stmt.values) == 1 and isinstance(stmt.values[0], CallExpr):
                fval = self._eval_expr(stmt.values[0].callee)
                if isinstance(fval, ValFunc):
                    return _FlowBootstrapEntry(fval.func)
            evaled = self._eval_expr_list(stmt.values)
            return _FlowReturn(evaled)
        if isinstance(stmt, BreakStmt):
            return _FLOW_BREAK
        if isinstance(stmt, ContinueStmt):
            return _FLOW_CONTINUE
        if isinstance(stmt, ExprStmt):
            self._eval_expr(stmt.expr)
            return _FLOW_NORMAL
        raise RuntimeError(f"Unsupported stmt in MicroEval: {stmt!r}")

    def _assign_target(self, target: Expr, val: Val) -> None:
        if isinstance(target, IdentExpr):
            self.set_var(target.name, val)
            return
        if isinstance(target, IndexExpr):
            key = val_to_key(self._eval_expr(target.index))
            self._mutate_table(target.target, key, val)
            return
        if isinstance(target, FieldExpr):
            self._mutate_table(target.target, TableKeyStr(target.field), val)
            return
        raise RuntimeError(f"Unsupported assignment target in MicroEval: {target!r}")

    def _mutate_table(self, table_expr: Expr, key: TableKey, val: Val) -> None:
        if isinstance(table_expr, IdentExpr):
            for scope in reversed(self.scopes):
                existing = scope.get(table_expr.name)
                if isinstance(existing, ValTable):
                    if isinstance(val, ValNil):
                        existing.entries.pop(key, None)
                    else:
                        existing.entries[key] = val
                    return
            raise RuntimeError(f"Table '{table_expr.name}' not found for mutation")
        raise RuntimeError("Nested table mutation unsupported in MicroEval")

    def _eval_expr_list(self, exprs: List[Expr]) -> List[Val]:
        out: List[Val] = []
        last_idx = len(exprs) - 1
        for i, e in enumerate(exprs):
            if i == last_idx:
                if isinstance(e, VarArgExpr):
                    out.extend(self.varargs)
                elif isinstance(e, CallExpr):
                    out.extend(self._eval_call_multi(e.callee, e.args))
                else:
                    out.append(self._eval_expr(e))
            else:
                out.append(self._eval_expr(e))
        return out

    def _eval_call_multi(self, callee: Expr, args: List[Expr]) -> List[Val]:
        fval = self._eval_expr(callee)
        arg_vals = self._eval_expr_list(args)
        if isinstance(fval, ValBuiltin):
            b = fval.builtin
            if b == BuiltinFn.STRING_CHAR:
                bs = bytearray()
                for a in arg_vals:
                    n = int(math.floor(val_as_num(a)))
                    bs.append(n % 256)
                return [ValStr(bytes(bs))]
            if b == BuiltinFn.UNPACK:
                if not arg_vals or not isinstance(arg_vals[0], ValTable):
                    raise RuntimeError("unpack expects table")
                tbl = arg_vals[0].entries
                start = val_as_i64(arg_vals[1]) if len(arg_vals) > 1 and isinstance(arg_vals[1], ValNum) else 1
                end = (
                    val_as_i64(arg_vals[2])
                    if len(arg_vals) > 2 and isinstance(arg_vals[2], ValNum)
                    else _table_len(tbl)
                )
                return [tbl.get(TableKeyInt(idx), NIL_VAL) for idx in range(start, end + 1)]
            if b == BuiltinFn.TABLE_CONCAT:
                if not arg_vals or not isinstance(arg_vals[0], ValTable):
                    raise RuntimeError("table.concat expects table")
                tbl = arg_vals[0].entries
                sep = arg_vals[1].value if len(arg_vals) > 1 and isinstance(arg_vals[1], ValStr) else b""
                length = _table_len(tbl)
                parts: List[bytes] = []
                for idx in range(1, length + 1):
                    v = tbl.get(TableKeyInt(idx))
                    if isinstance(v, ValStr):
                        parts.append(v.value)
                    else:
                        parts.append(b"")
                return [ValStr(sep.join(parts))]
            if b == BuiltinFn.TABLE_CREATE:
                entries: Dict[TableKey, Val] = {}
                if len(arg_vals) > 1 and not isinstance(arg_vals[1], ValNil) and isinstance(arg_vals[0], ValNum):
                    cnt = max(0, val_as_i64(arg_vals[0]))
                    init = arg_vals[1]
                    for idx in range(1, cnt + 1):
                        entries[TableKeyInt(idx)] = init
                return [ValTable(entries)]
            if b == BuiltinFn.BIT32_BXOR:
                acc = 0
                for v in arg_vals:
                    acc ^= int(val_as_num(v)) & 0xFFFFFFFF
                return [ValNum(float(acc & 0xFFFFFFFF))]
        if isinstance(fval, ValFunc):
            return self._call_func(fval.func, arg_vals)
        raise RuntimeError(f"Cannot call {fval!r} in MicroEval")

    def _eval_expr(self, expr: Expr) -> Val:
        self._tick()
        if isinstance(expr, NilExpr):
            return NIL_VAL
        if isinstance(expr, BoolExpr):
            return ValBool(expr.value)
        if isinstance(expr, NumberExpr):
            return ValNum(expr.value)
        if isinstance(expr, StringExpr):
            return ValStr(expr.value.encode("utf-8"))
        if isinstance(expr, IdentExpr):
            return self.get_var(expr.name)
        if isinstance(expr, ParenExpr):
            return self._eval_expr(expr.expr)
        if isinstance(expr, TableExpr):
            entries: Dict[TableKey, Val] = {}
            arr_idx = 1
            for f in expr.fields:
                if isinstance(f, ArrayField):
                    entries[TableKeyInt(arr_idx)] = self._eval_expr(f.value)
                    arr_idx += 1
                elif isinstance(f, NamedField):
                    entries[TableKeyStr(f.key)] = self._eval_expr(f.value)
                elif isinstance(f, ComputedField):
                    k = val_to_key(self._eval_expr(f.key))
                    entries[k] = self._eval_expr(f.value)
            return ValTable(entries)
        if isinstance(expr, FunctionExpr):
            return ValFunc(
                FuncDef(
                    params=[p.name for p in expr.params],
                    has_vararg=expr.has_vararg,
                    body=list(expr.body),
                )
            )
        if isinstance(expr, UnaryExpr):
            v = self._eval_expr(expr.expr)
            if expr.op == "not":
                return ValBool(not val_is_truthy(v))
            if expr.op == "-":
                return ValNum(-val_as_num(v))
            if expr.op == "#":
                if isinstance(v, ValStr):
                    return ValNum(float(len(v.value)))
                if isinstance(v, ValTable):
                    return ValNum(float(_table_len(v.entries)))
                raise RuntimeError(f"Unsupported # operand: {v!r}")
            raise RuntimeError(f"Unsupported unary op: {expr.op}")
        if isinstance(expr, BinaryExpr):
            op = expr.op
            if op == "and":
                l = self._eval_expr(expr.left)
                return l if not val_is_truthy(l) else self._eval_expr(expr.right)
            if op == "or":
                l = self._eval_expr(expr.left)
                return l if val_is_truthy(l) else self._eval_expr(expr.right)
            l = self._eval_expr(expr.left)
            r = self._eval_expr(expr.right)
            if op == "+":
                return ValNum(val_as_num(l) + val_as_num(r))
            if op == "-":
                return ValNum(val_as_num(l) - val_as_num(r))
            if op == "*":
                return ValNum(val_as_num(l) * val_as_num(r))
            if op == "/":
                return ValNum(val_as_num(l) / val_as_num(r))
            if op == "//":
                return ValNum(math.floor(val_as_num(l) / val_as_num(r)))
            if op == "%":
                a = val_as_num(l)
                b = val_as_num(r)
                return ValNum(a - math.floor(a / b) * b)
            if op == "^":
                return ValNum(math.pow(val_as_num(l), val_as_num(r)))
            if op == "..":
                return ValStr(val_as_bytes(l) + val_as_bytes(r))
            if op == "==":
                return ValBool(val_lua_eq(l, r))
            if op == "~=":
                return ValBool(not val_lua_eq(l, r))
            if op == "<":
                return ValBool(val_as_num(l) < val_as_num(r))
            if op == "<=":
                return ValBool(val_as_num(l) <= val_as_num(r))
            if op == ">":
                return ValBool(val_as_num(l) > val_as_num(r))
            if op == ">=":
                return ValBool(val_as_num(l) >= val_as_num(r))
            raise RuntimeError(f"Unsupported binary op: {op}")
        if isinstance(expr, IfExpr):
            if val_is_truthy(self._eval_expr(expr.cond)):
                return self._eval_expr(expr.then_expr)
            for c, e in expr.elseifs:
                if val_is_truthy(self._eval_expr(c)):
                    return self._eval_expr(e)
            return self._eval_expr(expr.else_expr)
        if isinstance(expr, IndexExpr):
            tv = self._eval_expr(expr.target)
            kv = self._eval_expr(expr.index)
            if isinstance(tv, ValTable):
                return tv.entries.get(val_to_key(kv), NIL_VAL)
            raise RuntimeError(f"Cannot index {tv!r}")
        if isinstance(expr, FieldExpr):
            tv = self._eval_expr(expr.target)
            if isinstance(tv, ValBuiltin):
                if tv.builtin == BuiltinFn.STRING_LIB and expr.field == "char":
                    return ValBuiltin(BuiltinFn.STRING_CHAR)
                if tv.builtin == BuiltinFn.TABLE_LIB and expr.field == "concat":
                    return ValBuiltin(BuiltinFn.TABLE_CONCAT)
                if tv.builtin == BuiltinFn.TABLE_LIB and expr.field == "create":
                    return ValBuiltin(BuiltinFn.TABLE_CREATE)
                if tv.builtin == BuiltinFn.BIT32_LIB and expr.field == "bxor":
                    return ValBuiltin(BuiltinFn.BIT32_BXOR)
            if isinstance(tv, ValTable):
                return tv.entries.get(TableKeyStr(expr.field), NIL_VAL)
            raise RuntimeError(f"Cannot access field .{expr.field} on {tv!r}")
        if isinstance(expr, CallExpr):
            res = self._eval_call_multi(expr.callee, expr.args)
            return res[0] if res else NIL_VAL
        raise RuntimeError(f"Unsupported expr in MicroEval: {expr!r}")
