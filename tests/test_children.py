# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

from pathlib import Path

from tfstate_recover.children import resolve_children
from tfstate_recover.engine import StateRecoverEngine
from tfstate_recover.evaluator import Unknown, evaluate_expression
from tfstate_recover.generator import StateRecoverGenerator
from tfstate_recover.models import ResourceInfo
from tfstate_recover.typedefs import apply_type


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def scan(directory: Path):
    return {r.address: r for r in StateRecoverEngine(directory).scan()}


# ---- region of the provider, data.aws_region / aws_partition ----------------------------------------------

def test_region_of_the_provider_gives_data_aws_region(tmp_path):
    write(tmp_path / "main.tf", '''
variable "region" { default = "eu-west-3" }
provider "aws" { region = var.region }
data "aws_region" "current" {}
data "aws_partition" "current" {}
resource "aws_iam_role" "r" { name = "p-${data.aws_region.current.name}-role" }
resource "aws_iam_role" "q" { name = "arn:${data.aws_partition.current.partition}:x" }
''')
    found = scan(tmp_path)
    assert found["aws_iam_role.r"].inferred_id == "p-eu-west-3-role"
    assert found["aws_iam_role.q"].inferred_id == "arn:aws:x"


def test_region_is_inherited_by_modules_without_providers_argument(tmp_path):
    write(tmp_path / "main.tf", 'provider "aws" { region = "eu-west-3" }\nmodule "m" { source = "./m" }\n')
    write(tmp_path / "m" / "main.tf", 'data "aws_region" "current" {}\n'
                                      'resource "aws_iam_role" "r" { name = data.aws_region.current.name }\n')
    assert scan(tmp_path)["module.m.aws_iam_role.r"].inferred_id == "eu-west-3"


def test_without_provider_region_the_name_stays_unknown(tmp_path):
    write(tmp_path / "main.tf", 'data "aws_region" "current" {}\n'
                                'resource "aws_iam_role" "r" { name = data.aws_region.current.name }\n')
    assert not scan(tmp_path)["aws_iam_role.r"].is_resolved


def test_aliased_provider_is_not_the_default_region(tmp_path):
    write(tmp_path / "main.tf", 'provider "aws" {\n  alias  = "other"\n  region = "us-east-1"\n}\n'
                                'data "aws_region" "current" {}\n'
                                'resource "aws_iam_role" "r" { name = data.aws_region.current.name }\n')
    assert not scan(tmp_path)["aws_iam_role.r"].is_resolved


# ---- for_each evaluated -------------------------------------------------------------------------------------

S3_MODULE = '''
variable "buckets" {}
locals {
  enabled = { for k, v in var.buckets : k => v if v != null && try(v.create, false) == true }
}
resource "aws_s3_bucket" "s3" {
  for_each = local.enabled
  bucket   = "p-${each.value.bucket_name}"
}
resource "aws_s3_bucket_versioning" "v" {
  for_each = local.enabled
  bucket   = aws_s3_bucket.s3[each.key].id
}
resource "aws_s3_bucket_public_access_block" "pab" {
  for_each = local.enabled
  bucket   = aws_s3_bucket.s3[each.key].id
}
'''


def make_s3_project(root: Path, create: str = "") -> None:
    write(root / "main.tf", 'module "s3" {\n  source  = "./s3"\n  buckets = {\n'
                            f'    a = {{ bucket_name = "one"{create} }}\n    b = {{ bucket_name = "two"{create} }}\n  }}\n}}\n')
    write(root / "s3" / "main.tf", S3_MODULE)


def test_for_each_over_a_for_expression_gives_one_instance_per_key(tmp_path):
    make_s3_project(tmp_path, ", create = true")
    found = scan(tmp_path)
    assert found['module.s3.aws_s3_bucket.s3["a"]'].inferred_id == "p-one"
    assert found['module.s3.aws_s3_bucket.s3["b"]'].inferred_id == "p-two"
    assert not any("<KEY>" in a for a in found)


def test_for_each_filtered_out_leaves_no_instance(tmp_path):
    make_s3_project(tmp_path)  # 'create' is missing: try(v.create, false) == true is false for every bucket
    assert scan(tmp_path) == {}


