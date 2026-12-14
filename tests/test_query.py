# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

from pathlib import Path

from test_cli import run
from tfstate_recover.models import ResourceInfo
from tfstate_recover.query import QUERY_FILE_NAME, queryable_types, region_from_tfvars, render_query_file, write_query_project


def res(rtype, name, resolved=False):
    r = ResourceInfo(rtype, name, Path("main.tf"), {})
    r.is_resolved = resolved
    return r


def test_queryable_types_keeps_unresolved_listable_only():
    resources = [res("aws_vpc", "a"), res("aws_vpc", "b"), res("aws_vpc", "c", resolved=True),
                 res("aws_security_group_rule", "x"), res("random_id", "r")]
    assert {k: len(v) for k, v in queryable_types(resources).items()} == {"aws_vpc": 2}


def test_render_query_file_has_one_list_block_per_type():
    by_type = queryable_types([res("aws_vpc", "a"), res("aws_vpc", "b"), res("aws_subnet", "s")])
    content = render_query_file(by_type, "eu-west-3")
    assert 'region = "eu-west-3"' in content
    assert content.count('list "aws_vpc" "this"') == 1
    assert content.count('list "aws_subnet" "this"') == 1
    assert "#   aws_vpc.a" in content


def test_render_query_file_without_region_asks_to_edit():
    assert "CHANGE_ME" in render_query_file(queryable_types([res("aws_vpc", "a")]), None)


def test_write_query_project_writes_nothing_when_nothing_listable(tmp_path):
    out = tmp_path / "q"
    assert write_query_project([res("aws_vpc", "a", resolved=True), res("random_id", "r")], out, "eu-west-3") == {}
    assert not out.exists()


def test_write_query_project_writes_versions_and_query_file(tmp_path):
    out = tmp_path / "q"
    write_query_project([res("aws_vpc", "a")], out, "eu-west-3")
    assert '">= 6.0"' in (out / "versions.tf").read_text(encoding="utf-8")
    assert (out / QUERY_FILE_NAME).exists()


def test_region_from_tfvars():
    assert region_from_tfvars({"region": '"eu-west-3"'}) == "eu-west-3"
    assert region_from_tfvars({"aws_region": ' "us-east-1" '}) == "us-east-1"
    assert region_from_tfvars({"region": "var.r"}) is None
    assert region_from_tfvars({}) is None


def _project_with_unresolved_vpc(tmp_path):
    (tmp_path / "main.tf").write_text('resource "aws_vpc" "main" {\n  cidr_block = "10.0.0.0/16"\n}\n', encoding="utf-8")
    (tmp_path / "terraform.tfvars").write_text('region = "eu-west-3"\n', encoding="utf-8")


def test_cli_generate_query_default_dir_and_imports_untouched(tmp_path):
    _project_with_unresolved_vpc(tmp_path)
    (tmp_path / "imports.tf").write_text("# hand edited\n", encoding="utf-8")
    proc = run("-d", str(tmp_path), "--generate-query")
    assert proc.returncode == 0, proc.stderr
    assert 'region = "eu-west-3"' in (tmp_path / "recover_query" / QUERY_FILE_NAME).read_text(encoding="utf-8")
    assert (tmp_path / "imports.tf").read_text(encoding="utf-8") == "# hand edited\n"


def test_cli_generate_query_output_dir(tmp_path):
    _project_with_unresolved_vpc(tmp_path)
    out = tmp_path / "elsewhere"
    assert run("-d", str(tmp_path), "--generate-query", "-o", str(out)).returncode == 0
    assert (out / QUERY_FILE_NAME).exists()
    assert not (tmp_path / "recover_query").exists()


def test_types_with_required_config_are_commented_out():
    """'terraform query' fails with 'Missing config block' on a list block lacking its required arguments."""
    content = render_query_file(queryable_types([res("aws_route53_record", "r"), res("aws_vpc", "v")]), "eu-west-3")
    assert '# list "aws_route53_record" "this" {' in content
    assert '#     zone_id = "CHANGE_ME"' in content
    assert '\nlist "aws_vpc" "this" {' in content


