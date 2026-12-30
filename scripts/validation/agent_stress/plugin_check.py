"""Independently score a small numeric language without loading generated plugins.

Only this interpreter's numeric primitives run. Generated modules are never imported,
compiled to bytecode or passed to Python execution helpers. The entry check is a
static wiring check only, not a certification of arbitrary plugin code.
"""
from __future__ import annotations

import ast
import copy
import io
import math
import operator
import time
import tokenize
import warnings

import numpy as np


_LIMIT = 65536
_TYPES = {"int": int, "float": float, "bool": bool, "tuple": tuple, "list": list, "str": str, "bytes": bytes}
_ERRORS = {
    "TypeError": TypeError, "ValueError": ValueError, "IndexError": IndexError, "KeyError": KeyError,
    "ArithmeticError": ArithmeticError, "ZeroDivisionError": ZeroDivisionError, "OverflowError": OverflowError,
}
_NUMERIC_ERRORS = tuple(_ERRORS.values())
_REDUCE = {
    "mean": np.mean, "nanmean": np.nanmean, "sum": np.sum, "nansum": np.nansum,
    "min": np.min, "max": np.max, "nanmin": np.nanmin, "nanmax": np.nanmax,
    "argmin": np.argmin, "argmax": np.argmax, "nanargmin": np.nanargmin,
    "nanargmax": np.nanargmax, "std": np.std, "nanstd": np.nanstd, "any": np.any,
    "all": np.all, "median": np.median, "nanmedian": np.nanmedian,
}
_VECTOR = {
    "isfinite": np.isfinite, "isnan": np.isnan, "isinf": np.isinf,
    "abs": np.abs, "sqrt": np.sqrt, "square": np.square, "log": np.log,
}
_MATH = {
    "isfinite": math.isfinite, "isnan": math.isnan, "isinf": math.isinf,
    "sqrt": math.sqrt, "log": math.log, "exp": math.exp, "fabs": math.fabs,
    "floor": math.floor, "ceil": math.ceil,
}
_DTYPES = {"float": float, "int": int, "bool": bool, "float64": np.float64, "float32": np.float32}
_BUILTINS = {
    "range", "len", "enumerate", "zip", "sum", "min", "max", "abs", "float",
    "int", "round", "all", "any", "bool", "list", "tuple", "sorted", "reversed", "isinstance", "hasattr",
}
_NUMPY = set(_VECTOR) | set(_REDUCE) | {"array", "asarray", "where", "maximum", "minimum"}
_METHODS = {"append", "sort", "tolist", "item", "ravel", "flatten", "astype"} | {
    "sum", "mean", "min", "max", "argmin", "argmax", "any", "all", "std",
}
_ATTRIBUTES = {"shape", "ndim", "size", "nan", "inf", "pi", "float64", "float32"}
_OPERATORS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
    ast.BitAnd: operator.and_, ast.BitOr: operator.or_, ast.Gt: operator.gt, ast.Lt: operator.lt,
    ast.GtE: operator.ge, ast.LtE: operator.le, ast.Eq: operator.eq, ast.NotEq: operator.ne,
}
_SYNTAX = {
    ast.Module, ast.Import, ast.ImportFrom, ast.alias, ast.FunctionDef, ast.arguments, ast.arg, ast.Try, ast.ExceptHandler,
    ast.Assign, ast.AugAssign, ast.If, ast.For, ast.Break, ast.Continue, ast.Pass, ast.Return,
    ast.Expr, ast.Name, ast.Constant, ast.Load, ast.Store, ast.Tuple, ast.List, ast.Subscript,
    ast.Slice, ast.IfExp, ast.Compare, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Attribute,
    ast.And, ast.Or, ast.Not, ast.USub, ast.UAdd, ast.Invert, ast.Is, ast.IsNot, ast.Call,
    ast.keyword, ast.ListComp, ast.GeneratorExp, ast.comprehension, ast.In, ast.NotIn, *_OPERATORS,
}


class _Reject(ValueError):
    pass


def _require(condition, message="unsupported expression"):
    if not condition:
        raise _Reject(message)


def _parse(source: str) -> ast.Module:
    # Bound token count before invoking the parser, including long chains of unary operations.
    _require(type(source) is str and 0 < len(source) <= 24000, "source length")
    for i, _ in enumerate(tokenize.generate_tokens(io.StringIO(source).readline)):
        _require(i < 2400, "token budget")
    tree = ast.parse(source)
    stack = [(tree, 0)]
    while stack:
        node, depth = stack.pop()
        _require(depth <= 52, "nesting depth")
        stack.extend((child, depth + 1) for child in ast.iter_child_nodes(node))
    return tree


def _doc(node):
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and type(node.value.value) is str


def _scalar(value):
    if isinstance(value, np.generic):
        value = value.item()
    if value is None:
        raise TypeError("missing point")
    _require(type(value) in (int, float, bool), "numeric scalar required")
    if type(value) is int:
        _require(value.bit_length() <= 64, "integer overflow")
    return value