def test_for_each_unknown_keeps_a_single_key_placeholder(tmp_path):
    write(tmp_path / "main.tf", 'resource "aws_s3_bucket" "b" {\n  for_each = var.unknown\n  bucket = each.key\n}\n')
    assert 'aws_s3_bucket.b["<KEY>"]' in scan(tmp_path)


def test_optional_default_applies_to_the_variable_type(tmp_path):
    write(tmp_path / "main.tf", 'module "s3" {\n  source = "./s3"\n  buckets = { a = { bucket_name = "one" } }\n}\n')
    write(tmp_path / "s3" / "main.tf", '''
variable "buckets" {
  type = map(object({
    bucket_name = string
    create      = optional(bool, true)
  }))
}
locals { enabled = { for k, v in var.buckets : k => v if v.create == true } }
resource "aws_s3_bucket" "s3" {
  for_each = local.enabled
  bucket   = "p-${each.value.bucket_name}"
}
''')
    assert scan(tmp_path)['module.s3.aws_s3_bucket.s3["a"]'].inferred_id == "p-one"


def test_apply_type_fills_optional_defaults_and_nulls():
    env = type("E", (), {"bindings": {}})()
    typ = "object({ a = optional(bool, true), b = optional(string), c = string })"
    assert apply_type({"c": "x"}, typ, env) == {"a": True, "b": None, "c": "x"}
    assert apply_type({"a": False, "c": "x"}, typ, env)["a"] is False


# ---- children -----------------------------------------------------------------------------------------------

def test_s3_children_take_the_import_id_of_their_bucket(tmp_path):
    make_s3_project(tmp_path, ", create = true")
    engine = StateRecoverEngine(tmp_path)
    resources = engine.scan()
    assert resolve_children(resources)["resolved"] == 4
    found = {r.address: r for r in resources}
    child = found['module.s3.aws_s3_bucket_versioning.v["a"]']
    assert child.inferred_id == "p-one" and child.is_resolved
    assert "aws_s3_bucket.s3" in child.id_source
    assert found['module.s3.aws_s3_bucket_public_access_block.pab["b"]'].inferred_id == "p-two"


def test_child_waits_for_an_unresolved_parent(tmp_path):
    write(tmp_path / "main.tf", 'resource "aws_s3_bucket" "b" { bucket = var.missing }\n'
                                'resource "aws_s3_bucket_versioning" "v" { bucket = aws_s3_bucket.b.id }\n')
    resources = StateRecoverEngine(tmp_path).scan()
    assert resolve_children(resources)["resolved"] == 0
    child = next(r for r in resources if r.resource_type == "aws_s3_bucket_versioning")
    assert not child.is_resolved
    assert StateRecoverGenerator.classify_unresolved(child)[1].startswith("child resource")


def test_child_follows_the_key_of_its_parent(tmp_path):
    make_s3_project(tmp_path, ", create = true")
    resources = StateRecoverEngine(tmp_path).scan()
    bucket_a = next(r for r in resources if r.address == 'module.s3.aws_s3_bucket.s3["a"]')
    bucket_a.is_resolved, bucket_a.inferred_id = True, "chosen-by-hand"
    resolve_children(resources)
    found = {r.address: r for r in resources}
    assert found['module.s3.aws_s3_bucket_versioning.v["a"]'].inferred_id == "chosen-by-hand"
    assert found['module.s3.aws_s3_bucket_versioning.v["b"]'].inferred_id == "p-two"


def test_role_policy_attachment_is_role_slash_policy_arn(tmp_path):
    write(tmp_path / "main.tf", '''
resource "aws_iam_role" "r" { name = "the-role" }
resource "aws_iam_policy" "p" { name = "the-policy" }
resource "aws_iam_role_policy_attachment" "a" {
  role       = aws_iam_role.r.name
  policy_arn = aws_iam_policy.p.arn
}
resource "aws_iam_role_policy_attachment" "ssm" {
  role       = aws_iam_role.r.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/Managed"
}
provider "aws" { region = "eu-west-3" }
data "aws_partition" "current" {}
''')
    resources = StateRecoverEngine(tmp_path).scan()
    policy = next(r for r in resources if r.resource_type == "aws_iam_policy")
    assert not policy.is_resolved and policy.import_id_note  # its import ID is the ARN, not the name
    resolve_children(resources)
    found = {r.address: r for r in resources}
    assert found["aws_iam_role_policy_attachment.ssm"].inferred_id == "the-role/arn:aws:iam::aws:policy/Managed"
    assert not found["aws_iam_role_policy_attachment.a"].is_resolved  # waits for the policy ARN
    policy.is_resolved, policy.inferred_id = True, "arn:aws:iam::1:policy/the-policy"
    resolve_children(resources)
    assert found["aws_iam_role_policy_attachment.a"].inferred_id == "the-role/arn:aws:iam::1:policy/the-policy"


