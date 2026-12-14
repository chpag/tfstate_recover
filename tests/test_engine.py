# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

from pathlib import Path

from tfstate_recover.engine import StateRecoverEngine
from tfstate_recover.generator import StateRecoverGenerator


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def scan(directory: Path, **kwargs):
    engine = StateRecoverEngine(directory, **kwargs)
    return engine, {r.address: r for r in engine.scan()}


def test_basic_fixture_resolves_ids_with_tfvars(basic_dir):
    _, found = scan(basic_dir)
    assert found["aws_s3_bucket.data_bucket"].inferred_id == "superapp-prod-data"
    assert found["aws_iam_role.app_role"].inferred_id == "superapp-execution-role"
    # a security group is imported by its sg-... id, not by the name written in the code
    assert {a for a, r in found.items() if not r.is_resolved} == {"aws_security_group.web_sg"}


def make_module_project(root: Path) -> None:
    write(root / "main.tf", 'variable "env" { default = "prod" }\n'
                            'module "app" {\n  source = "./mod"\n  env    = var.env\n}\n')
    write(root / "mod" / "main.tf", '''
variable "env" {}
variable "bucket_suffix" {
  description = "Suffix of the bucket"
  type        = string
}
variable "opt" { default = "" }
resource "aws_s3_bucket" "b" { bucket = "${var.env}-${var.bucket_suffix}" }
resource "aws_s3_bucket" "c" { bucket = try(coalesce(var.opt, var.env), "") }
resource "aws_iam_role" "r" { name = var.env == "prod" ? "role-prod" : "role-dev" }
''')


def test_empty_default_is_a_value_not_a_missing_variable(tmp_path):
    make_module_project(tmp_path)
    _, found = scan(tmp_path)
    assert found["module.app.aws_s3_bucket.c"].inferred_id == "prod"
    assert found["module.app.aws_iam_role.r"].inferred_id == "role-prod"


def test_only_truly_missing_variable_is_requested(tmp_path):
    make_module_project(tmp_path)
    engine, found = scan(tmp_path)
    blocked = found["module.app.aws_s3_bucket.b"]
    assert not blocked.is_resolved
    group, _, variables = StateRecoverGenerator.classify_unresolved(blocked)
    assert (group, variables) == ("variables", [("app", "bucket_suffix")])

    todo = StateRecoverGenerator.generate_variables_file(engine, list(found.values()), tmp_path / "variables_to_resolve.tfvars")
    assert todo == 1


def test_value_provided_in_resolve_file_is_used_and_kept(tmp_path):
    make_module_project(tmp_path)
    write(tmp_path / "variables_to_resolve.tfvars", 'app.bucket_suffix = "logs"\n')
    engine, found = scan(tmp_path)
    assert found["module.app.aws_s3_bucket.b"].inferred_id == "prod-logs"

    out = tmp_path / "variables_to_resolve.tfvars"
    assert StateRecoverGenerator.generate_variables_file(engine, list(found.values()), out) == 0
    assert 'app.bucket_suffix = "logs"' in out.read_text(encoding="utf-8")


def test_obsolete_resolve_file_is_removed(tmp_path):
    write(tmp_path / "main.tf", 'resource "aws_s3_bucket" "b" { bucket = "x" }\n')
    out = tmp_path / "variables_to_resolve.tfvars"
    write(out, 'some.var = ""\n')
    engine, found = scan(tmp_path)
    assert StateRecoverGenerator.generate_variables_file(engine, list(found.values()), out) == 0
    assert not out.exists()


def make_random_id_project(root: Path) -> None:
    write(root / "main.tf", '''
variable "prefix" { default = "cpag" }
resource "random_id" "rid" { byte_length = 3 }
locals { name = "${var.prefix}-${random_id.rid.hex}" }
resource "aws_key_pair" "k" { key_name = "${local.name}-key" }
''')


def test_random_id_placeholder_when_value_unknown(tmp_path):
    make_random_id_project(tmp_path)
    _, found = scan(tmp_path)
    key = found["aws_key_pair.k"]
    assert not key.is_resolved
    assert key.inferred_id == "cpag-@RID(:rid)@-key"
    assert StateRecoverGenerator.classify_unresolved(key)[0] == "other"


def test_random_id_value_resolves_names_and_import_id(tmp_path):
    make_random_id_project(tmp_path)
    _, found = scan(tmp_path, random_values={"rid": "a1b2c3"})
    assert found["aws_key_pair.k"].inferred_id == "cpag-a1b2c3-key"
    assert found["random_id.rid"].inferred_id == "obLD"


