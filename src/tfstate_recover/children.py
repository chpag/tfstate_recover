# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

"""
Child resources: their import ID is built from the resource they point to.

aws_s3_bucket_versioning.x has bucket = aws_s3_bucket.s3["a"].id: its import ID is the one of that bucket.
aws_iam_role_policy_attachment is imported as '<role>/<policy arn>'. The formats used here are the ones found in the
'terraform query' output or in the identity schema of the AWS provider (see constants.py): none is a guess.
"""

from typing import Dict, List, Optional

from .constants import COMPOSITE_IMPORT_ID, IMPORT_ID_OF_PARENT
from .engine import StateRecoverEngine
from .evaluator import Ref, Unknown, evaluate_expression
from .models import ResourceInfo

SOURCE = "built from"


def find_parent(child: ResourceInfo, ref: Ref, resources: List[ResourceInfo]) -> Optional[ResourceInfo]:
    """The instance of the resource a reference points to (same module only: a reference never leaves its module)."""
    cands = [p for p in resources if p.module_prefix == child.module_prefix
             and (p.resource_type, p.resource_name) == (ref.rtype, ref.name)]
    if not cands:
        return None
    if ref.key is None:
        return cands[0] if len(cands) == 1 else None
    target = next((p for p in cands if str(p.instance_key) == str(ref.key)), None)
    if target is None and len(cands) == 1 and (cands[0].instance_key is None or str(ref.key) in ("0", 0)):
        return cands[0]
    return target


def _part(value, parent_type: str, parent_attrs, child: ResourceInfo, resources: List[ResourceInfo]):
    """(text, parent) of one part of an import ID: a literal of the code, or the import ID of the resource it points to."""
    if isinstance(value, str):
        return (value, None) if StateRecoverEngine.is_valid_hcl_id(value) else (None, None)
    if isinstance(value, Ref) and value.rtype == parent_type and value.attr in parent_attrs:
        parent = find_parent(child, value, resources)
        if parent and parent.is_resolved and StateRecoverEngine.is_valid_hcl_id(parent.inferred_id or ""):
            return parent.inferred_id, parent
        return None, parent
    return None, None


def _resolve_route_table_association(child: ResourceInfo, resources: List[ResourceInfo]) -> bool:
    if child.resource_type != "aws_route_table_association":
        return False
    rtb_val = child.ref_values.get("route_table_id")
    rtb_id, p_rtb = _part(rtb_val, "aws_route_table", ("id",), child, resources)
    if not rtb_id:
        return False
    sub_val = child.ref_values.get("subnet_id")
    gw_val = child.ref_values.get("gateway_id")
    target_id, p_target = None, None
    if sub_val is not None:
        target_id, p_target = _part(sub_val, "aws_subnet", ("id",), child, resources)
    elif gw_val is not None:
        target_id, p_target = _part(gw_val, "aws_internet_gateway", ("id",), child, resources)
    if not target_id:
        return False
    child.inferred_id = f"{target_id}/{rtb_id}"
    child.is_resolved = True
    parents = [p for p in (p_target, p_rtb) if p is not None]
    child.id_source = f"{SOURCE} {' + '.join(p.address for p in parents)}" if parents else f"built from {target_id} + {rtb_id}"
    return True


def _resolve_route(child: ResourceInfo, resources: List[ResourceInfo]) -> bool:
    if child.resource_type != "aws_route":
        return False
    rtb_val = child.ref_values.get("route_table_id")
    rtb_id, p_rtb = _part(rtb_val, "aws_route_table", ("id",), child, resources)
    if not rtb_id:
        return False
    dest = (
        child.ref_values.get("destination_cidr_block")
        or child.ref_values.get("destination_ipv6_cidr_block")
        or child.ref_values.get("destination_prefix_list_id")
    )
    if not isinstance(dest, str) or not dest:
        return False
    child.inferred_id = f"{rtb_id}_{dest}"
    child.is_resolved = True
    child.id_source = f"{SOURCE} {p_rtb.address if p_rtb else rtb_id} + {dest}"
    return True