def _constant(node):
    if isinstance(node, ast.Constant):
        return None if node.value is None else _scalar(node.value)
    if isinstance(node, (ast.Tuple, ast.List)):
        values = [_constant(child) for child in node.elts]
        return tuple(values) if isinstance(node, ast.Tuple) else values
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = _scalar(_constant(node.operand))
        return -value if isinstance(node.op, ast.USub) else +value
    raise _Reject("expected numeric constants")


def _exception_types(handler):
    _require(handler.name is None, "exception objects not allowed")
    if handler.type is None:
        return _NUMERIC_ERRORS
    names = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    types = []
    for n in names:
        _require(isinstance(n, ast.Name) and (n.id == "Exception" or n.id in _ERRORS), "exception type")
        types.extend(_NUMERIC_ERRORS if n.id == "Exception" else [_ERRORS[n.id]])
    return tuple(types)


def _integer(value):
    _require(type(value) is int, "integer required")
    return value


def _ordered(value):
    if type(value) in (tuple, list):
        _require(len(value) <= 12, "tuple length")
        for item in value:
            _scalar(item)
        return value
    return _scalar(value)


def _sequence(value):
    _require(type(value) in (tuple, list, range, np.ndarray), "sequence required")
    _require(len(value) <= _LIMIT, "sequence length")
    return value


def _target(node):
    if isinstance(node, ast.Name):
        return
    _require(isinstance(node, (ast.Tuple, ast.List)), "only local names may be assigned")
    for item in node.elts:
        _target(item)


def _bind(target, value, env):
    if isinstance(target, ast.Name):
        env[target.id] = value
    else:
        seq = _sequence(value)
        _require(len(target.elts) == len(seq), "unpack length")
        for item, val in zip(target.elts, seq):
            _bind(item, val, env)


class _Program:
    def __init__(self, source):
        tree = _parse(source)
        self.modules = {}
        self.imports = {}
        self.functions = {}
        self.parents = {}
        self.constants = {}
        for node in tree.body:
            if _doc(node):
                continue
            if isinstance(node, ast.Import):
                for spec in node.names:
                    _require(spec.name in ("math", "numpy"), "import not allowed")
                    self.modules[spec.asname or spec.name] = spec.name
            elif isinstance(node, ast.ImportFrom):
                _require(not node.level and node.module in ("math", "numpy"), "import not allowed")
                for spec in node.names:
                    _require(spec.name in (_MATH if node.module == "math" else _NUMPY), "import not allowed")
                    self.imports[spec.asname or spec.name] = (node.module, spec.name)
            elif isinstance(node, ast.FunctionDef):
                for func in (node, *(f for f in node.body if isinstance(f, ast.FunctionDef))):
                    args = func.args
                    _require(not (func.decorator_list or args.defaults or args.kwonlyargs or args.vararg
                                  or args.kwarg or args.posonlyargs or func.name in self.functions), "function signature")
                    self.functions[func.name] = func
                    if func is not node:
                        self.parents[func.name] = node.name
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                self.constants[node.targets[0].id] = _constant(node.value)
            else:
                raise _Reject("only numeric constants, imports and functions at module level")
        analyze = self.functions.get("analyze")
        _require(analyze in tree.body and [arg.arg for arg in analyze.args.args] == ["data"], "expected def analyze(data)")
        calls = set(self.functions) | set(self.imports) | _BUILTINS
        occupied = calls | set(self.modules)
        _require(not (set(self.functions) & (_BUILTINS | set(self.imports) | set(self.modules))), "name collision")
        # Check even uncalled helpers and dead branches. No function, module or class is a runtime value.
        for node in ast.walk(tree):
            _require(type(node) in _SYNTAX, f"unsupported {type(node).__name__} at line {getattr(node, 'lineno', 0)}")
            if isinstance(node, ast.FunctionDef):
                _require(self.functions.get(node.name) is node, "nested function depth")
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                _require(node in tree.body, "nested definition or import")
            elif isinstance(node, ast.Name):
                _require(not node.id.startswith("__"), "private name")
                if isinstance(node.ctx, ast.Store):
                    _require(node.id not in occupied, "cannot rebind a function or module")
            elif isinstance(node, ast.arg):
                _require(node.arg not in occupied and not node.arg.startswith("__"), "invalid parameter")
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if not isinstance(target, ast.Subscript):
                        _target(target)
            elif isinstance(node, ast.Try):
                _require(not node.finalbody, "finally not supported")
                for handler in node.handlers:
                    _exception_types(handler)
            elif isinstance(node, ast.AugAssign):
                _require(isinstance(node.target, ast.Name), "invalid augmented assignment")
            elif isinstance(node, (ast.For, ast.comprehension)):
                _target(node.target)
                _require(not getattr(node, "is_async", False))
            elif isinstance(node, ast.Attribute):
                _require(node.attr in _ATTRIBUTES | _METHODS | _NUMPY | set(_MATH), "attribute not allowed")
            elif isinstance(node, ast.Call):
                f = node.func
                _require(len(node.args) <= 12 and all(k.arg for k in node.keywords), "invalid arguments")
                if isinstance(f, ast.Name):
                    _require(f.id in calls, f"call not allowed at line {node.lineno}")
                    if f.id == "hasattr":
                        _require(len(node.args) == 2 and not node.keywords
                                 and isinstance(node.args[1], ast.Constant)
                                 and node.args[1].value == "tolist", "only array capability checks")
                    if f.id == "sorted":
                        for kw in node.keywords:
                            if kw.arg == "key":
                                _require(isinstance(kw.value, ast.Name) and kw.value.id in self.functions
                                         and len(self.functions[kw.value.id].args.args) == 1,
                                         "sort key must be a declared one-argument function")
                elif isinstance(f, ast.Attribute):
                    library = self.modules.get(f.value.id) if isinstance(f.value, ast.Name) else None
                    permitted = _NUMPY if library == "numpy" else _MATH if library == "math" else _METHODS
                    _require(f.attr in permitted, "method not allowed")
                else:
                    raise _Reject("dynamic call")
            elif isinstance(node, ast.Constant):
                if type(node.value) is not str and node.value is not None and node.value is not Ellipsis:
                    _scalar(node.value)


