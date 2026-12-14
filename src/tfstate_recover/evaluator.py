# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

"""
Static, best-effort evaluator of HCL expressions.

Evaluates what matters to rebuild IDs: literals, "${...}" templates, var.x / local.x, random_id.x.hex, each.key / each.value,
for expressions, ternaries, comparisons, && || !, lists / objects, and the functions try, coalesce, lower, upper, length,
lookup, element, concat, format, max, min, range, merge, toset, tolist, keys, values, contains, strcontains, join, distinct.
Anything else yields an Unknown value that remembers WHY it could not be computed.
"""

import re
from typing import Any, Dict, List

# count.index is 0 (first instance). 'env' (a Scope) provides var(), local(), random_hex(), bindings (each.* and for
# variables), resource_value() and data_value().

# Placeholder standing for random_id.<name>.hex when its value is not known: @RID(<module key>:<name>)@
RID_TOKEN_RE = re.compile(r'@RID\(([^:)]*):([^)]*)\)@')


class Unknown:
    """
    A value that cannot be computed statically. 'causes' says why:
      ('var', module key, variable)   input variable with no value at all (no default, not set by the caller)
      ('expr', kind, text)            kind = 'ref'         another resource / data source / module output
                                            'each'        each.* / count.*
                                            'unsupported' syntax or function not handled
                                            'error'       evaluation error
    """
    __slots__ = ("causes",)

    def __init__(self, causes=()):
        self.causes = frozenset(causes)

    def __repr__(self) -> str:
        return f"Unknown({sorted(self.causes)})"


class Ref(Unknown):
    """
    Attribute of another resource (aws_s3_bucket.s3["a"].id): its value is unknown, but its target is known.
    key is the instance key as text ('0', 'a') or None; attr is the attribute read, if any.
    """
    __slots__ = ("rtype", "name", "key", "attr")

    def __init__(self, causes, rtype: str, name: str, key, attr):
        super().__init__(causes)
        self.rtype, self.name, self.key, self.attr = rtype, name, key, attr


class EvalError(Exception):
    """Definite evaluation error: the kind of failure Terraform's try() recovers from."""


def _unknowns(v) -> List[Unknown]:
    if isinstance(v, Unknown):
        return [v]
    if isinstance(v, list):
        return [u for e in v for u in _unknowns(e)]
    if isinstance(v, dict):
        return [u for e in v.values() for u in _unknowns(e)]
    return []


def _merge(*vals) -> Unknown:
    causes = set()
    for v in vals:
        for u in _unknowns(v):
            causes |= u.causes
    return Unknown(causes)


def _short(text: str) -> str:
    return " ".join(str(text).split())[:80]


# ---- tokenizer ---------------------------------------------------------------

_NUM_RE = re.compile(r'\d+(?:\.\d+)?')
_ID_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_\-]*')
_OPS = ("==", "!=", "<=", ">=", "&&", "||", "...", "=>", "?", ":", "(", ")", "[", "]", "{", "}",
        ",", ".", "+", "-", "*", "/", "%", "!", "<", ">", "=")


def _interp_end(src: str, i: int) -> int:
    """i is just after '${'; returns the index of the matching '}'."""
    depth, n = 1, len(src)
    while i < n:
        c = src[i]
        if c == '"':
            i = skip_string(src, i + 1)
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("unterminated interpolation")


def skip_string(src: str, i: int) -> int:
    """i is just after an opening quote; returns the index just after the closing quote."""
    n = len(src)
    while i < n:
        c = src[i]
        if c == "\\":
            i += 2
        elif src.startswith("$${", i):
            i += 3
        elif src.startswith("${", i):
            i = _interp_end(src, i + 2) + 1
        elif c == '"':
            return i + 1
        else:
            i += 1
    raise ValueError("unterminated string")


def _read_string(src: str, i: int):
    """i is just after an opening quote. Returns (parts, next index); parts are str or ('expr', source)."""
    parts: list = []
    buf: List[str] = []
    n = len(src)
    while i < n:
        c = src[i]
        if c == "\\":
            esc = src[i + 1] if i + 1 < n else ""
            buf.append({"n": "\n", "t": "\t", '"': '"', "\\": "\\"}.get(esc, "\\" + esc))
            i += 2
        elif src.startswith("$${", i):
            buf.append("${")
            i += 3
        elif src.startswith("%{", i):
            raise ValueError("template directive")
        elif src.startswith("${", i):
            end = _interp_end(src, i + 2)
            if buf:
                parts.append("".join(buf))
                buf = []
            parts.append(("expr", src[i + 2:end]))
            i = end + 1
        elif c == '"':
            if buf:
                parts.append("".join(buf))
            return parts, i + 1
        else:
            buf.append(c)
            i += 1
    raise ValueError("unterminated string")