def test_names_that_are_not_import_ids_are_not_used_as_ids(tmp_path):
    write(tmp_path / "main.tf", 'resource "aws_lb" "l" { name = "my-lb" }\n'
                                'resource "aws_security_group" "g" { name = "my-sg" }\n'
                                'resource "aws_iam_role" "r" { name = "my-role" }\n')
    found = scan(tmp_path)
    assert not found["aws_lb.l"].is_resolved and not found["aws_security_group.g"].is_resolved
    assert found["aws_lb.l"].name_hints == [("name", "my-lb")]  # still a hint for terraform query
    assert found["aws_iam_role.r"].is_resolved


def test_route_table_association_composite_id(tmp_path):
    write(tmp_path / "main.tf", '''
resource "aws_subnet" "s" { id = "subnet-123" }
resource "aws_route_table" "rt" { id = "rtb-456" }
resource "aws_route_table_association" "a" {
  subnet_id      = aws_subnet.s.id
  route_table_id = aws_route_table.rt.id
}
''')
    resources = StateRecoverEngine(tmp_path).scan()
    sub = next(r for r in resources if r.resource_type == "aws_subnet")
    rt = next(r for r in resources if r.resource_type == "aws_route_table")
    sub.is_resolved, sub.inferred_id = True, "subnet-123"
    rt.is_resolved, rt.inferred_id = True, "rtb-456"
    assert resolve_children(resources)["resolved"] == 1
    assoc = next(r for r in resources if r.resource_type == "aws_route_table_association")
    assert assoc.is_resolved and assoc.inferred_id == "subnet-123/rtb-456"


def test_route_composite_id(tmp_path):
    write(tmp_path / "main.tf", '''
resource "aws_route_table" "rt" { id = "rtb-456" }
resource "aws_route" "r" {
  route_table_id         = aws_route_table.rt.id
  destination_cidr_block = "0.0.0.0/0"
}
''')
    resources = StateRecoverEngine(tmp_path).scan()
    rt = next(r for r in resources if r.resource_type == "aws_route_table")
    rt.is_resolved, rt.inferred_id = True, "rtb-456"
    assert resolve_children(resources)["resolved"] == 1
    route = next(r for r in resources if r.resource_type == "aws_route")
    assert route.is_resolved and route.inferred_id == "rtb-456_0.0.0.0/0"


def test_secretsmanager_secret_version_composite_id(tmp_path):
    write(tmp_path / "main.tf", '''
resource "aws_secretsmanager_secret" "s" { name = "my-secret" }
resource "aws_secretsmanager_secret_version" "v" {
  secret_id = aws_secretsmanager_secret.s.id
}
''')
    resources = StateRecoverEngine(tmp_path).scan()
    sec = next(r for r in resources if r.resource_type == "aws_secretsmanager_secret")
    sec.is_resolved, sec.inferred_id = True, "arn:aws:secretsmanager:eu-west-3:123:secret:my-secret-abc"
    assert resolve_children(resources)["resolved"] == 1
    ver = next(r for r in resources if r.resource_type == "aws_secretsmanager_secret_version")
    assert ver.is_resolved and ver.inferred_id == "arn:aws:secretsmanager:eu-west-3:123:secret:my-secret-abc|AWSCURRENT"


def test_route53_record_composite_id(tmp_path):
    write(tmp_path / "main.tf", '''
resource "aws_route53_record" "rec" {
  zone_id = "Z1234567890ABC"
  name    = "app.example.com"
  type    = "A"
}
resource "aws_route53_record" "failover" {
  zone_id        = "Z1234567890ABC"
  name           = "app.example.com"
  type           = "A"
  set_identifier = "PRIMARY"
}
''')
    resources = StateRecoverEngine(tmp_path).scan()
    assert resolve_children(resources)["resolved"] == 2
    rec = next(r for r in resources if r.resource_name == "rec")
    failover = next(r for r in resources if r.resource_name == "failover")
    assert rec.is_resolved and rec.inferred_id == "Z1234567890ABC_app.example.com_A"
    assert failover.is_resolved and failover.inferred_id == "Z1234567890ABC_app.example.com_A_PRIMARY"