class _Return(Exception):
    pass


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


class _Interpreter:
    def __init__(self, program):
        self.program = program
        self.stack = {}
        self.remaining = 2_000_000
        self.deadline = time.monotonic() + 4.0
        self.readonly = set()

    def protect(self, value):
        if type(value) in (tuple, list):
            self.readonly.add(id(value))
            for item in value:
                self.protect(item)

    def mutable(self, value):
        _require(type(value) is list and id(value) not in self.readonly, "only local lists are mutable")

    def charge(self, amount=1):
        self.remaining -= amount
        _require(self.remaining >= 0 and time.monotonic() < self.deadline, "operation budget")

    def measure(self, value, depth=0, forbidden=None):
        """Bound expanded containers before copies, including aliases to shared sublists."""
        self.charge()
        _require(depth < 12, "container depth")
        if type(value) in (list, tuple):
            _require(value is not forbidden and len(value) <= _LIMIT, "cyclic or oversized list")
            size = 1
            for child in value:
                size += self.measure(child, depth + 1, forbidden)
                _require(size <= _LIMIT * 2, "container size")
            return size
        if type(value) in (np.ndarray, range):
            size = value.size if type(value) is np.ndarray else len(value)
            self.charge(size)
            return size
        if value is not None:
            _scalar(value)
        return 1

    def checked(self, value):
        if type(value) is np.ndarray:
            _require(value.dtype.kind in "biuf" and value.ndim <= 5 and value.size <= _LIMIT, "array shape or dtype")
            self.charge(value.size)
            return value
        return _scalar(value)

    def numeric_array(self, value, dtype=None):
        self.measure(value)
        result = np.asarray(value, dtype=dtype)
        return self.checked(result)

    def broadcast(self, *values):
        shapes = []
        for val in values:
            if type(val) is np.ndarray:
                shapes.append(val.shape)
            else:
                _scalar(val)
        shape = np.broadcast_shapes(*shapes)
        _require(len(shape) <= 5 and math.prod(max(1, n) for n in shape) <= _LIMIT, "broadcast size")
        self.charge(math.prod(shape))

    def binary(self, op, left, right):
        if isinstance(op, (ast.In, ast.NotIn)):
            _require(left is None, "only None membership checks")
            self.charge(len(_sequence(right)))
            return any(x is None for x in right) == isinstance(op, ast.In)
        if isinstance(op, ast.Mult) and type(left) is list:
            count = max(0, _integer(right))
            _require(count <= _LIMIT and count * len(left) <= _LIMIT, "list size")
            self.charge(len(left) * count)
            _require(all(x is None or type(x) in (int, float, bool) for x in left))
            return left * count
        if type(left) is tuple and type(right) is tuple and isinstance(op, ast.cmpop):
            _require(type(op) in _OPERATORS)
            return _OPERATORS[type(op)](_ordered(left), _ordered(right))
        if isinstance(op, (ast.Is, ast.IsNot)):
            _require(right is None or left is None or type(right) is bool or type(left) is bool,
                     "only None and boolean identity checks")
            return (left is right) == isinstance(op, ast.Is)
        if isinstance(op, (ast.Eq, ast.NotEq)) and (left is None or right is None):
            return (left is right) == isinstance(op, ast.Eq)
        self.broadcast(left, right)
        if isinstance(op, ast.Pow):
            _require(abs(_scalar(right)) <= 8, "exponent limit")
        return self.checked(_OPERATORS[type(op)](left, right))

    def function(self, name, args):
        node = self.program.functions[name]
        _require(name not in self.stack and len(self.stack) < 8, "recursion")
        _require(len(node.args.args) == len(args), "argument count")
        parent = self.program.parents.get(name)
        _require(not parent or parent in self.stack, "function scope")
        env = dict(self.stack[parent] if parent else self.program.constants)
        env.update({p.arg: v for p, v in zip(node.args.args, args)})
        self.stack[name] = env
        try:
            self.block(node.body, env)
        except _Return as returned:
            return returned.args[0]
        finally:
            self.stack.pop(name)
        return None

    def block(self, body, env):
        for node in body:
            self.charge()
            if _doc(node) or isinstance(node, (ast.Pass, ast.FunctionDef)):
                continue
            if isinstance(node, ast.Return):
                raise _Return(self.expr(node.value, env))
            if isinstance(node, ast.Assign):
                value = self.expr(node.value, env)
                for target in node.targets:
                    if isinstance(target, ast.Subscript):
                        receiver = self.expr(target.value, env)
                        self.mutable(receiver)
                        key = _integer(self.expr(target.slice, env))
                        self.measure(value, forbidden=receiver)
                        receiver[key] = value
                    else:
                        _bind(target, value, env)
            elif isinstance(node, ast.AugAssign):
                env[node.target.id] = self.binary(node.op, env[node.target.id], self.expr(node.value, env))
            elif isinstance(node, ast.Expr):
                self.expr(node.value, env)
            elif isinstance(node, ast.If):
                self.block(node.body if self.expr(node.test, env) else node.orelse, env)
            elif isinstance(node, ast.Try):
                try:
                    self.block(node.body, env)
                except _Reject:
                    raise  # Budgets and unsupported syntax are never catchable by a submitted program.
                except _NUMERIC_ERRORS as error:
                    for handler in node.handlers:
                        if isinstance(error, _exception_types(handler)):
                            self.block(handler.body, env)
                            break
                    else:
                        raise
                else:
                    self.block(node.orelse, env)
            elif isinstance(node, ast.For):
                for item in _sequence(self.expr(node.iter, env)):
                    self.charge()
                    _bind(node.target, item, env)
                    try:
                        self.block(node.body, env)
                    except _Break:
                        break
                    except _Continue:
                        continue
                else:
                    self.block(node.orelse, env)
            elif isinstance(node, ast.Break):
                raise _Break()
            elif isinstance(node, ast.Continue):
                raise _Continue()
            else:
                raise _Reject("unsupported statement")

    def comprehension(self, node, env):
        output = []

        def generate(index):
            if index == len(node.generators):
                _require(len(output) < _LIMIT, "comprehension size")
                output.append(self.expr(node.elt, env))
                return
            gen = node.generators[index]
            for item in _sequence(self.expr(gen.iter, env)):
                self.charge()
                _bind(gen.target, item, env)
                if all(self.expr(test, env) for test in gen.ifs):
                    generate(index + 1)

        generate(0)
        return output

    def expr(self, node, env):
        self.charge()
        if node is None:
            return None
        get = lambda part: self.expr(part, env)
        if isinstance(node, ast.Name):
            _require(node.id in env, f"unknown local at line {node.lineno}")
            return env[node.id]
        if isinstance(node, ast.Constant):
            _require(type(node.value) is not str or node.value in ("nan", "inf", "-inf"), "string literal")
            return node.value
        if isinstance(node, (ast.List, ast.Tuple)):
            values = [get(part) for part in node.elts]
            return tuple(values) if isinstance(node, ast.Tuple) else values
        if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
            return self.comprehension(node, dict(env))
        if isinstance(node, ast.IfExp):
            return get(node.body) if get(node.test) else get(node.orelse)
        if isinstance(node, ast.BinOp):
            return self.binary(node.op, get(node.left), get(node.right))
        if isinstance(node, ast.UnaryOp):
            value = get(node.operand)
            if isinstance(node.op, ast.Not):
                return not value
            self.broadcast(value)
            return self.checked({ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Invert: operator.invert}[type(node.op)](value))
        if isinstance(node, ast.BoolOp):
            for part in node.values:
                result = get(part)
                if isinstance(node.op, ast.Or) == bool(result):
                    break
            return result
        if isinstance(node, ast.Compare):
            left = get(node.left)
            for i, (op, part) in enumerate(zip(node.ops, node.comparators)):
                right = get(part)
                outcome = self.binary(op, left, right)
                if i + 1 < len(node.ops) and not outcome:
                    return False
                left = right
            return outcome
        if isinstance(node, ast.Slice):
            parts = [get(n) for n in [node.lower, node.upper, node.step]]
            _require(all(v is None or type(v) is int for v in parts))
            return slice(*parts)
        if isinstance(node, ast.Subscript):
            seq, key = _sequence(get(node.value)), get(node.slice)
            if type(seq) is np.ndarray and type(key) is np.ndarray:
                _require(key.dtype.kind == "b" and key.ndim > 0, "only boolean masks")
            else:
                keys = key if type(key) is tuple else (key,)
                _require(all(type(k) in (int, slice) or k is Ellipsis or k is None for k in keys), "index")
            value = seq[key]
            if type(value) in (tuple, list, range):
                self.charge(len(value))
            elif isinstance(value, (np.ndarray, np.generic)):
                value = self.checked(value)
            return value
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in self.program.modules:
                return {"nan": math.nan, "inf": math.inf, "pi": math.pi}[node.attr]
            arr = get(node.value)
            _require(type(arr) is np.ndarray)
            return {"shape": arr.shape, "ndim": arr.ndim, "size": arr.size}[node.attr]
        if isinstance(node, ast.Call):
            return self.call(node, env)
        raise _Reject("unsupported expression")

    def dtype(self, node):
        if isinstance(node, ast.Name) and node.id in ("float", "int", "bool"):
            return _DTYPES[node.id]
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and self.program.modules.get(node.value.id) == "numpy" and node.attr in ("float32", "float64")):
            return _DTYPES[node.attr]
        raise _Reject("dtype not allowed")

    def call(self, node, env):
        f = node.func
        receiver = None
        if isinstance(f, ast.Name):
            module, name = self.program.imports.get(f.id, (None, f.id))
        else:
            name = f.attr
            module = self.program.modules.get(f.value.id) if isinstance(f.value, ast.Name) else None
            if not module:
                module = "method"
                receiver = self.expr(f.value, env)

        args = list(node.args)
        options = {kw.arg: kw.value for kw in node.keywords}
        _require(len(options) == len(node.keywords), "duplicate keyword")
        if name == "hasattr":
            # This is a fixed predicate over supported array values. Never
            # perform dynamic attribute lookup or execute generated Python.
            return isinstance(self.expr(args[0], env), np.ndarray)
        if name == "isinstance":
            _require(len(args) == 2 and not options)
            types = args[1].elts if isinstance(args[1], ast.Tuple) else [args[1]]
            _require(all(isinstance(n, ast.Name) and n.id in _TYPES for n in types), "type check")
            return isinstance(self.expr(args[0], env), tuple(_TYPES[n.id] for n in types))
        if name in ("array", "asarray", "astype"):
            count = 0 if name == "astype" else 1
            dtype = options.pop("dtype", None)
            if len(args) == count + 1:
                _require(dtype is None)
                dtype = args.pop()
            _require(not options and len(args) == count)
            if name == "astype":
                _require(type(receiver) is np.ndarray and dtype is not None)
            base = receiver if count == 0 else self.expr(args[0], env)
            return self.numeric_array(base, self.dtype(dtype) if dtype is not None else None)

        values = [self.expr(arg, env) for arg in args]
        if module is None and name == "sorted" and options.keys() == {"key"}:
            # A key is only an identifier into the verified AST. Python never receives
            # a submitted callback. Compute the keys under the same recursion and work limits.
            _require(len(values) == 1)
            sequence = _sequence(values[0])
            self.charge(len(sequence) * 3)
            items = list(sequence)
            keys = [_ordered(self.function(options["key"].id, [item])) for item in items]
            return [value for _, value in sorted(zip(keys, items), key=operator.itemgetter(0))]
        if module == "method":
            if name == "sort":
                self.mutable(receiver)
                _require(not values and not options)
                self.charge(len(receiver))
                receiver[:] = sorted(_ordered(x) for x in receiver)
                return None
            if name == "append":
                self.mutable(receiver)
                _require(len(receiver) < _LIMIT and len(values) == 1 and not options)
                self.measure(values[0], forbidden=receiver)
                receiver.append(values[0])
                return None
            if name == "item":
                _require(not options and not values)
                return _scalar(receiver.item() if type(receiver) is np.ndarray else receiver)
            _require(type(receiver) is np.ndarray, "array method required")
            if name in ("ravel", "flatten", "tolist"):
                _require(not options and not values)
                self.charge(receiver.size)
                return receiver.tolist() if name == "tolist" else receiver.ravel()
            values.insert(0, receiver)
            module = "numpy"

        if module == "numpy" and name in _REDUCE:
            _require(1 <= len(values) <= 2 and options.keys() <= {"axis", "keepdims"})
            _require(len(values) == 1 or "axis" not in options)
            axis = values[1] if len(values) == 2 else self.expr(options.get("axis"), env)
            keep = self.expr(options["keepdims"], env) if "keepdims" in options else False
            _require(type(keep) is bool and (axis is None or type(axis) is int or
                     (type(axis) is tuple and len(axis) <= 5 and all(type(k) is int for k in axis))), "axis")
            arr = self.numeric_array(values[0])
            # A reduction must not amplify a zero-length dimension into a huge allocation.
            self.charge(math.prod(max(1, n) for n in arr.shape))
            return self.checked(_REDUCE[name](arr, axis=axis, keepdims=keep))
        _require(not options, "unsupported keyword")
        if module == "numpy":
            if name in _VECTOR:
                _require(len(values) == 1)
                return self.checked(_VECTOR[name](self.numeric_array(values[0])))
            _require(len(values) == (3 if name == "where" else 2))
            self.broadcast(*values)
            return self.checked({"where": np.where, "maximum": np.maximum, "minimum": np.minimum}[name](*values))
        if module == "math":
            _require(len(values) == 1)
            return self.checked(_MATH[name](_scalar(values[0])))
        if name in self.program.functions:
            return self.function(name, values)
        if name == "range":
            result = range(*[_integer(v) for v in values])
            return _sequence(result)
        _require(values, "missing argument")
        first = values[0]
        if name in ("list", "tuple", "zip", "enumerate", "reversed"):
            seq = _sequence(first)
            self.charge(len(seq) * len(values))
            if name == "zip":
                return list(zip(*[_sequence(v) for v in values]))
            if name == "enumerate":
                _require(len(values) <= 2)
                return list(enumerate(seq, _integer(values[1]) if len(values) == 2 else 0))
            _require(len(values) == 1)
            if name == "reversed":
                return list(reversed(seq))
            return list(seq) if name == "list" else tuple(seq)
        if name in ("sum", "max", "min", "sorted", "any", "all"):
            if len(values) > 1:
                _require(name in ("max", "min"))
                seq = values
            else:
                seq = _sequence(first)
            self.charge(len(seq))
            if name in ("min", "max", "sorted"):
                return {"max": max, "min": min, "sorted": sorted}[name](_ordered(v) for v in seq)
            return self.checked({"sum": sum, "any": any, "all": all}[name](_scalar(v) for v in seq))
        if name == "round":
            _require(len(values) <= 2)
            places = _integer(values[1]) if len(values) == 2 else None
            _require(places is None or abs(places) <= 15)
            return self.checked(round(_scalar(first), places))
        _require(len(values) == 1)
        if name == "len":
            return len(_sequence(first))
        if name == "float" and type(first) is str:
            return float(first)
        if name == "abs":
            self.broadcast(first)
            return self.checked(abs(first))
        return self.checked({"float": float, "int": int, "bool": bool}[name](_scalar(first)))