def _resolve_secretsmanager_secret_version(child: ResourceInfo, resources: List[ResourceInfo]) -> bool:
    if child.resource_type != "aws_secretsmanager_secret_version":
        return False
    sec_val = child.ref_values.get("secret_id")
    sec_id, p_sec = _part(sec_val, "aws_secretsmanager_secret", ("id", "arn"), child, resources)
    if not sec_id:
        return False
    stage = child.ref_values.get("version_stage", "AWSCURRENT")
    if isinstance(stage, (list, tuple)) and stage:
        stage = stage[0]
    if not isinstance(stage, str) or not stage:
        stage = "AWSCURRENT"
    child.inferred_id = f"{sec_id}|{stage}"
    child.is_resolved = True
    child.id_source = f"{SOURCE} {p_sec.address if p_sec else sec_id}"
    return True


def _resolve_security_group_rule(child: ResourceInfo, resources: List[ResourceInfo]) -> bool:
    if child.resource_type != "aws_security_group_rule":
        return False
    sg_val = child.ref_values.get("security_group_id")
    if (sg_val is None or isinstance(sg_val, Unknown)) and getattr(child, "scope", None) and "security_group_id" in child.raw_attributes:
        sg_val = evaluate_expression(child.raw_attributes["security_group_id"], child.scope)
        child.ref_values["security_group_id"] = sg_val
    sg_id, p_sg = _part(sg_val, "aws_security_group", ("id",), child, resources)
    if not sg_id:
        return False

    rule_type = child.ref_values.get("type")
    if not isinstance(rule_type, str) or rule_type not in ("ingress", "egress"):
        return False

    protocol = child.ref_values.get("protocol", "tcp")
    if protocol is None:
        protocol = "all"
    elif isinstance(protocol, (int, float)):
        protocol = "all" if int(protocol) in (-1, 0) else str(protocol)
    elif isinstance(protocol, str):
        p_lower = protocol.lower().strip()
        protocol = "all" if p_lower in ("-1", "all") else p_lower
    else:
        return False

    from_port = child.ref_values.get("from_port", 0)
    to_port = child.ref_values.get("to_port", 0)
    from_port = int(from_port) if isinstance(from_port, (int, float)) or (isinstance(from_port, str) and from_port.isdigit()) else 0
    to_port = int(to_port) if isinstance(to_port, (int, float)) or (isinstance(to_port, str) and to_port.isdigit()) else 0

    source = None
    if child.ref_values.get("self") in (True, "true"):
        source = "self"

    if not source and ("source_security_group_id" in child.ref_values or "source_security_group_id" in child.raw_attributes):
        src_sg_val = child.ref_values.get("source_security_group_id")
        if (src_sg_val is None or isinstance(src_sg_val, Unknown)) and getattr(child, "scope", None) and "source_security_group_id" in child.raw_attributes:
            src_sg_val = evaluate_expression(child.raw_attributes["source_security_group_id"], child.scope)
        if isinstance(src_sg_val, str) and StateRecoverEngine.is_valid_hcl_id(src_sg_val):
            source = src_sg_val
        else:
            src_sg_id, _ = _part(src_sg_val, "aws_security_group", ("id",), child, resources)
            if src_sg_id:
                source = src_sg_id

    # The provider ID lists every CIDR / prefix list of the rule, joined with "_".
    def _joined(attr):
        v = child.ref_values.get(attr)
        if (v is None or isinstance(v, Unknown)) and getattr(child, "scope", None) and attr in child.raw_attributes:
            v = evaluate_expression(child.raw_attributes[attr], child.scope)
        if isinstance(v, (list, tuple)) and v and all(isinstance(x, str) for x in v):
            return "_".join(v)
        if isinstance(v, str) and StateRecoverEngine.is_valid_hcl_id(v):
            return v
        return None

    for attr in ("cidr_blocks", "ipv6_cidr_blocks", "prefix_list_ids"):
        if not source and (attr in child.ref_values or attr in child.raw_attributes):
            source = _joined(attr)

    if not source:
        return False

    child.inferred_id = f"{sg_id}_{rule_type}_{protocol}_{from_port}_{to_port}_{source}"
    child.is_resolved = True
    child.id_source = f"{SOURCE} {p_sg.address if p_sg else sg_id}"
    return True