def test_render_query_file_pre_fills_resolved_parent_config():
    from tfstate_recover.evaluator import Ref
    lb = res("aws_lb", "main", resolved=True)
    lb.inferred_id = "arn:aws:elasticloadbalancing:eu-west-3:123:loadbalancer/net/my-lb/abc"
    listener = res("aws_lb_listener", "http")
    listener.ref_values = {"load_balancer_arn": Ref((), "aws_lb", "main", None, "arn")}

    content = render_query_file(queryable_types([listener]), "eu-west-3", all_resources=[lb, listener])
    assert 'list "aws_lb_listener" "this" {' in content
    assert f'load_balancer_arn = "{lb.inferred_id}"' in content
    assert '# list "aws_lb_listener"' not in content


# --- terraform query -json: matching ------------------------------------------------------------------------

import json  # noqa: E402

from tfstate_recover.query import apply_query_results, infer_random_ids, load_query_results  # noqa: E402


def event(rtype, obj_id, name=None, tag=None, **attrs):
    ro = {"id": obj_id, "tags": {"Name": tag} if tag else {}, **attrs}
    if name:
        ro["name"] = name
    return {"type": "list_resource_found", "list_resource_found": {
        "resource_type": rtype, "display_name": name or tag or obj_id, "identity": {"id": obj_id}, "resource_object": ro}}


def query_file(tmp_path, *events):
    path = tmp_path / "query.json"
    path.write_text("\n".join(json.dumps(e) for e in (({"type": "version"},) + events)) + "\nnot json\n", encoding="utf-8")
    return load_query_results(path)


def named(rtype, rname, **hints):
    r = res(rtype, rname)
    r.name_hints = list(hints.items())
    return r


def test_load_query_results_keeps_found_objects_only(tmp_path):
    found = query_file(tmp_path, event("aws_vpc", "vpc-1", tag="x"))
    assert list(found) == ["aws_vpc"] and found["aws_vpc"][0]["resource_object"]["id"] == "vpc-1"


def test_single_exact_match_is_resolved(tmp_path):
    found = query_file(tmp_path, event("aws_vpc", "vpc-1", tag="app-vpc"), event("aws_vpc", "vpc-2", tag="other"))
    r = named("aws_vpc", "main", **{"tags.Name": "app-vpc"})
    assert apply_query_results([r], found) == {"resolved": 1, "ambiguous": 0, "not_found": 0}
    assert (r.is_resolved, r.inferred_id) == (True, "vpc-1")


def test_several_matches_are_listed_not_chosen(tmp_path):
    found = query_file(tmp_path, event("aws_security_group", "sg-1", name="app-1"), event("aws_security_group", "sg-2", name="app-2"))
    r = named("aws_security_group", "web", name_prefix="app-")
    assert apply_query_results([r], found)["ambiguous"] == 1
    assert not r.is_resolved and len(r.query_candidates) == 2


def test_object_claimed_by_two_resources_is_not_resolved(tmp_path):
    found = query_file(tmp_path, event("aws_subnet", "subnet-1", tag="same"))
    a, b = named("aws_subnet", "a", **{"tags.Name": "same"}), named("aws_subnet", "b", **{"tags.Name": "same"})
    assert apply_query_results([a, b], found)["resolved"] == 0
    assert not a.is_resolved and not b.is_resolved


def test_exact_name_beats_prefix_of_another_resource(tmp_path):
    found = query_file(tmp_path, event("aws_security_group", "sg-1", name="app-db"))
    exact, prefix = named("aws_security_group", "a", name="app-db"), named("aws_security_group", "b", name_prefix="app-")
    apply_query_results([exact, prefix], found)
    assert exact.is_resolved and exact.inferred_id == "sg-1" and not prefix.is_resolved


def test_nothing_found(tmp_path):
    r = named("aws_vpc", "main", **{"tags.Name": "app-vpc"})
    assert apply_query_results([r], query_file(tmp_path))["not_found"] == 1


def test_random_id_is_deduced_from_names(tmp_path):
    rid = res("random_id", "rid")
    rid.raw_attributes = {"byte_length": "3"}
    bucket = named("aws_s3_bucket", "b", bucket="app-@RID(:rid)@-data")
    found = query_file(tmp_path, event("aws_s3_bucket", "app-a1b2c3-data", name="app-a1b2c3-data"))
    inferred, conflicts = infer_random_ids([rid, bucket], found, {})
    assert inferred == {"random_id.rid": "a1b2c3"} and conflicts == {}