def _tokenize(src: str) -> list:
    toks: list = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c.isspace():
            i += 1
            continue
        if c == '"':
            parts, i = _read_string(src, i + 1)
            toks.append(("str", parts))
            continue
        m = _NUM_RE.match(src, i)
        if m:
            t = m.group(0)
            toks.append(("num", float(t) if "." in t else int(t)))
            i = m.end()
            continue
        m = _ID_RE.match(src, i)
        if m:
            toks.append(("id", m.group(0)))
            i = m.end()
            continue
        for op in _OPS:
            if src.startswith(op, i):
                toks.append(("op", op))
                i += len(op)
                break
        else:
            raise ValueError(f"unexpected character {c!r}")
    return toks


# ---- parser (recursive descent) ----------------------------------------------

class _Parser:
    LEVELS = (("||",), ("&&",), ("==", "!="), ("<", ">", "<=", ">="), ("+", "-"), ("*", "/", "%"))

    def __init__(self, toks: list):
        self.toks, self.pos = toks, 0

    def peek(self, k: int = 0):
        i = self.pos + k
        return self.toks[i] if i < len(self.toks) else ("eof", None)

    def advance(self):
        tok = self.peek()
        self.pos += 1
        return tok

    def accept(self, *ops):
        kind, val = self.peek()
        if kind == "op" and val in ops:
            self.pos += 1
            return val
        return None

    def expect(self, op: str):
        if not self.accept(op):
            raise ValueError(f"expected {op!r}")

    def parse(self):
        node = self.expr()
        if self.peek()[0] != "eof":
            raise ValueError("unexpected trailing tokens")
        return node

    def expr(self):
        cond = self.binary(0)
        if self.accept("?"):
            a = self.expr()
            self.expect(":")
            b = self.expr()
            return ("cond", cond, a, b)
        return cond

    def binary(self, level: int):
        if level == len(self.LEVELS):
            return self.unary()
        left = self.binary(level + 1)
        while True:
            op = self.accept(*self.LEVELS[level])
            if not op:
                return left
            left = ("bin", op, left, self.binary(level + 1))

    def unary(self):
        op = self.accept("!", "-")
        if op:
            return ("un", op, self.unary())
        return self.primary()

    def template(self, parts: Any) -> Any:
        nodes: List[Any] = [p if isinstance(p, str) else _Parser(_tokenize(p[1])).parse() for p in parts]
        if not nodes:
            return ("lit", "")
        if all(isinstance(x, str) for x in nodes):
            return ("lit", "".join(str(x) for x in nodes))
        if len(nodes) == 1:
            return nodes[0]  # "${x}" keeps the type of x
        return ("tmpl", nodes)

    def primary(self):
        kind, val = self.advance()
        if kind == "num":
            return ("lit", val)
        if kind == "str":
            return self.template(val)
        if kind == "id":
            if val in ("true", "false"):
                return ("lit", val == "true")
            if val == "null":
                return ("lit", None)
            if self.accept("("):
                args = []
                while not self.accept(")"):
                    args.append(self.expr())
                    if self.accept("..."):
                        raise ValueError("argument expansion")
                    if not self.accept(",") and self.peek() != ("op", ")"):
                        raise ValueError("expected ',' or ')'")
                return ("call", val, args)
            steps = []
            while True:
                if self.accept("."):
                    k2, v2 = self.advance()
                    if k2 == "id":
                        steps.append(("attr", v2))
                    elif k2 == "num" and isinstance(v2, int):
                        steps.append(("idx", ("lit", v2)))
                    else:
                        raise ValueError("unsupported traversal")
                elif self.accept("["):
                    if self.peek() == ("op", "*"):
                        self.advance()
                        self.expect("]")
                        steps.append(("splat", "*"))
                        continue
                    idx = self.expr()
                    self.expect("]")
                    steps.append(("idx", idx))
                else:
                    break
            return ("ref", val, steps)
        if kind == "op":
            if val == "(":
                node = self.expr()
                self.expect(")")
                return node
            if val == "[":
                if self.peek() == ("id", "for"):
                    return self.for_expr(False)
                items: List[Any] = []
                while not self.accept("]"):
                    items.append(self.expr())
                    if not self.accept(",") and self.peek() != ("op", "]"):
                        raise ValueError("expected ',' or ']'")
                return ("list", items)
            if val == "{":
                if self.peek() == ("id", "for"):
                    return self.for_expr(True)
                items = []  # type: List[Any]
                while not self.accept("}"):
                    ktok = self.advance()
                    if ktok[0] == "id":
                        key: Any = ("lit", ktok[1])
                    elif ktok[0] == "str":
                        key = self.template(ktok[1])
                    elif ktok[0] == "num":
                        key = ("lit", str(ktok[1]))
                    else:
                        raise ValueError("object key")
                    if not (self.accept("=") or self.accept(":")):
                        raise ValueError("expected '=' or ':'")
                    items.append((key, self.expr()))
                    self.accept(",")
                return ("obj", items)
        raise ValueError("unexpected token")

    def for_expr(self, is_object: bool):
        """'for k, v in coll : body [if cond]' (the opening bracket is already consumed)."""
        self.advance()  # for
        names = []
        while True:
            kind, name = self.advance()
            if kind != "id":
                raise ValueError("for: variable name expected")
            names.append(name)
            if not self.accept(","):
                break
        if len(names) > 2 or self.advance() != ("id", "in"):
            raise ValueError("for: malformed")
        coll = self.expr()
        self.expect(":")
        first = self.expr()
        value = None
        if is_object:
            self.expect("=>")
            value = self.expr()
            if self.peek() == ("op", "..."):
                raise ValueError("for: grouping mode")
        cond = None
        if self.peek() == ("id", "if"):
            self.advance()
            cond = self.expr()
        self.expect("}" if is_object else "]")
        return ("ofor" if is_object else "lfor", names, coll, first, value, cond)