def _matches(actual, expected, depth=0):
    _require(depth <= 8, "result nesting")
    if type(expected) is list:
        return (type(actual) is list and len(actual) == len(expected)
                and all(_matches(a, b, depth + 1) for a, b in zip(actual, expected)))
    if expected is None:
        return actual is None and depth > 0
    if type(expected) is bool:
        return type(actual) is bool and actual == expected
    return (type(actual) in (int, float) and type(expected) in (int, float)
            and math.isfinite(actual) and math.isfinite(expected)
            and math.isclose(actual, expected, rel_tol=1e-7, abs_tol=1e-9))


def _input(data):
    _require(type(data) is list and 0 < len(data) <= _LIMIT, "expected frames")
    _require(type(data[0]) is list and data[0] and type(data[0][0]) is list, "expected 3D data")
    rows, cols = len(data[0]), len(data[0][0])
    _require(cols and len(data) * rows * cols <= _LIMIT, "input size")
    copied = []
    for frame in data:
        _require(type(frame) is list and len(frame) == rows, "ragged frame")
        for row in frame:
            _require(type(row) is list and len(row) == cols, "ragged row")
            for x in row:
                _require(x is None or (type(x) in (float, int) and math.isfinite(_scalar(x))), "non-JSON sample")
        copied.append([row.copy() for row in frame])
    return copied