def test_random_id_conflict_is_reported_not_used(tmp_path):
    bucket = named("aws_s3_bucket", "b", bucket="app-@RID(:rid)@-data")
    found = query_file(tmp_path, event("aws_s3_bucket", "1", name="app-a1b2c3-data"), event("aws_s3_bucket", "2", name="app-d4e5f6-data"))
    inferred, conflicts = infer_random_ids([bucket], found, {})
    assert inferred == {} and conflicts == {"random_id.rid": ["a1b2c3", "d4e5f6"]}


def test_cli_query_results_resolves_unresolved_resource(tmp_path):
    (tmp_path / "main.tf").write_text('resource "aws_security_group" "web" {\n  name_prefix = "app-"\n}\n', encoding="utf-8")
    (tmp_path / "q.json").write_text(json.dumps(event("aws_security_group", "sg-1", name="app-123")) + "\n", encoding="utf-8")
    proc = run("-d", str(tmp_path), "--generate-imports", "--query-results", str(tmp_path / "q.json"), "-o", str(tmp_path / "out.tf"))
    assert proc.returncode == 0, proc.stderr
    assert 'id = "sg-1"' in (tmp_path / "out.tf").read_text(encoding="utf-8")


def test_cli_query_results_missing_file(tmp_path):
    (tmp_path / "main.tf").write_text('resource "aws_vpc" "main" {}\n', encoding="utf-8")
    assert run("-d", str(tmp_path), "--generate-imports", "--query-results", str(tmp_path / "nope.json")).returncode == 1