_AST_CACHE: Dict[str, Any] = {}


def parse_expression(text: str):
    """Parse an expression; None if its syntax is not supported (or the text is a truncated multi-line value)."""
    text = text.strip()
    if text not in _AST_CACHE:
        try:
            _AST_CACHE[text] = _Parser(_tokenize(text)).parse()
        except (ValueError, RecursionError):
            _AST_CACHE[text] = None
    return _AST_CACHE[text]


# ---- evaluation ----------------------------------------------------------------
# 'env' must provide: var(name), local(name), random_hex(name)

def _truth(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v in ("true", "false"):
        return v == "true"
    raise EvalError("a bool is expected")


def _num(v):
    if isinstance(v, bool):
        raise EvalError("a number is expected")
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        try:
            return float(v) if "." in v else int(v)
        except ValueError:
            pass
    raise EvalError("a number is expected")


def to_text(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    if isinstance(v, str):
        return v
    raise EvalError("value cannot be converted to a string")


def _eq(a, b) -> bool:
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return type(a) is type(b) and a == b


def _map_outside_tokens(s: str, fn) -> str:
    """Apply fn to a string, leaving the @RID(...)@ placeholders untouched."""
    out, pos = [], 0
    for m in RID_TOKEN_RE.finditer(s):
        out.append(fn(s[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(fn(s[pos:]))
    return "".join(out)


def _ref_text(root: str, steps: list) -> str:
    return root + "".join(f".{a}" if k == "attr" else "[...]" for k, a in steps)


def _apply_steps(val, steps: list, env):
    for kind, arg in steps:
        if isinstance(val, Unknown):
            return val
        if kind == "splat":
            if isinstance(val, list):
                continue
            if isinstance(val, dict):
                val = [val]
            else:
                raise EvalError("splat requires list or object")
        elif kind == "attr":
            if isinstance(val, list):
                val = [item.get(arg) if isinstance(item, dict) else item for item in val]
            elif isinstance(val, dict) and arg in val:
                val = val[arg]
            else:
                raise EvalError(f"no attribute '{arg}'")
        else:
            idx = _eval(arg, env)
            if isinstance(idx, Unknown):
                return _merge(val, idx)
            if isinstance(val, list):
                i = int(_num(idx))
                if not 0 <= i < len(val):
                    raise EvalError("index out of range")
                val = val[i]
            elif isinstance(val, dict) and to_text(idx) in val:
                val = val[to_text(idx)]
            else:
                raise EvalError("invalid index")
    return val


# First word of references that are not resources
_NOT_RESOURCES = {"var", "local", "each", "count", "module", "data", "path", "terraform", "self", "random_id"}


def _bindings(env) -> dict:
    """Variables bound by 'for' expressions and each.* of the resource being evaluated."""
    if not hasattr(env, "bindings"):
        env.bindings = {}
    return env.bindings


def _eval_ref(node, env):
    root, steps = node[1], node[2]
    bound = _bindings(env)
    if root in bound:
        return _apply_steps(bound[root], steps, env)
    if root in ("var", "local"):
        if not steps or steps[0][0] != "attr":
            return Unknown({("expr", "unsupported", _ref_text(root, steps))})
        val = env.var(steps[0][1]) if root == "var" else env.local(steps[0][1])
        return _apply_steps(val, steps[1:], env)
    if root == "random_id" and len(steps) == 2 and steps[0][0] == "attr" and steps[1] == ("attr", "hex"):
        return env.random_hex(steps[0][1])
    if root == "count" and steps == [("attr", "index")] and getattr(env, "count_index", None) is not None:
        env.count_index_used = True  # the result depends on the instance: only valid for this one
        return env.count_index
    if root == "data" and len(steps) >= 3 and all(k == "attr" for k, _ in steps[:3]) and hasattr(env, "data_value"):
        val = env.data_value(steps[0][1], steps[1][1], steps[2][1])
        if val is not None:
            return _apply_steps(val, steps[3:], env)
    if root not in _NOT_RESOURCES and steps and steps[0][0] == "attr":
        rest, key = steps[1:], None
        if rest and rest[0][0] == "idx":
            idx = _eval(rest[0][1], env)
            if isinstance(idx, Unknown):
                return Unknown({("expr", "ref", _ref_text(root, steps))})
            key, rest = to_text(idx), rest[1:]
        elif rest and rest[0][0] == "splat":
            key, rest = "*", rest[1:]
        attr = rest[0][1] if rest and rest[0][0] == "attr" else None
        if hasattr(env, "resource_attr"):
            res_val = env.resource_attr(root, steps[0][1], key, attr)
            if res_val is not None and not isinstance(res_val, Unknown):
                return _apply_steps(res_val, rest[1:] if attr else rest, env)
        return Ref({("expr", "ref", _ref_text(root, steps))}, root, steps[0][1], key, attr)
    if root == "module" and steps and steps[0][0] == "attr":
        mod_name = steps[0][1]
        rest = steps[1:]
        mod_idx = None
        if rest and rest[0][0] == "idx":
            mod_idx = _eval(rest[0][1], env)
            rest = rest[1:]
        if rest and rest[0][0] == "attr" and hasattr(env, "module_output"):
            out_name = rest[0][1]
            val = env.module_output(mod_name, out_name, mod_idx)
            if not isinstance(val, Unknown):
                return _apply_steps(val, rest[1:], env)
    kind = "each" if root in ("each", "count") else "ref"
    return Unknown({("expr", kind, _ref_text(root, steps))})


def _eval_call(node, env):
    name, args = node[1], node[2]
    if name == "try":
        for a in args:
            try:
                return _eval(a, env)  # an Unknown argument stays Unknown: we cannot tell if it would fail
            except EvalError:
                continue
        raise EvalError("try(): every argument failed")
    if name == "coalesce":
        for a in args:
            v = _eval(a, env)
            if isinstance(v, Unknown):
                return v  # could be null / empty or not
            if v is None or v == "":
                continue
            return v
        raise EvalError("coalesce(): no non-null, non-empty argument")
    if name == "element" and len(args) == 2:
        val0 = _eval(args[0], env)
        val1 = _eval(args[1], env)
        if isinstance(val0, Ref) and val0.key == "*" and not isinstance(val1, Unknown):
            idx = int(_num(val1))
            if idx >= 0:
                return Ref(val0.causes, val0.rtype, val0.name, str(idx), val0.attr)

    vals = [_eval(a, env) for a in args]
    if any(isinstance(v, Unknown) for v in vals):
        return _merge(*vals)
    if name in ("lower", "upper") and len(vals) == 1:
        if not isinstance(vals[0], str):
            raise EvalError(f"{name}(): a string is expected")
        return _map_outside_tokens(vals[0], str.lower if name == "lower" else str.upper)
    if name == "length" and len(vals) == 1:
        if isinstance(vals[0], (str, list, dict)):
            return len(vals[0])
        raise EvalError("length(): invalid argument")
    if name == "compact" and len(vals) == 1:
        if not isinstance(vals[0], list):
            raise EvalError("compact(): a list is expected")
        return [x for x in vals[0] if x is not None and x != ""]
    if name == "one" and len(vals) == 1:
        if isinstance(vals[0], list):
            if len(vals[0]) == 0:
                return None
            if len(vals[0]) == 1:
                return vals[0][0]
            raise EvalError("one(): list has more than one element")
        if vals[0] is None:
            return None
        return vals[0]
    if name == "element" and len(vals) == 2:
        if not isinstance(vals[0], list):
            raise EvalError("element(): a list is expected")
        if not vals[0]:
            raise EvalError("element(): empty list")
        idx = int(_num(vals[1]))
        if idx < 0:
            raise EvalError("element(): negative index")
        return vals[0][idx % len(vals[0])]  # like Terraform, the index wraps around
    if name == "concat":
        if not all(isinstance(v, list) for v in vals):
            raise EvalError("concat(): lists are expected")
        return [item for v in vals for item in v]
    if name == "range" and 1 <= len(vals) <= 3:
        nums = [int(_num(v)) for v in vals]
        start, stop, step = (0, nums[0], 1) if len(nums) == 1 else (nums[0], nums[1], nums[2] if len(nums) == 3 else 1)
        if step == 0 or abs(stop - start) > 10000:
            raise EvalError("range(): invalid bounds")
        return list(range(start, stop, step))
    if name == "merge":
        out: Dict[str, Any] = {}
        for v in vals:
            if v is None:
                continue
            if not isinstance(v, dict):
                raise EvalError("merge(): objects are expected")
            out.update(v)
        return out
    if name in ("toset", "tolist", "distinct") and len(vals) == 1:
        if not isinstance(vals[0], list):
            raise EvalError(f"{name}(): a list is expected")
        items: List[Any] = []
        for x in vals[0]:
            if name == "tolist" or not any(_eq(x, y) for y in items):
                items.append(x)
        if name == "toset" and all(isinstance(x, str) for x in items):
            items.sort()  # a Terraform set of strings is ordered
        return items
    if name in ("keys", "values") and len(vals) == 1:
        if not isinstance(vals[0], dict):
            raise EvalError(f"{name}(): an object is expected")
        return sorted(vals[0]) if name == "keys" else [vals[0][k] for k in sorted(vals[0])]
    if name == "contains" and len(vals) == 2 and isinstance(vals[0], list):
        if any(_eq(x, vals[1]) for x in vals[0]):
            return True
        return _merge(vals[0]) if _unknowns(vals[0]) else False
    if name == "strcontains" and len(vals) == 2 and all(isinstance(v, str) for v in vals):
        return vals[1] in vals[0]
    if name == "join" and len(vals) == 2 and isinstance(vals[0], str) and isinstance(vals[1], list):
        if _unknowns(vals[1]):
            return _merge(vals[1])
        return vals[0].join(to_text(x) for x in vals[1])
    if name == "format" and vals and isinstance(vals[0], str):
        return _format(vals[0], vals[1:])
    if name in ("max", "min") and vals:
        nums = [_num(v) for v in vals]
        return max(nums) if name == "max" else min(nums)
    if name == "lookup" and len(vals) in (2, 3) and isinstance(vals[0], dict):
        key = to_text(vals[1])
        if key in vals[0]:
            return vals[0][key]
        if len(vals) == 3:
            return vals[2]
        raise EvalError("lookup(): missing key")
    return Unknown({("expr", "unsupported", f"{name}()")})


def _format(fmt: str, args: list):
    """format() with %s %d %v and %%; any other verb makes the result Unknown (never a guess)."""
    out, i, k = [], 0, 0
    while i < len(fmt):
        if fmt[i] != "%":
            out.append(fmt[i])
            i += 1
            continue
        verb = fmt[i + 1] if i + 1 < len(fmt) else ""
        if verb == "%":
            out.append("%")
        elif verb in ("s", "d", "v"):
            if k >= len(args):
                raise EvalError("format(): not enough arguments")
            if isinstance(args[k], (list, dict)):
                return Unknown({("expr", "unsupported", "format() of a list / object")})
            out.append(str(int(_num(args[k]))) if verb == "d" else to_text(args[k]))
            k += 1
        else:
            return Unknown({("expr", "unsupported", f"format() verb %{verb}")})
        i += 2
    return "".join(out)


def _eval_bin(node, env):
    op, ln, rn = node[1], node[2], node[3]
    if op in ("&&", "||"):
        stop = op == "||"  # value that short-circuits the operator
        left = _eval(ln, env)
        if not isinstance(left, Unknown):
            if _truth(left) == stop:
                return stop
            right = _eval(rn, env)
            return right if isinstance(right, Unknown) else _truth(right)
        right = _eval(rn, env)
        if not isinstance(right, Unknown) and _truth(right) == stop:
            return stop
        return _merge(left, right)
    left, right = _eval(ln, env), _eval(rn, env)
    if isinstance(left, Unknown) or isinstance(right, Unknown):
        return _merge(left, right)
    if op in ("==", "!=") and (left is None or right is None):
        return _eq(left, right) == (op == "==")  # an object holding an unknown value is still not null
    if _unknowns(left) or _unknowns(right):
        return _merge(left, right)
    if op == "==":
        return _eq(left, right)
    if op == "!=":
        return not _eq(left, right)
    a, b = _num(left), _num(right)
    if op == "<":
        return a < b
    if op == ">":
        return a > b
    if op == "<=":
        return a <= b
    if op == ">=":
        return a >= b
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op == "*":
        return a * b
    if b == 0:
        raise EvalError("division by zero")
    return a / b if op == "/" else a % b


def _eval_item(node, env):
    """Element of a list / object: a failure only makes THIS element unknown (the others stay usable)."""
    try:
        return _eval(node, env)
    except EvalError as e:
        return Unknown({("expr", "error", str(e))})


def _eval_for(node, env):
    """[for ...] / {for ...}. Whether an element is kept depends on the condition: if it is unknown, so is the result."""
    _, names, coll_node, first_node, value_node, cond_node = node
    coll = _eval(coll_node, env)
    if isinstance(coll, Unknown):
        return coll
    if isinstance(coll, dict):
        items = list(coll.items())
    elif isinstance(coll, list):
        items = list(enumerate(coll))
    else:
        raise EvalError("for: a collection is expected")
    bound = _bindings(env)
    saved = dict(bound)
    as_list: List[Any] = []
    as_obj: Dict[str, Any] = {}
    try:
        for k, v in items:
            if len(names) == 2:
                bound[names[0]], bound[names[1]] = k, v
            else:
                bound[names[0]] = v
            if cond_node is not None:
                cond = _eval(cond_node, env)
                if isinstance(cond, Unknown):
                    return cond
                if not _truth(cond):
                    continue
            if node[0] == "ofor":
                key = _eval(first_node, env)
                if isinstance(key, Unknown):
                    return key
                as_obj[to_text(key)] = _eval_item(value_node, env)
            else:
                as_list.append(_eval_item(first_node, env))
    finally:
        bound.clear()
        bound.update(saved)
    return as_obj if node[0] == "ofor" else as_list


def _eval(node, env):
    t = node[0]
    if t == "lit":
        return node[1]
    if t == "tmpl":
        vals = [p if isinstance(p, str) else _eval(p, env) for p in node[1]]
        if any(isinstance(v, Unknown) for v in vals):
            return _merge(*vals)
        return "".join(to_text(v) for v in vals)
    if t == "ref":
        return _eval_ref(node, env)
    if t == "call":
        return _eval_call(node, env)
    if t == "cond":
        cond = _eval(node[1], env)
        if isinstance(cond, Unknown):
            return cond
        return _eval(node[2] if _truth(cond) else node[3], env)
    if t == "bin":
        return _eval_bin(node, env)
    if t == "un":
        v = _eval(node[2], env)
        if isinstance(v, Unknown):
            return v
        return (not _truth(v)) if node[1] == "!" else -_num(v)
    if t in ("lfor", "ofor"):
        return _eval_for(node, env)
    if t == "list":
        return [_eval_item(e, env) for e in node[1]]
    if t == "obj":
        out: Dict[str, Any] = {}
        for kn, vn in node[1]:
            k = _eval(kn, env)
            if isinstance(k, Unknown):
                return k
            out[to_text(k)] = _eval_item(vn, env)
        return out
    raise EvalError("unknown node")


def evaluate_node(ast, env, text: str = "") -> Any:
    """Value of an already parsed expression, or an Unknown carrying the reasons."""
    try:
        return _eval(ast, env)
    except EvalError as e:
        return Unknown({("expr", "error", f"{_short(text)} ({e})")})
    except RecursionError:
        return Unknown({("expr", "unsupported", _short(text))})


def evaluate_expression(text: str, env) -> Any:
    """Value of an HCL expression (str, int, float, bool, None, list, dict) or an Unknown carrying the reasons."""
    ast = parse_expression(text)
    if ast is None:
        return Unknown({("expr", "unsupported", _short(text))})
    return evaluate_node(ast, env, text)