def check_analysis(source: str, cases: list[tuple[object, object]], *, allow_missing_scalar=False) -> dict:
    """Interpret analyze(data) on independent, bounded 3D fixtures and compare exact JSON structure."""
    case = 0
    try:
        _require(type(cases) is list and 0 < len(cases) <= 64, "expected 1 to 64 cases")
        vm = _Interpreter(_Program(source))
        constants = vm.program.constants
        with np.errstate(all="ignore"), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            for case, (data, expected) in enumerate(cases, start=1):
                frame_data = _input(data)
                vm.program.constants = copy.deepcopy(constants)
                vm.readonly.clear()
                vm.protect(frame_data)
                for value in vm.program.constants.values():
                    vm.protect(value)
                result = vm.function("analyze", [frame_data])
                vm.measure(result)
                if expected is None and allow_missing_scalar:
                    _require(result is None, "expected a missing scalar")
                else:
                    _require(_matches(result, expected), "different value, shape or missing point")
        return {"ok": True, "detail": f"{case} numeric case(s) passed"}
    except Exception as exc:
        # Do not reflect generated source, input values, expected answers or private paths.
        reason = str(exc) if isinstance(exc, _Reject) else type(exc).__name__
        return {"ok": False, "detail": f"case {case}: {reason}" if case else reason}


