# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

"""
Variable type constraints: applies the defaults of optional(T, default) attributes to a value.

Terraform converts a value to the declared type of its variable. For an object type, a missing (or null) optional
attribute takes its default, so 'create = optional(bool, true)' makes an omitted 'create' true. Ignoring this would
make the evaluator believe such resources are disabled.
"""

from typing import Any, Optional

from .evaluator import Unknown, evaluate_node, parse_expression


class TypeUnsupported(Exception):
    """The type constraint uses a construct this module does not handle."""


def apply_type(value: Any, type_text: str, env) -> Any:
    """value converted to the declared type; raises TypeUnsupported when the constraint cannot be understood."""
    ast = parse_expression(type_text)
    if ast is None:
        raise TypeUnsupported(type_text)
    return _convert(value, ast, env)


def _optional(node) -> Optional[tuple]:
    """('optional', inner type, default node or None) for an optional(...) call, else None."""
    if node[0] == "call" and node[1] == "optional" and 1 <= len(node[2]) <= 2:
        return node[2][0], (node[2][1] if len(node[2]) == 2 else None)
    return None


def _convert(value: Any, node, env) -> Any:
    if isinstance(value, Unknown) or value is None:
        return value
    if node[0] == "ref":  # string, number, bool, any
        return value
    if node[0] != "call":
        raise TypeUnsupported("type expression")
    name, args = node[1], node[2]
    if name in ("list", "set", "tuple") and len(args) == 1:
        return [_convert(v, args[0], env) for v in value] if isinstance(value, list) else value
    if name == "map" and len(args) == 1:
        return {k: _convert(v, args[0], env) for k, v in value.items()} if isinstance(value, dict) else value
    if name == "object" and len(args) == 1 and args[0][0] == "obj":
        return _convert_object(value, args[0][1], env) if isinstance(value, dict) else value
    raise TypeUnsupported(f"{name}()")


def _convert_object(value: dict, attributes: list, env) -> dict:
    out = {}
    for key_node, type_node in attributes:
        if key_node[0] != "lit":
            raise TypeUnsupported("object attribute name")
        name = key_node[1]
        opt = _optional(type_node)
        inner = opt[0] if opt else type_node
        if value.get(name) is not None:
            out[name] = _convert(value[name], inner, env)
        elif opt and opt[1] is not None:
            default = evaluate_node(opt[1], env)
            out[name] = _convert(default, inner, env)  # the default is converted too: nested defaults apply
        elif opt:
            out[name] = None  # missing optional attribute without default is null
        elif name in value:
            out[name] = value[name]
    return out