def test_count_and_for_each_addresses(tmp_path):
    write(tmp_path / "main.tf", '''
resource "aws_s3_bucket" "c" {
  count  = 2
  bucket = "c"
  lifecycle { prevent_destroy = true }
}
resource "aws_s3_bucket" "f" {
  for_each = toset(["a"])
  bucket   = "f"
}
''')
    _, found = scan(tmp_path)
    assert "aws_s3_bucket.c[0]" in found
    assert 'aws_s3_bucket.f["a"]' in found  # for_each is evaluated: one instance per key


def test_count_zero_resources_and_modules_are_ignored(tmp_path):
    write(tmp_path / "main.tf", 'variable "on" { default = false }\n'
                                'resource "aws_vpc" "off" {\n  count = var.on ? 1 : 0\n  cidr_block = "10.0.0.0/16"\n}\n'
                                'resource "aws_s3_bucket" "on" {\n  count = 1\n  bucket = "b"\n}\n'
                                'module "m" {\n  source = "./m"\n  count = var.on ? 1 : 0\n}\n')
    write(tmp_path / "m" / "main.tf", 'resource "aws_subnet" "s" {\n  cidr_block = "10.0.0.0/24"\n}\n')
    engine, found = scan(tmp_path)
    assert list(found) == ["aws_s3_bucket.on[0]"]
    assert set(engine.disabled) == {"aws_vpc.off", "module.m"}


def test_count_depending_on_unknown_value_is_kept(tmp_path):
    write(tmp_path / "main.tf", 'variable "n" {}\nresource "aws_vpc" "v" {\n  count = var.n\n  cidr_block = "x"\n}\n'
                                'resource "aws_subnet" "s" {\n  count = aws_vpc.v[0].id == "" ? 0 : 1\n  cidr_block = "x"\n}\n')
    engine, found = scan(tmp_path)
    assert len(found) == 2 and engine.disabled == []


def test_count_zero_from_module_argument(tmp_path):
    write(tmp_path / "main.tf", 'module "m" {\n  source = "./m"\n  enabled = false\n}\n')
    write(tmp_path / "m" / "main.tf", 'variable "enabled" { default = true }\n'
                                      'resource "aws_vpc" "v" {\n  count = var.enabled ? 1 : 0\n  cidr_block = "x"\n}\n')
    engine, found = scan(tmp_path)
    assert found == {} and engine.disabled == ["module.m.aws_vpc.v"]


def test_module_with_count_has_index_in_address(tmp_path):
    write(tmp_path / "main.tf", 'module "m" {\n  source = "./m"\n  count  = 1\n}\n')
    write(tmp_path / "m" / "main.tf", 'resource "aws_vpc" "v" {\n  cidr_block = "10.0.0.0/16"\n}\n')
    _, found = scan(tmp_path)
    assert "module.m[0].aws_vpc.v" in found


def test_first_instance_of_count_is_computed_with_count_index_zero(tmp_path):
    write(tmp_path / "main.tf", 'variable "cidrs" { default = ["10.0.1.0/24", "10.0.2.0/24"] }\n'
                                'resource "aws_subnet" "s" {\n  count = length(var.cidrs)\n'
                                '  cidr_block = element(var.cidrs, count.index)\n}\n')
    _, found = scan(tmp_path)
    assert "aws_subnet.s[0]" in found and "aws_subnet.s[1]" in found
    assert found["aws_subnet.s[0]"].attr_hints == [("cidr_block", "10.0.1.0/24")]
    assert found["aws_subnet.s[1]"].attr_hints == [("cidr_block", "10.0.2.0/24")]


def test_count_index_result_is_not_copied_to_other_instances():
    from tfstate_recover.models import ResourceInfo
    src = ResourceInfo("aws_subnet", "s", Path("main.tf"), {"count": "3"})
    src.attr_hints, src.uses_count_index, src.is_resolved, src.inferred_id = [("cidr_block", "10.0.1.0/24")], True, True, "x"
    plan = {"resource_changes": [{"mode": "managed", "type": "aws_subnet", "name": "s", "module_address": "",
                                  "address": f"aws_subnet.s[{i}]"} for i in range(3)]}
    out, _ = StateRecoverGenerator.expand_from_plan_json([src], plan)
    assert [r.is_resolved for r in out] == [True, False, False]
    assert out[1].attr_hints == [] and out[0].attr_hints == [("cidr_block", "10.0.1.0/24")]