def _body_nodes(body):
    """Only visit executable statements of this scope, ignoring dormant definitions."""
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.If) and isinstance(node.test, ast.Constant):
            yield from _body_nodes(node.body if node.test.value else node.orelse)
            continue
        yield node
        yield from _body_nodes(ast.iter_child_nodes(node))
        if isinstance(node, (ast.Return, ast.Raise)):
            break


def _entry_calls(tree, cls, direct, modules, tool_id):
    functions = {f.name: f for f in ast.walk(cls) if isinstance(f, ast.FunctionDef)}
    functions.update({f.name: f for f in tree.body if isinstance(f, ast.FunctionDef)})
    activation = next((n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "activate"), None)
    if activation is None or len(activation.args.args) != 2:
        return False
    self_name, ctx_name = (p.arg for p in activation.args.args)
    seen = set()

    def dotted(n):
        if isinstance(n, ast.Name):
            return n.id
        if isinstance(n, ast.Attribute):
            return dotted(n.value) + "." + n.attr
        return ""

    def handler(name):
        if name.startswith(self_name + "."):
            name = name.split(".", 1)[1]
        return functions.get(name)

    def analyzed(body):
        for n in _body_nodes(body):
            if not isinstance(n, ast.Call):
                continue
            path = dotted(n.func)
            if (path in direct or path in {m + ".analyze" for m in modules}) and (n.args or n.keywords):
                return True
            callee = handler(path)
            if callee and callee not in seen:
                seen.add(callee)
                if analyzed(callee.body):
                    return True
        return False

    assigned = {}
    contributions = {
        alias.asname or alias.name
        for n in tree.body if isinstance(n, ast.ImportFrom) and n.module == "bandscope.contracts.agent"
        for alias in n.names if alias.name == "AgentToolContribution"
    }
    literals = {
        target.id: n.value.value
        for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
        for target in n.targets if isinstance(target, ast.Name)
    }
    # The host supplies dict(args). Infer that type only for the unshadowed
    # builtin check, without calling any code from the plugin.
    guard_names = {"isinstance", "dict"}
    builtin_guard = not any(
        (isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load) and n.id in guard_names)
        or (isinstance(n, ast.arg) and n.arg in guard_names)
        or (isinstance(n, ast.alias) and (n.asname or n.name.split(".")[0]) in guard_names | {"*"})
        or getattr(n, "name", None) in guard_names
        for n in ast.walk(tree)
    )

    def agent_handler(value):
        """Follow the declared data -> analyze -> successful values return, including local aliases."""
        if isinstance(value, (ast.Name, ast.Attribute)):
            value = assigned.get(dotted(value))
        if not isinstance(value, ast.Call) or dotted(value.func) not in contributions:
            return False
        kwargs = {kw.arg: kw.value for kw in value.keywords}
        identity = kwargs.get("tool_id")
        actual_id = identity.value if isinstance(identity, ast.Constant) else literals.get(dotted(identity))
        if not actual_id or (tool_id is not None and actual_id != tool_id):
            return False
        callback = handler(dotted(kwargs.get("handler")))
        if not callback or not callback.args.args:
            return False
        params = callback.args.args[-1].arg
        symbols = {params: "params"}

        def request_guard(test):
            if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
                for part in test.values:
                    decision = request_guard(part)
                    if decision is not True:
                        return decision
                return True
            if (builtin_guard and isinstance(test, ast.Call)
                    and isinstance(test.func, ast.Name) and test.func.id == "isinstance"
                    and len(test.args) == 2 and not test.keywords
                    and isinstance(test.args[0], ast.Name) and symbols.get(test.args[0].id) == "params"
                    and isinstance(test.args[1], ast.Name) and test.args[1].id == "dict"):
                return True
            if (isinstance(test, ast.Compare) and len(test.ops) == 1
                    and isinstance(test.ops[0], (ast.In, ast.NotIn))
                    and isinstance(test.left, ast.Constant) and test.left.value == "data"
                    and isinstance(test.comparators[0], ast.Name)
                    and symbols.get(test.comparators[0].id) == "params"):
                return isinstance(test.ops[0], ast.In)
            if (isinstance(test, ast.Compare) and len(test.ops) == 1
                    and isinstance(test.comparators[0], ast.Constant) and test.comparators[0].value is None
                    and isinstance(test.left, ast.Name) and symbols.get(test.left.id) in ("params", "data")):
                if isinstance(test.ops[0], ast.IsNot):
                    return True
                if isinstance(test.ops[0], ast.Is):
                    return False
            return None

        def meaning(expr):
            if isinstance(expr, ast.Name):
                return symbols.get(expr.id)
            if isinstance(expr, ast.IfExp):
                decision = request_guard(expr.test)
                if decision is not None:
                    return meaning(expr.body if decision else expr.orelse)
            if (isinstance(expr, ast.Subscript) and meaning(expr.value) == "params"
                    and isinstance(expr.slice, ast.Constant) and expr.slice.value == "data"):
                return "data"
            if isinstance(expr, ast.Call):
                if (isinstance(expr.func, ast.Attribute) and expr.func.attr == "get"
                        and meaning(expr.func.value) == "params" and expr.args
                        and isinstance(expr.args[0], ast.Constant) and expr.args[0].value == "data"):
                    return "data"
                if (dotted(expr.func) in direct | {m + ".analyze" for m in modules}
                        and len(expr.args) == 1 and meaning(expr.args[0]) == "data"):
                    return "values"
            if isinstance(expr, ast.Dict):
                fields = {key.value: val for key, val in zip(expr.keys, expr.values)
                          if isinstance(key, ast.Constant)}
                ok = fields.get("ok")
                if isinstance(ok, ast.Constant) and ok.value is True and meaning(fields.get("values")) == "values":
                    return "success"
            return None

        def normal_path(body):
            # Follow a successful call on a non-null request with a valid data field.
            # Error handlers are alternative paths, not assignments after a successful read.
            for statement in body:
                if isinstance(statement, ast.Try):
                    if statement.finalbody:
                        return True
                    if (yield from normal_path(statement.body)) or (yield from normal_path(statement.orelse)):
                        return True
                elif isinstance(statement, ast.If):
                    test = statement.test
                    decision = bool(test.value) if isinstance(test, ast.Constant) else request_guard(test)
                    if decision is not None:
                        if (yield from normal_path(statement.body if decision else statement.orelse)):
                            return True
                    elif statement.orelse or any(isinstance(n, (ast.Assign, ast.AugAssign))
                                                 for n in _body_nodes(statement.body)):
                        return True
                elif isinstance(statement, ast.Raise):
                    return True
                else:
                    yield statement
                    if isinstance(statement, ast.Return):
                        return True
            return False

        for statement in normal_path(callback.body):
            if isinstance(statement, ast.Assign):
                state = meaning(statement.value)
                for target in statement.targets:
                    if isinstance(target, ast.Name):
                        symbols[target.id] = state
            if isinstance(statement, ast.Return) and meaning(statement.value) == "success":
                return True
        return False

    checked_refs = set()

    def registered(value, depth=0):
        if depth > 8:
            return False
        if isinstance(value, ast.Name) and value.id in assigned:
            if value.id in checked_refs:
                return False
            checked_refs.add(value.id)
            return registered(assigned[value.id], depth + 1)
        path = dotted(value)
        if path in direct or path in {m + ".analyze" for m in modules}:
            return True
        callback = handler(path)
        if callback:
            return analyzed(callback.body)
        if isinstance(value, ast.Lambda):
            return analyzed([value.body])
        if isinstance(value, ast.Call):
            return any(registered(arg, depth + 1) for arg in [*value.args, *(kw.value for kw in value.keywords)])
        return False

    shells = set()
    for node in _body_nodes(activation.body):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned[target.id] = node.value
                elif (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                      and target.value.id == self_name and not target.attr.startswith("__")):
                    # Resolve only direct assignments in activate. No descriptor or object lookup.
                    assigned[dotted(target)] = node.value
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                and dotted(node.value.func) == ctx_name + ".get_service"):
            shells.update(dotted(target) for target in node.targets)
        if not isinstance(node, ast.Call):
            continue
        slot = dotted(node.func)
        if (slot == ctx_name + ".contribute" and len(node.args) >= 2 and
                ((isinstance(node.args[0], ast.Constant) and node.args[0].value == "agent.tools")
                 or dotted(node.args[0]) == "EXT_AGENT_TOOLS")):
            if agent_handler(node.args[1]):
                return True
            continue
        if tool_id is not None:
            continue
        if slot == ctx_name + ".extensions.register" or (
                isinstance(node.func, ast.Attribute) and node.func.attr == "register_command" and
                (dotted(node.func.value) in shells or
                 (isinstance(node.func.value, ast.Call) and dotted(node.func.value.func) == ctx_name + ".get_service"))):
            index = 2
        elif slot in (ctx_name + ".contribute", ctx_name + ".subscribe", ctx_name + ".register_service"):
            index = 1
        else:
            continue
        if len(node.args) > index and registered(node.args[index]):
            return True
        for kw in node.keywords:
            if kw.arg in {"handler", "callback", "item", "contribution", "impl"} and registered(kw.value):
                return True
    return False