def test_generate_imports_keeps_previous_file_as_dated_backup(basic_dir):
    imports = basic_dir / "imports.tf"
    imports.write_text("# hand edited\n", encoding="utf-8")
    assert run("-d", str(basic_dir), "--generate-imports").returncode == 0
    backups = list(basic_dir.glob("imports.tf.bak.*"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "# hand edited\n"
    assert "# hand edited" not in imports.read_text(encoding="utf-8")


def test_generate_imports_makes_no_backup_when_nothing_changed(basic_dir):
    assert run("-d", str(basic_dir), "--generate-imports").returncode == 0
    assert run("-d", str(basic_dir), "--generate-imports").returncode == 0
    assert not list(basic_dir.glob("imports.tf.bak.*"))


def test_write_recover_tfvars_writes_once_and_keeps_existing(tmp_path):
    from tfstate_recover.query import write_recover_tfvars
    path = tmp_path / "recover.tfvars"
    assert write_recover_tfvars({"module.a.random_id.rid": "a1b2c3"}, path) == ["random_id_rid"]
    assert 'random_id_rid = "a1b2c3"' in path.read_text(encoding="utf-8")
    assert write_recover_tfvars({"module.a.random_id.rid": "ffffff"}, path) == []
    assert path.read_text(encoding="utf-8").count("random_id_rid") == 1


def test_write_recover_tfvars_skips_ambiguous_names(tmp_path):
    from tfstate_recover.query import write_recover_tfvars
    path = tmp_path / "recover.tfvars"
    assert write_recover_tfvars({"module.a.random_id.rid": "a1b2c3", "module.b.random_id.rid": "d4e5f6"}, path) == []
    assert not path.exists()


def test_generate_imports_reports_new_ids_since_previous_file(basic_dir):
    (basic_dir / "imports.tf").write_text('import {\n  to = aws_s3_bucket.data_bucket\n  id = "superapp-prod-data"\n}\n', encoding="utf-8")
    out = run("-d", str(basic_dir), "--generate-imports").stdout
    assert "Compared with the previous imports.tf: 1 resolved ->" in out
    assert "new ID(s)" in out


def test_cli_query_results_saves_deduced_random_id_in_tfvars(tmp_path):
    (tmp_path / "main.tf").write_text('resource "random_id" "rid" {\n  byte_length = 3\n}\n\n'
                                      'resource "aws_s3_bucket" "b" {\n  bucket = "app-${random_id.rid.hex}-data"\n}\n', encoding="utf-8")
    (tmp_path / "q.json").write_text(json.dumps(event("aws_s3_bucket", "app-a1b2c3-data", name="app-a1b2c3-data")) + "\n", encoding="utf-8")
    assert run("-d", str(tmp_path), "--generate-imports", "--query-results", str(tmp_path / "q.json")).returncode == 0
    assert 'random_id_rid = "a1b2c3"' in (tmp_path / "recover.tfvars").read_text(encoding="utf-8")


def test_next_steps_follow_what_was_resolved(basic_dir):
    (basic_dir / "imports.tf").write_text("# empty\n", encoding="utf-8")
    out = run("-d", str(basic_dir), "--generate-imports").stdout
    assert "new ID(s) were resolved" in out
    again = run("-d", str(basic_dir), "--generate-imports").stdout
    assert "new ID(s) were resolved" not in again


def test_next_steps_propose_query_when_ids_remain_unresolved(tmp_path):
    (tmp_path / "main.tf").write_text('resource "aws_vpc" "main" {\n  cidr_block = "10.0.0.0/16"\n}\n', encoding="utf-8")
    assert "--generate-query" in run("-d", str(tmp_path), "--generate-imports").stdout


def vpc_obj(obj_id, cidr, name):
    ro = {"id": obj_id, "cidr_block": cidr, "tags": {"Name": name}}
    return {"type": "list_resource_found", "list_resource_found": {
        "resource_type": "aws_vpc", "display_name": name, "identity": {"id": obj_id}, "resource_object": ro}}


def child(rtype, obj_id, vpc_id, name="n"):
    return {"type": "list_resource_found", "list_resource_found": {
        "resource_type": rtype, "display_name": name, "identity": {"id": obj_id},
        "resource_object": {"id": obj_id, "vpc_id": vpc_id, "tags": {"Name": name}}}}


def test_cidr_block_tells_the_vpc_apart(tmp_path):
    found = query_file(tmp_path, vpc_obj("vpc-1", "10.1.0.0/16", "a"), vpc_obj("vpc-2", "10.2.0.0/16", "b"))
    vpc = named("aws_vpc", "this")
    vpc.attr_hints = [("cidr_block", "10.1.0.0/16")]
    assert apply_query_results([vpc], found)["resolved"] == 1 and vpc.inferred_id == "vpc-1"


def test_objects_of_the_resolved_vpc_only(tmp_path):
    found = query_file(tmp_path, vpc_obj("vpc-1", "10.1.0.0/16", "a"), vpc_obj("vpc-2", "10.2.0.0/16", "b"),
                       child("aws_internet_gateway", "igw-1", "vpc-1"), child("aws_internet_gateway", "igw-2", "vpc-2"))
    vpc = named("aws_vpc", "this")
    vpc.attr_hints = [("cidr_block", "10.1.0.0/16")]
    igw = named("aws_internet_gateway", "this")
    igw.raw_attributes = {"vpc_id": "local.vpc_id"}
    assert apply_query_results([vpc, igw], found)["resolved"] == 2
    assert igw.inferred_id == "igw-1"


def test_lb_listener_matched_by_load_balancer_arn_and_port(tmp_path):
    lb_arn = "arn:aws:elasticloadbalancing:eu-west-3:123456789012:loadbalancer/app/my-lb/123456"
    lis_arn_1 = f"{lb_arn}/listener/1"
    lis_arn_2 = f"{lb_arn}/listener/2"
    obj1 = {"type": "list_resource_found", "list_resource_found": {
        "resource_type": "aws_lb_listener", "display_name": lis_arn_1, "identity": {"arn": lis_arn_1},
        "resource_object": {"id": lis_arn_1, "arn": lis_arn_1, "load_balancer_arn": lb_arn, "port": 8443, "protocol": "HTTPS"}}}
    obj2 = {"type": "list_resource_found", "list_resource_found": {
        "resource_type": "aws_lb_listener", "display_name": lis_arn_2, "identity": {"arn": lis_arn_2},
        "resource_object": {"id": lis_arn_2, "arn": lis_arn_2, "load_balancer_arn": lb_arn, "port": 443, "protocol": "HTTPS"}}}
    found = query_file(tmp_path, obj1, obj2)

    lb = named("aws_lb", "this")
    lb.inferred_id, lb.is_resolved = lb_arn, True

    lis = named("aws_lb_listener", "api")
    lis.raw_attributes = {"load_balancer_arn": "aws_lb.this.arn", "port": "8443"}
    lis.attr_hints = [("port", "8443")]

    stats = apply_query_results([lb, lis], found)
    assert stats["resolved"] == 1
    assert lis.inferred_id == lis_arn_1
    assert lis.is_resolved


def test_different_strong_attribute_rules_an_object_out(tmp_path):
    found = query_file(tmp_path, vpc_obj("vpc-1", "10.2.0.0/16", "same-name"))
    vpc = named("aws_vpc", "this", **{"tags.Name": "same-name"})
    vpc.attr_hints = [("cidr_block", "10.1.0.0/16")]
    assert apply_query_results([vpc], found)["not_found"] == 1 and not vpc.is_resolved


def test_rds_cluster_parameter_group_resolved_from_cluster(tmp_path):
    cpg_name = "tfe-database-cluster-parameter-group-20260513"
    cluster_obj = {"type": "list_resource_found", "list_resource_found": {
        "resource_type": "aws_rds_cluster", "display_name": "my-cluster", "identity": {"cluster_identifier": "my-cluster"},
        "resource_object": {"id": "my-cluster", "db_cluster_parameter_group_name": cpg_name}}}
    found = query_file(tmp_path, cluster_obj)

    cpg = named("aws_rds_cluster_parameter_group", "this")
    stats = apply_query_results([cpg], found)
    assert stats["resolved"] == 1
    assert cpg.is_resolved and cpg.inferred_id == cpg_name


def test_vpc_scope_leaves_several_objects_listed_not_chosen(tmp_path):
    found = query_file(tmp_path, vpc_obj("vpc-1", "10.1.0.0/16", "a"),
                       child("aws_subnet", "subnet-1", "vpc-1"), child("aws_subnet", "subnet-2", "vpc-1"))
    vpc = named("aws_vpc", "this")
    vpc.attr_hints = [("cidr_block", "10.1.0.0/16")]
    subnet = named("aws_subnet", "public")
    subnet.raw_attributes = {"vpc_id": "local.vpc_id"}
    apply_query_results([vpc, subnet], found)
    assert not subnet.is_resolved and len(subnet.query_candidates) == 2


def obj(rtype, obj_id, **attrs):
    ro = {"id": obj_id, **attrs}
    return {"type": "list_resource_found", "list_resource_found": {
        "resource_type": rtype, "display_name": obj_id, "identity": {"id": obj_id}, "resource_object": ro}}


def test_relation_resolves_a_dependant_of_a_resolved_resource(tmp_path):
    found = query_file(tmp_path, obj("aws_rds_cluster", "c1", cluster_identifier="c1"),
                       obj("aws_rds_cluster_instance", "i1", cluster_identifier="c1"),
                       obj("aws_rds_cluster_instance", "i2", cluster_identifier="other"))
    cluster = named("aws_rds_cluster", "this", cluster_identifier="c1")
    inst = named("aws_rds_cluster_instance", "this")
    inst.raw_attributes = {"cluster_identifier": "aws_rds_cluster.this.id"}
    assert apply_query_results([cluster, inst], found)["resolved"] == 2
    assert inst.inferred_id == "i1"


def test_relation_is_chained_over_several_levels(tmp_path):
    found = query_file(tmp_path, vpc_obj("vpc-1", "10.1.0.0/16", "a"), vpc_obj("vpc-2", "10.2.0.0/16", "b"),
                       child("aws_subnet", "subnet-1", "vpc-1"), child("aws_subnet", "subnet-2", "vpc-2"),
                       obj("aws_nat_gateway", "nat-1", subnet_id="subnet-1"), obj("aws_nat_gateway", "nat-2", subnet_id="subnet-2"))
    vpc = named("aws_vpc", "this")
    vpc.attr_hints = [("cidr_block", "10.1.0.0/16")]
    subnet = named("aws_subnet", "s")
    subnet.raw_attributes = {"vpc_id": "local.vpc_id"}
    nat = named("aws_nat_gateway", "n")
    nat.raw_attributes = {"subnet_id": "aws_subnet.s.id"}
    assert apply_query_results([vpc, subnet, nat], found)["resolved"] == 3
    assert (subnet.inferred_id, nat.inferred_id) == ("subnet-1", "nat-1")


def test_relation_without_resolved_parent_does_not_guess(tmp_path):
    found = query_file(tmp_path, child("aws_subnet", "subnet-1", "vpc-1"))
    subnet = named("aws_subnet", "s")
    subnet.raw_attributes = {"vpc_id": "local.vpc_id"}
    assert apply_query_results([subnet], found)["resolved"] == 0 and not subnet.is_resolved


def rtb(obj_id, vpc_id, **route):
    ro = {"id": obj_id, "vpc_id": vpc_id, "route": [{"gateway_id": "", "nat_gateway_id": "", **route}]}
    return {"type": "list_resource_found", "list_resource_found": {
        "resource_type": "aws_route_table", "display_name": obj_id, "identity": {"id": obj_id}, "resource_object": ro}}


def test_route_table_is_found_by_the_gateway_its_route_points_to(tmp_path):
    found = query_file(tmp_path, obj("aws_internet_gateway", "igw-1", vpc_id="vpc-1"),
                       rtb("rtb-pub", "vpc-1", gateway_id="igw-1"), rtb("rtb-other", "vpc-1", gateway_id="igw-9"))
    igw = named("aws_internet_gateway", "this")
    igw.inferred_id, igw.is_resolved = "igw-1", True
    table = named("aws_route_table", "public")
    route = named("aws_route", "to_igw")
    route.raw_attributes = {"route_table_id": "aws_route_table.public[0].id", "gateway_id": "aws_internet_gateway.this[0].id"}
    assert apply_query_results([igw, table, route], found)["resolved"] == 1
    assert table.inferred_id == "rtb-pub"


def test_route_table_with_unresolved_gateway_is_not_guessed(tmp_path):
    found = query_file(tmp_path, rtb("rtb-a", "vpc-1", gateway_id="igw-1"), rtb("rtb-b", "vpc-1", gateway_id="igw-2"))
    igw, table, route = named("aws_internet_gateway", "this"), named("aws_route_table", "public"), named("aws_route", "to_igw")
    route.raw_attributes = {"route_table_id": "aws_route_table.public[0].id", "gateway_id": "aws_internet_gateway.this[0].id"}
    assert apply_query_results([igw, table, route], found)["resolved"] == 0 and not table.is_resolved


def test_default_vpc_resources_resolved_from_vpc_object(tmp_path):
    found = query_file(tmp_path, obj("aws_vpc", "vpc-100", cidr_block="10.0.0.0/16",
                                     default_network_acl_id="acl-123",
                                     default_route_table_id="rtb-456",
                                     default_security_group_id="sg-789"))
    vpc = named("aws_vpc", "this")
    vpc.attr_hints = [("cidr_block", "10.0.0.0/16")]
    nacl = named("aws_default_network_acl", "this")
    drt = named("aws_default_route_table", "default")
    dsg = named("aws_default_security_group", "this")
    assert apply_query_results([vpc, nacl, drt, dsg], found)["resolved"] == 4
    assert (nacl.inferred_id, drt.inferred_id, dsg.inferred_id) == ("acl-123", "rtb-456", "sg-789")


def test_eip_resolved_from_nat_gateway_allocation_id(tmp_path):
    found = query_file(tmp_path, obj("aws_nat_gateway", "nat-100", allocation_id="eipalloc-999", name="my-nat"))
    nat = named("aws_nat_gateway", "this", name="my-nat")
    eip = named("aws_eip", "nat")
    assert apply_query_results([nat, eip], found)["resolved"] == 2
    assert (nat.inferred_id, eip.inferred_id) == ("nat-100", "eipalloc-999")

def test_indexed_relation_resolves_multi_az_nat_gateways(tmp_path):
    from tfstate_recover.engine import Scope
    scope = Scope()
    sub0 = res("aws_subnet", "public", resolved=True)
    sub0.instance_key = "0"
    sub0.inferred_id = "subnet-0000"
    sub1 = res("aws_subnet", "public", resolved=True)
    sub1.instance_key = "1"
    sub1.inferred_id = "subnet-1111"

    nat0 = named("aws_nat_gateway", "this", **{"tags.Name": "natgw"})
    nat0.instance_key = "0"
    nat0.scope = scope
    nat0.raw_attributes = {"subnet_id": "element(aws_subnet.public[*].id, count.index)"}

    nat1 = named("aws_nat_gateway", "this", **{"tags.Name": "natgw"})
    nat1.instance_key = "1"
    nat1.scope = scope
    nat1.raw_attributes = {"subnet_id": "element(aws_subnet.public[*].id, count.index)"}

    found = query_file(
        tmp_path,
        event("aws_nat_gateway", "nat-0000", tag="natgw", subnet_id="subnet-0000"),
        event("aws_nat_gateway", "nat-1111", tag="natgw", subnet_id="subnet-1111"),
    )
    apply_query_results([sub0, sub1, nat0, nat1], found)
    assert nat0.is_resolved and nat0.inferred_id == "nat-0000"
    assert nat1.is_resolved and nat1.inferred_id == "nat-1111"