def _resolve_route53_record(child: ResourceInfo, resources: List[ResourceInfo]) -> bool:
    if child.resource_type != "aws_route53_record":
        return False

    zone_val = child.ref_values.get("zone_id")
    if (zone_val is None or isinstance(zone_val, Unknown)) and getattr(child, "scope", None) and "zone_id" in child.raw_attributes:
        zone_val = evaluate_expression(child.raw_attributes["zone_id"], child.scope)

    zone_id = None
    if isinstance(zone_val, str) and StateRecoverEngine.is_valid_hcl_id(zone_val) and zone_val.startswith("Z"):
        zone_id = zone_val
    elif isinstance(zone_val, Ref) and zone_val.rtype == "data.aws_route53_zone":
        if getattr(child, "scope", None):
            z_eval = child.scope.data_value("aws_route53_zone", zone_val.name, zone_val.attr)
            if isinstance(z_eval, str) and z_eval.startswith("Z"):
                zone_id = z_eval

    if not zone_id:
        return False

    rec_name = child.ref_values.get("name")
    if (rec_name is None or isinstance(rec_name, Unknown)) and getattr(child, "scope", None) and "name" in child.raw_attributes:
        rec_name = evaluate_expression(child.raw_attributes["name"], child.scope)

    if not isinstance(rec_name, str) or not rec_name:
        return False

    fqdn = rec_name.strip().rstrip(".")

    rec_type = child.ref_values.get("type", "A")
    if (rec_type is None or isinstance(rec_type, Unknown)) and getattr(child, "scope", None) and "type" in child.raw_attributes:
        rec_type = evaluate_expression(child.raw_attributes["type"], child.scope)
    rec_type = str(rec_type).upper() if rec_type else "A"

    set_id = child.ref_values.get("set_identifier")
    if (set_id is None or isinstance(set_id, Unknown)) and getattr(child, "scope", None) and "set_identifier" in child.raw_attributes:
        set_id = evaluate_expression(child.raw_attributes["set_identifier"], child.scope)

    if isinstance(set_id, str) and set_id:
        child.inferred_id = f"{zone_id}_{fqdn}_{rec_type}_{set_id}"
    else:
        child.inferred_id = f"{zone_id}_{fqdn}_{rec_type}"

    child.is_resolved = True
    child.id_source = f"{SOURCE} {zone_id} + {fqdn}"
    return True


_CUSTOM_CHILD_RESOLVERS = (
    _resolve_route_table_association,
    _resolve_route,
    _resolve_secretsmanager_secret_version,
    _resolve_security_group_rule,
    _resolve_route53_record,
)


def _resolve_child(child: ResourceInfo, resources: List[ResourceInfo]) -> bool:
    """Set the ID of a child from its parent(s). True when the child got its ID."""
    for resolver in _CUSTOM_CHILD_RESOLVERS:
        if resolver(child, resources):
            return True
    rtype = child.resource_type
    if rtype in IMPORT_ID_OF_PARENT:
        attr, ptype, pattrs = IMPORT_ID_OF_PARENT[rtype]
        specs, sep = [(attr, ptype, pattrs)], ""
    elif rtype in COMPOSITE_IMPORT_ID:
        sep, specs = COMPOSITE_IMPORT_ID[rtype]
    else:
        return False
    texts, parents = [], []
    for attr, ptype, pattrs in specs:
        if attr not in child.ref_values:
            return False
        text, parent = _part(child.ref_values[attr], ptype, pattrs, child, resources)
        if parent is not None:
            parents.append(parent)
        if text is None:
            if parent is not None:
                child.id_source = f"its ID comes from {parent.address}, which is not resolved yet"
            return False
        texts.append(text)
    child.inferred_id = sep.join(texts)
    child.is_resolved = True
    child.id_source = f"{SOURCE} {' + '.join(p.address for p in parents)}" if parents else "built from the code"
    return True


def _needs_resolution(r: ResourceInfo) -> bool:
    if not r.is_resolved:
        return True
    # An ID read back from an older imports.tf may be incomplete (a rule with several CIDRs): rebuild it from the code.
    return r.resource_type == "aws_security_group_rule" and r.id_source == "existing imports.tf"


def resolve_children(resources: List[ResourceInfo]) -> Dict[str, int]:
    """Resolve the children whose parents are resolved, until nothing changes (a child may be the parent of another)."""
    total = 0
    for _ in range(10):
        done = [r for r in resources if _needs_resolution(r) and _resolve_child(r, resources)]
        total += len(done)
        if not done:
            break
    all_child_types = (
        *IMPORT_ID_OF_PARENT,
        *COMPOSITE_IMPORT_ID,
        "aws_route_table_association",
        "aws_route",
        "aws_secretsmanager_secret_version",
        "aws_security_group_rule",
        "aws_route53_record",
    )
    waiting = sum(1 for r in resources if not r.is_resolved and r.resource_type in all_child_types and r.ref_values)
    return {"resolved": total, "waiting": waiting}