def check_entry(source: str, tool_id: str | None = None) -> dict:
    """Look for a registered callback linked to .analysis.analyze, without running entry.py."""
    try:
        tree = _parse(source)
        bases, direct, modules = set(), set(), set()
        for node in tree.body:
            if not isinstance(node, ast.ImportFrom):
                continue
            for alias in node.names:
                name = alias.asname or alias.name
                if not node.level and node.module == "bandscope.contracts.plugin" and alias.name == "BandScopePlugin":
                    bases.add(name)
                if node.level == 1 and node.module == "analysis" and alias.name == "analyze":
                    direct.add(name)
                if node.level == 1 and not node.module and alias.name == "analysis":
                    modules.add(name)
        _require(bases and (direct or modules), "expected BandScopePlugin and a relative analysis import")
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef) and any(isinstance(b, ast.Name) and b.id in bases for b in cls.bases):
                if tool_id is not None and cls.name != "Plugin":
                    continue
                if _entry_calls(tree, cls, direct, modules, tool_id):
                    return {"ok": True, "detail": f"static registration path to analyze in {cls.name}.activate"}
        raise _Reject("no registered callback linked to analyze")
    except Exception as exc:
        return {"ok": False, "detail": str(exc) if isinstance(exc, _Reject) else type(exc).__name__}
