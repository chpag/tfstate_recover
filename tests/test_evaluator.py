# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

from tfstate_recover.evaluator import Unknown, evaluate_expression


class Env:
    def __init__(self, variables=None, local_values=None):
        self.variables = variables or {}
        self.local_values = local_values or {}

    def var(self, name):
        return self.variables.get(name, Unknown({("var", "m", name)}))

    def local(self, name):
        return self.local_values[name]

    def random_hex(self, name):
        return f"@RID(:{name})@"


ENV = Env({"empty": "", "nothing": None, "name": "cpag", "flag": True, "obj": {"x": "1"}})


def ev(expr):
    return evaluate_expression(expr, ENV)


def test_coalesce_skips_empty_and_null():
    assert ev("coalesce(var.empty, var.name)") == "cpag"
    assert ev("coalesce(var.nothing, var.name)") == "cpag"


def test_try_falls_back_on_definite_error():
    assert ev('try(coalesce(var.empty, var.nothing), "")') == ""


def test_ternary():
    assert ev('var.flag ? "y" : "n"') == "y"


def test_unknown_propagates_with_its_cause():
    result = ev('var.missing ? "y" : "n"')
    assert isinstance(result, Unknown)
    assert ("var", "m", "missing") in result.causes


def test_short_circuit():
    assert ev("var.flag || var.missing") is True
    assert ev("false && var.missing") is False


def test_template_with_random_id_placeholder():
    assert ev('"${var.name}-${random_id.r.hex}"') == "cpag-@RID(:r)@"


def test_functions():
    assert ev('lower("ABC")') == "abc"
    assert ev('lookup(var.obj, "x", "d")') == "1"
    assert ev('lookup(var.obj, "q", "d")') == "d"
    assert ev('length("abc") > 2') is True


def test_traversal_of_object():
    assert ev("var.obj.x") == "1"


def test_resource_reference_is_unknown_with_ref_cause():
    result = ev("aws_s3_bucket.b.id")
    assert isinstance(result, Unknown)
    assert ("expr", "ref", "aws_s3_bucket.b.id") in result.causes


def test_unsupported_syntax_is_unknown():
    result = ev("[for x in var.l : x...]")
    assert isinstance(result, Unknown)
    assert any(c[1] == "unsupported" for c in result.causes)


def test_splat_expression():
    assert ev("var.obj[*].x") == ["1"]
    assert isinstance(ev("aws_subnet.public[*].id"), Unknown)


def test_for_expressions():
    env = Env({"m": {"a": {"on": True, "n": "x"}, "b": {"on": False, "n": "y"}, "c": None}, "l": ["p", "q"]})
    assert evaluate_expression("{ for k, v in var.m : k => v.n if v != null && v.on }", env) == {"a": "x"}
    assert evaluate_expression("[for v in var.l : upper(v)]", env) == ["P", "Q"]
    assert evaluate_expression("[for i, v in var.l : \"${i}-${v}\"]", env) == ["0-p", "1-q"]
    assert evaluate_expression("toset([for k in keys(var.m) : k])", env) == ["a", "b", "c"]


def test_for_with_unknown_condition_is_unknown():
    env = Env({"m": {"a": {"x": "1"}}})
    result = evaluate_expression("{ for k, v in var.m : k => v if v.x == aws_vpc.v.id }", env)
    assert isinstance(result, Unknown)


def test_for_does_not_leak_its_variables():
    env = Env({"l": ["p"]})
    evaluate_expression("[for v in var.l : v]", env)
    assert isinstance(evaluate_expression("v", env), Unknown)


def test_collection_functions():
    env = Env({"a": {"x": 1}, "b": {"y": 2}, "l": ["b", "a", "b"]})
    assert evaluate_expression("merge(var.a, var.b, {z = 3})", env) == {"x": 1, "y": 2, "z": 3}
    assert evaluate_expression("keys(var.b)", env) == ["y"]
    assert evaluate_expression("values(var.a)", env) == [1]
    assert evaluate_expression("distinct(var.l)", env) == ["b", "a"]
    assert evaluate_expression("toset(var.l)", env) == ["a", "b"]
    assert evaluate_expression('contains(var.l, "a")', env) is True
    assert evaluate_expression('contains(["tfe"], "x")', env) is False
    assert evaluate_expression('strcontains("gossip_key", "gossip")', env) is True
    assert evaluate_expression('join("-", ["a", "b"])', env) == "a-b"


def test_resource_reference_keeps_its_target():
    result = ev('aws_s3_bucket.s3["data"].id')
    assert isinstance(result, Unknown)
    assert (result.rtype, result.name, result.key, result.attr) == ("aws_s3_bucket", "s3", "data", "id")
    assert any(c[1] == "ref" for c in result.causes)
    assert ev("aws_vpc.this[0].id").key == "0"


def test_null_comparison_with_unknown_member_is_not_unknown():
    env = Env({"v": {"a": "1"}})
    assert evaluate_expression("var.v != null", env) is True


def test_object_keeps_usable_entries_when_one_is_unknown():
    result = ev("{ a = 1, b = var.missing }")
    assert result["a"] == 1
    assert isinstance(result["b"], Unknown)


def test_max_and_min():
    assert evaluate_expression("max(length([]), length([\"a\", \"b\"]))", ENV) == 2
    assert evaluate_expression("min(3, 1, 2)", ENV) == 1
    assert isinstance(evaluate_expression("max(var.unknown, 1)", ENV), Unknown)


def test_element_concat_format():
    assert evaluate_expression('element(["a", "b", "c"], 1)', ENV) == "b"
    assert evaluate_expression('element(["a", "b"], 3)', ENV) == "b"  # wraps around like Terraform
    assert evaluate_expression('element(concat(["x"], [""]), 0)', ENV) == "x"
    assert evaluate_expression('format("%s-%s-%d", "a", "b", 3)', ENV) == "a-b-3"
    assert evaluate_expression('format("100%%")', ENV) == "100%"
    assert isinstance(evaluate_expression('format("%05.1f", 1)', ENV), Unknown)  # unsupported verb: never a guess
    assert isinstance(evaluate_expression("element(var.unknown, 0)", ENV), Unknown)


def test_count_index_only_when_the_engine_provides_it():
    env = Env()
    assert isinstance(evaluate_expression("count.index", env), Unknown)
    env.count_index = 0
    assert evaluate_expression("count.index", env) == 0
    assert evaluate_expression('element(["a", "b"], count.index)', env) == "a"
    assert env.count_index_used


def test_compact_and_one():
    assert evaluate_expression('compact(["a", "", "b", null])', ENV) == ["a", "b"]
    assert evaluate_expression('compact([])', ENV) == []
    assert evaluate_expression('one(["single"])', ENV) == "single"
    assert evaluate_expression('one([])', ENV) is None
    assert evaluate_expression('one(null)', ENV) is None


def test_module_output_evaluation():
    class ChildScope:
        def output(self, name):
            if name == "cidr_blocks":
                return ["10.0.1.0/24"]
            return Unknown({("expr", "ref", f"output.{name}")})

    class ParentScope:
        def __init__(self):
            self.child_scopes = {"vpc": ChildScope()}

        def module_output(self, mod_name, out_name, mod_idx=None):
            return self.child_scopes[mod_name].output(out_name)

    parent = ParentScope()
    assert evaluate_expression("module.vpc.cidr_blocks", parent) == ["10.0.1.0/24"]