def test_security_group_rule_composite_id(tmp_path):
    write(tmp_path / "main.tf", '''
resource "aws_security_group" "sg" { name = "my-sg" }
resource "aws_security_group_rule" "ingress_cidr" {
  security_group_id = aws_security_group.sg.id
  type              = "ingress"
  protocol          = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_blocks       = ["0.0.0.0/0"]
}
resource "aws_security_group_rule" "egress_all" {
  security_group_id = aws_security_group.sg.id
  type              = "egress"
  protocol          = "-1"
  from_port         = 0
  to_port           = 0
  cidr_blocks       = ["0.0.0.0/0"]
}
''')
    resources = StateRecoverEngine(tmp_path).scan()
    sg = next(r for r in resources if r.resource_type == "aws_security_group")
    sg.is_resolved, sg.inferred_id = True, "sg-123456"
    assert resolve_children(resources)["resolved"] == 2
    r_in = next(r for r in resources if r.resource_name == "ingress_cidr")
    r_eg = next(r for r in resources if r.resource_name == "egress_all")
    assert r_in.is_resolved and r_in.inferred_id == "sg-123456_ingress_tcp_443_443_0.0.0.0/0"
    assert r_eg.is_resolved and r_eg.inferred_id == "sg-123456_egress_all_0_0_0.0.0.0/0"


def test_security_group_rule_id_joins_every_cidr(tmp_path):
    write(tmp_path / "main.tf", '''
resource "aws_security_group" "sg" { name = "my-sg" }
resource "aws_security_group_rule" "multi" {
  security_group_id = aws_security_group.sg.id
  type              = "ingress"
  protocol          = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_blocks       = ["10.1.255.0/24", "10.1.254.0/24", "10.1.253.0/24"]
}
''')
    resources = StateRecoverEngine(tmp_path).scan()
    sg = next(r for r in resources if r.resource_type == "aws_security_group")
    sg.is_resolved, sg.inferred_id = True, "sg-123456"
    resolve_children(resources)
    rule = next(r for r in resources if r.resource_name == "multi")
    assert rule.inferred_id == "sg-123456_ingress_tcp_443_443_10.1.255.0/24_10.1.254.0/24_10.1.253.0/24"


# ---- evaluator: references keep their target ----------------------------------------------------------------

def test_reference_to_unresolved_resource_stays_unknown_in_conditions():
    class Env:
        def var(self, name):
            return Unknown({("var", "", name)})

    assert isinstance(evaluate_expression("aws_vpc.v.id == null", Env()), Unknown)


# ---- --from-plan with for_each already evaluated by the scan ------------------------------------------------

def _plan(*addresses):
    out = []
    for addr, key in addresses:
        out.append({"mode": "managed", "type": "aws_s3_bucket", "name": "s3", "module_address": "",
                    "address": addr, "index": key})
    return {"resource_changes": out}


def _bucket(key, resolved=True):
    r = ResourceInfo("aws_s3_bucket", "s3", Path("main.tf"), {"for_each": "x"})
    r.instance_key, r.is_resolved, r.inferred_id = key, resolved, f"id-{key}"
    return r


def test_from_plan_matches_scanned_for_each_instances_by_key():
    plan = _plan(('aws_s3_bucket.s3["b"]', "b"), ('aws_s3_bucket.s3["a"]', "a"))
    out, unmatched = StateRecoverGenerator.expand_from_plan_json([_bucket("a"), _bucket("b")], plan)
    assert [(r.address, r.inferred_id) for r in out] == [('aws_s3_bucket.s3["b"]', "id-b"), ('aws_s3_bucket.s3["a"]', "id-a")]
    assert unmatched == []


def test_from_plan_does_not_reuse_the_id_of_another_key():
    plan = _plan(('aws_s3_bucket.s3["z"]', "z"))
    out, _ = StateRecoverGenerator.expand_from_plan_json([_bucket("a")], plan)
    assert not out[0].is_resolved and out[0].address == 'aws_s3_bucket.s3["z"]'
