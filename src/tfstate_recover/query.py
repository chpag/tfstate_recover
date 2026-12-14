# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

"""
Discovery of missing IDs with 'terraform query'.

Writes a separate Terraform project (versions.tf + discover.tfquery.hcl) holding one 'list' block per
unresolved resource type. 'list' resources only exist in recent providers: the AWS provider 5.x has none,
6.x has 291.
"""

import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .children import find_parent, resolve_children
from .constants import INVERSE_RELATIONS, NAME_HINT_ATTRIBUTES, RELATION_ATTRIBUTES
from .engine import StateRecoverEngine
from .evaluator import Ref, evaluate_expression
from .models import ResourceInfo

QUERY_DIR_NAME = "recover_query"
QUERY_FILE_NAME = "discover.tfquery.hcl"
SOURCE = "terraform query:"  # id_source of the IDs found in the query results

# Resource types with a 'list' resource in hashicorp/aws 6.75.0 (from: terraform providers schema -json)
AWS_LISTABLE_TYPES = frozenset((
    "aws_accountaccess_application", "aws_accountaccess_entitlement", "aws_acm_certificate",
    "aws_agentregistry_registry", "aws_ami_launch_permission", "aws_api_gateway_deployment",
    "aws_api_gateway_integration", "aws_api_gateway_integration_response", "aws_api_gateway_method",
    "aws_api_gateway_method_response", "aws_api_gateway_resource", "aws_api_gateway_rest_api",
    "aws_apigatewayv2_api", "aws_apigatewayv2_integration", "aws_apigatewayv2_route",
    "aws_appautoscaling_policy", "aws_appautoscaling_target", "aws_appflow_connector_profile",
    "aws_appflow_flow", "aws_arczonalshift_zonal_autoshift_configuration", "aws_autoscaling_group",
    "aws_backup_plan", "aws_backup_selection", "aws_backup_vault", "aws_batch_job_definition",
    "aws_batch_job_queue", "aws_bedrock_evaluation_job", "aws_bedrock_guardrail_resource_policy",
    "aws_bedrock_model_invocation_job", "aws_bedrockagentcore_browser_profile",
    "aws_bedrockagentcore_evaluator", "aws_bedrockagentcore_gateway_rule", "aws_bedrockagentcore_harness",
    "aws_bedrockagentcore_online_evaluation_config", "aws_bedrockagentcore_policy",
    "aws_bedrockagentcore_policy_engine", "aws_bedrockagentcore_registry",
    "aws_bedrockagentcore_resource_policy", "aws_bedrockdataautomation_blueprint",
    "aws_bedrockdataautomation_library", "aws_bedrockdataautomation_project", "aws_cleanrooms_collaboration",
    "aws_cleanrooms_configured_table", "aws_cleanrooms_membership", "aws_cloudfront_distribution",
    "aws_cloudfront_key_value_store", "aws_cloudwatch_alarm_mute_rule", "aws_cloudwatch_event_rule",
    "aws_cloudwatch_event_target", "aws_cloudwatch_log_group", "aws_cloudwatch_log_metric_filter",
    "aws_cloudwatch_log_s3_table_integration_source", "aws_cloudwatch_log_stream",
    "aws_cloudwatch_log_subscription_filter", "aws_cloudwatch_metric_alarm", "aws_cloudwatchomni_access_grant",
    "aws_cloudwatchomni_access_profile", "aws_cloudwatchomni_alert", "aws_cloudwatchomni_dashboard",
    "aws_cloudwatchomni_domain", "aws_cloudwatchomni_organization_access_grant",
    "aws_cloudwatchomni_organization_domain", "aws_cloudwatchomni_space", "aws_cloudwatchomni_view",
    "aws_codebuild_project", "aws_codepipeline", "aws_config_config_rule",
    "aws_config_remediation_configuration", "aws_continuum_collector", "aws_continuum_integration",
    "aws_db_instance", "aws_db_parameter_group", "aws_db_subnet_group", "aws_default_security_group",
    "aws_devopsagent_agent_space", "aws_devopsagent_asset", "aws_devopsagent_asset_file",
    "aws_directory_service_directory_setting", "aws_directory_service_ip_route",
    "aws_directoryservicedata_group", "aws_directoryservicedata_user", "aws_dms_data_provider",
    "aws_dms_instance_profile", "aws_dms_migration_project", "aws_dsql_cluster", "aws_dsql_cluster_policy",
    "aws_dsql_stream", "aws_dynamodb_global_secondary_index", "aws_dynamodb_table", "aws_dynamodb_table_item",
    "aws_ebs_encryption_by_default", "aws_ebs_volume", "aws_ec2_network_insights_access_scope",
    "aws_ec2_secondary_network", "aws_ec2_secondary_subnet", "aws_ec2_transit_gateway_metering_policy",
    "aws_ec2_transit_gateway_policy_table_entry", "aws_ec2_transit_gateway_route",
    "aws_ec2_transit_gateway_route_table_propagation", "aws_ecr_lifecycle_policy", "aws_ecr_repository",
    "aws_ecr_repository_policy", "aws_ecs_cluster", "aws_ecs_daemon", "aws_ecs_daemon_task_definition",
    "aws_ecs_service", "aws_ecs_task_definition", "aws_efs_mount_target", "aws_eip", "aws_eks_access_entry",
    "aws_eks_access_policy_association", "aws_eks_addon", "aws_eks_cluster", "aws_eks_node_group", "aws_elb",
    "aws_eventbridgev2_event_bus", "aws_fis_safety_lever_state", "aws_flow_log", "aws_glue_catalog",
    "aws_glue_catalog_table", "aws_glue_job", "aws_iam_access_key", "aws_iam_group",
    "aws_iam_group_policy_attachment", "aws_iam_instance_profile", "aws_iam_openid_connect_provider",
    "aws_iam_policy", "aws_iam_role", "aws_iam_role_policy", "aws_iam_role_policy_attachment", "aws_iam_user",
    "aws_iam_user_policy", "aws_iam_user_policy_attachment", "aws_identitystore_group_membership",
    "aws_instance", "aws_internet_gateway", "aws_key_pair", "aws_kinesis_firehose_delivery_stream",
    "aws_kms_alias", "aws_kms_key", "aws_lambda_alias", "aws_lambda_capacity_provider",
    "aws_lambda_event_source_mapping", "aws_lambda_function", "aws_lambda_function_scaling_config",
    "aws_lambda_layer_version", "aws_lambda_permission", "aws_lambda_resource_policy",
    "aws_lambdacore_network_connector", "aws_lambdamicrovms_image", "aws_lambdamicrovms_microvm",
    "aws_lambdaweb_function", "aws_lambdaweb_function_endpoint", "aws_lambdaweb_function_revision",
    "aws_launch_template", "aws_lb", "aws_lb_listener", "aws_lb_listener_rule", "aws_lb_target_group",
    "aws_lb_target_group_attachment", "aws_mailmanager_archive", "aws_mailmanager_ingress_point",
    "aws_mailmanager_relay", "aws_mailmanager_rule_set", "aws_mailmanager_traffic_policy", "aws_msk_cluster",
    "aws_msk_serverless_cluster", "aws_msk_topic", "aws_nat_gateway", "aws_neptunegraph_private_graph_endpoint",
    "aws_network_acl", "aws_network_acl_rule", "aws_network_interface",
    "aws_networkfirewall_container_association", "aws_networksecuritymanager_admin_account",
    "aws_networksecuritymanager_deployment", "aws_networksecuritymanager_policy",
    "aws_networksecuritymanager_rule", "aws_networksecuritymanager_scope",
    "aws_networksecuritymanager_template", "aws_observabilityadmin_telemetry_rule",
    "aws_observabilityadmin_telemetry_rule_for_organization", "aws_opensearchserverless_access_policy",
    "aws_opensearchserverless_collection", "aws_opensearchserverless_collection_group",
    "aws_opensearchserverless_lifecycle_policy", "aws_opensearchserverless_security_config",
    "aws_opensearchserverless_security_policy", "aws_opensearchserverless_vpc_endpoint",
    "aws_organizations_aws_service_access", "aws_osis_pipeline", "aws_osis_pipeline_endpoint",
    "aws_osis_resource_policy", "aws_pinpointsmsvoicev2_event_destination", "aws_pinpointsmsvoicev2_keyword",
    "aws_pinpointsmsvoicev2_pool", "aws_pinpointsmsvoicev2_protect_configuration",
    "aws_pinpointsmsvoicev2_protect_configuration_association", "aws_pinpointsmsvoicev2_resource_policy",
    "aws_pinpointsmsvoicev2_sender_id", "aws_pricingplanmanager_subscription",
    "aws_prometheus_anomaly_detector", "aws_prometheus_scraper", "aws_prometheus_scraper_logging_configuration",
    "aws_quicksight_account_custom_permission", "aws_ram_principal_association", "aws_ram_resource_association",
    "aws_rds_cluster", "aws_rds_cluster_instance", "aws_rds_tenant_database", "aws_rekognition_collection",
    "aws_resiliencehubv2_assertion", "aws_resiliencehubv2_input_source", "aws_resiliencehubv2_policy",
    "aws_resiliencehubv2_service", "aws_resiliencehubv2_service_function", "aws_resiliencehubv2_system",
    "aws_resiliencehubv2_user_journey", "aws_route", "aws_route53_record", "aws_route53_resolver_rule",
    "aws_route53_resolver_rule_association", "aws_route53_vpc_association_authorization", "aws_route53_zone",
    "aws_route53_zone_association", "aws_route_table", "aws_route_table_association", "aws_s3_bucket",
    "aws_s3_bucket_acl", "aws_s3_bucket_cors_configuration", "aws_s3_bucket_lifecycle_configuration",
    "aws_s3_bucket_logging", "aws_s3_bucket_notification", "aws_s3_bucket_ownership_controls",
    "aws_s3_bucket_policy", "aws_s3_bucket_public_access_block",
    "aws_s3_bucket_server_side_encryption_configuration", "aws_s3_bucket_versioning", "aws_s3_directory_bucket",
    "aws_s3_object", "aws_s3control_multi_region_access_point",
    "aws_s3control_multi_region_access_point_routes", "aws_s3files_access_point", "aws_s3files_file_system",
    "aws_s3files_file_system_policy", "aws_s3files_mount_target", "aws_s3files_synchronization_configuration",
    "aws_sagemaker_algorithm", "aws_sagemaker_hub_content_reference",
    "aws_sagemaker_hyper_parameter_tuning_job", "aws_sagemaker_inference_component",
    "aws_sagemaker_training_job", "aws_scheduler_schedule", "aws_secretsmanager_secret",
    "aws_secretsmanager_secret_policy", "aws_secretsmanager_secret_version", "aws_security_group",
    "aws_securityhub_automation_rule_v2", "aws_securityhub_connector_v2", "aws_securityhub_insight",
    "aws_securityhub_standards_control", "aws_sfn_state_machine", "aws_sns_topic", "aws_sns_topic_policy",
    "aws_sns_topic_subscription", "aws_sqs_queue", "aws_sqs_queue_policy", "aws_ssm_association",
    "aws_ssm_document", "aws_ssm_parameter", "aws_ssm_patch_baseline", "aws_ssm_patch_group",
    "aws_ssm_service_setting", "aws_ssoadmin_account_assignment", "aws_ssoadmin_managed_policy_attachment",
    "aws_ssoadmin_region", "aws_subnet", "aws_timestreaminfluxdb_db_backup", "aws_volume_attachment", "aws_vpc",
    "aws_vpc_endpoint", "aws_vpc_endpoint_route_table_association", "aws_vpc_security_group_egress_rule",
    "aws_vpc_security_group_ingress_rule", "aws_wafv2_ip_set", "aws_wafv2_web_acl_rule", "aws_workmail_domain",
    "aws_workmail_group", "aws_workmail_organization", "aws_workmail_user", "aws_workspaces_pool"
))

# Required 'config' arguments of the 'list' resources that have some (hashicorp/aws 6.75.0): they cannot be guessed
AWS_REQUIRED_CONFIG = {
    "aws_accountaccess_entitlement": ("application_arn",),
    "aws_api_gateway_deployment": ("rest_api_id",),
    "aws_api_gateway_integration": ("resource_id", "rest_api_id"),
    "aws_api_gateway_integration_response": ("http_method", "resource_id", "rest_api_id"),
    "aws_api_gateway_method": ("resource_id", "rest_api_id"),
    "aws_api_gateway_method_response": ("http_method", "resource_id", "rest_api_id"),
    "aws_api_gateway_resource": ("rest_api_id",),
    "aws_apigatewayv2_integration": ("api_id",),
    "aws_apigatewayv2_route": ("api_id",),
    "aws_appautoscaling_policy": ("service_namespace",),
    "aws_appautoscaling_target": ("service_namespace",),
    "aws_bedrockagentcore_gateway_rule": ("gateway_identifier",),
    "aws_bedrockagentcore_policy": ("policy_engine_id",),
    "aws_cloudwatch_event_target": ("event_bus_name", "rule"),
    "aws_cloudwatch_log_metric_filter": ("log_group_name",),
    "aws_cloudwatch_log_s3_table_integration_source": ("integration_arn",),
    "aws_cloudwatch_log_stream": ("log_group_name",),
    "aws_cloudwatch_log_subscription_filter": ("log_group_name",),
    "aws_cloudwatchomni_access_profile": ("space_id",),
    "aws_cloudwatchomni_alert": ("space_id",),
    "aws_cloudwatchomni_dashboard": ("space_id",),
    "aws_config_remediation_configuration": ("config_rule_names",),
    "aws_devopsagent_asset": ("agent_space_id",),
    "aws_devopsagent_asset_file": ("agent_space_id", "asset_id"),
    "aws_directory_service_directory_setting": ("directory_id",),
    "aws_directory_service_ip_route": ("directory_id",),
    "aws_directoryservicedata_group": ("directory_id",),
    "aws_directoryservicedata_user": ("directory_id",),
    "aws_dsql_stream": ("cluster_identifier",),
    "aws_dynamodb_global_secondary_index": ("table_name",),
    "aws_dynamodb_table_item": ("table_name",),
    "aws_ec2_transit_gateway_policy_table_entry": ("transit_gateway_policy_table_id",),
    "aws_ec2_transit_gateway_route": ("transit_gateway_route_table_id",),
    "aws_ec2_transit_gateway_route_table_propagation": ("transit_gateway_route_table_id",),
    "aws_ecs_daemon": ("cluster_arn",),
    "aws_ecs_service": ("cluster",),
    "aws_eks_access_entry": ("cluster_name",),
    "aws_eks_access_policy_association": ("cluster_name", "principal_arn"),
    "aws_eks_addon": ("cluster_name",),
    "aws_eks_node_group": ("cluster_name",),
    "aws_glue_catalog_table": ("database_name",),
    "aws_iam_role_policy": ("role_name",),
    "aws_iam_user_policy": ("user_name",),
    "aws_identitystore_group_membership": ("group_id", "identity_store_id"),
    "aws_lambda_alias": ("function_name",),
    "aws_lambda_permission": ("function_name",),
    "aws_lambdaweb_function_endpoint": ("function_name",),
    "aws_lambdaweb_function_revision": ("function_name",),
    "aws_lb_listener": ("load_balancer_arn",),
    "aws_lb_listener_rule": ("listener_arn",),
    "aws_lb_target_group_attachment": ("target_group_arn",),
    "aws_msk_topic": ("cluster_arn",),
    "aws_neptunegraph_private_graph_endpoint": ("graph_identifier",),
    "aws_opensearchserverless_access_policy": ("type",),
    "aws_opensearchserverless_lifecycle_policy": ("type",),
    "aws_opensearchserverless_security_config": ("type",),
    "aws_opensearchserverless_security_policy": ("type",),
    "aws_pinpointsmsvoicev2_event_destination": ("configuration_set_names",),
    "aws_pinpointsmsvoicev2_keyword": ("origination_identity_arn",),
    "aws_pinpointsmsvoicev2_resource_policy": ("resource_arn",),
    "aws_prometheus_anomaly_detector": ("workspace_id",),
    "aws_resiliencehubv2_assertion": ("service_arn",),
    "aws_resiliencehubv2_input_source": ("service_arn",),
    "aws_resiliencehubv2_service_function": ("service_arn",),
    "aws_resiliencehubv2_user_journey": ("system_arn",),
    "aws_route": ("route_table_id",),
    "aws_route53_record": ("zone_id",),
    "aws_route53_vpc_association_authorization": ("zone_id",),
    "aws_route53_zone_association": ("vpc_id",),
    "aws_route_table_association": ("route_table_id",),
    "aws_s3_object": ("bucket",),
    "aws_s3files_access_point": ("file_system_id",),
    "aws_s3files_file_system_policy": ("file_system_id",),
    "aws_s3files_mount_target": ("file_system_id",),
    "aws_s3files_synchronization_configuration": ("file_system_id",),
    "aws_secretsmanager_secret_version": ("secret_id",),
    "aws_securityhub_standards_control": ("standards_subscription_arn",),
    "aws_sns_topic_subscription": ("topic_arn",),
    "aws_ssm_service_setting": ("arn",),
    "aws_ssoadmin_account_assignment": ("account_id", "instance_arn", "permission_set_arn"),
    "aws_ssoadmin_managed_policy_attachment": ("instance_arn", "permission_set_arn"),
    "aws_ssoadmin_region": ("instance_arn",),
    "aws_volume_attachment": ("instance_id",),
    "aws_wafv2_ip_set": ("scope",),
    "aws_wafv2_web_acl_rule": ("web_acl_arn",),
    "aws_workmail_domain": ("organization_id",),
    "aws_workmail_group": ("organization_id",),
    "aws_workmail_user": ("organization_id",),
}


def queryable_types(resources: List[ResourceInfo]) -> Dict[str, List[ResourceInfo]]:
    """Unresolved resources whose type can be listed with 'terraform query', grouped by type."""
    by_type: Dict[str, List[ResourceInfo]] = {}
    for r in resources:
        if not r.is_resolved and r.resource_type in AWS_LISTABLE_TYPES:
            by_type.setdefault(r.resource_type, []).append(r)
    if any(r.resource_type == "aws_route53_record" for r in resources if not r.is_resolved):
        by_type.setdefault("aws_route53_zone", [])
    if any(r.resource_type == "aws_rds_cluster_parameter_group" for r in resources if not r.is_resolved):
        by_type.setdefault("aws_rds_cluster", [])
    return dict(sorted(by_type.items()))


def _clean_label(text: str) -> str:
    """A valid HCL block label (letters, digits, underscores)."""
    s = re.sub(r"[^a-zA-Z0-9_]", "_", text).strip("_")
    return s or "this"


def _resolve_config_arg(res: ResourceInfo, arg: str, all_resources: List[ResourceInfo]) -> Optional[str]:
    """Value of a required config argument (e.g. load_balancer_arn, secret_id): literal or ID of resolved parent."""
    val = res.ref_values.get(arg)
    if val is None and arg in res.raw_attributes:
        raw = res.raw_attributes[arg].strip('"\'')
        if StateRecoverEngine.is_valid_hcl_id(raw):
            return raw
        return None
    if isinstance(val, str) and StateRecoverEngine.is_valid_hcl_id(val):
        return val
    if isinstance(val, Ref):
        parent = find_parent(res, val, all_resources)
        if parent and parent.is_resolved and StateRecoverEngine.is_valid_hcl_id(parent.inferred_id or ""):
            return parent.inferred_id
    return None


def render_query_file(by_type: Dict[str, List[ResourceInfo]], region: Optional[str],
                      all_resources: Optional[List[ResourceInfo]] = None) -> str:
    lines = [
        "# Generated by tfstate_recover: look for the IDs that could not be rebuilt from the code.",
        "#",
        "#   cd recover_query",
        "#   terraform init",
        "#   terraform query -json > query.json    # needs AWS credentials (environment or profile)",
        "#",
        "# Each 'list' block returns the objects that exist in the account for one resource type.",
        "# Blocks left commented out need the ID of a parent object (a 'config' argument): fill them in to use them.",
        "# Match them with the addresses in the comments (names and tags tell which object is which).",
        "",
        'provider "aws" {',
        f'  region = "{region}"' if region else '  region = "CHANGE_ME"  # region not found in your tfvars',
        "}",
        "",
    ]
    all_res = all_resources or []
    for rtype, items in by_type.items():
        lines.append(f"# {len(items)} resource(s) to find, e.g.:")
        for r in items[:3]:
            lines.append(f"#   {r.address}")
        if len(items) > 3:
            lines.append(f"#   ... and {len(items) - 3} more")

        required = AWS_REQUIRED_CONFIG.get(rtype)
        if not required:
            lines += [
                f'list "{rtype}" "this" {{',
                "  provider         = aws",
                "  include_resource = true",
                "}",
                "",
            ]
            continue

        resolved_configs: Dict[Tuple[Tuple[str, str], ...], List[ResourceInfo]] = {}
        unresolved_items: List[ResourceInfo] = []
        for item in items:
            cfg = []
            for arg in required:
                val = _resolve_config_arg(item, arg, all_res)
                if val:
                    cfg.append((arg, val))
            if len(cfg) == len(required):
                resolved_configs.setdefault(tuple(sorted(cfg)), []).append(item)
            else:
                unresolved_items.append(item)

        if resolved_configs:
            for i, (cfg_tuple, cfg_items) in enumerate(resolved_configs.items()):
                label = "this" if len(resolved_configs) == 1 else f"this_{_clean_label(cfg_items[0].resource_name)}_{i}"
                lines.append(f"# Pre-filled from resolved parent for: {cfg_items[0].address}")
                lines.append(f'list "{rtype}" "{label}" {{')
                lines.append("  provider         = aws")
                lines.append("  include_resource = true")
                lines.append("  config {")
                for arg, val in cfg_tuple:
                    lines.append(f'    {arg} = "{val}"')
                lines.append("  }")
                lines.append("}")

        if unresolved_items or not resolved_configs:
            block = [f'list "{rtype}" "this" {{', "  provider         = aws", "  include_resource = true", "  config {"]
            block += [f'    {arg} = "CHANGE_ME"' for arg in required]
            block.append("  }")
            block.append("}")
            lines.append("# Needs the ID of a parent object: fill the config block, then remove the leading '# '.")
            lines += [f"# {b}" for b in block]

        lines.append("")
    return "\n".join(lines)


def write_query_project(resources: List[ResourceInfo], out_dir: Path, region: Optional[str]) -> Dict[str, List[ResourceInfo]]:
    """Write the query project in out_dir. Returns the unresolved resources it looks for, by type."""
    by_type = queryable_types(resources)
    if not by_type:
        return by_type
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "versions.tf").write_text(
        "# 'list' resources need a recent provider: the AWS provider 5.x has none.\n"
        "terraform {\n"
        "  required_providers {\n"
        "    aws = {\n"
        '      source  = "hashicorp/aws"\n'
        '      version = ">= 6.0"\n'
        "    }\n"
        "  }\n"
        "}\n",
        encoding="utf-8")
    (out_dir / QUERY_FILE_NAME).write_text(render_query_file(by_type, region, all_resources=resources), encoding="utf-8")
    return by_type


def region_from_tfvars(tfvars: Dict[str, str]) -> Optional[str]:
    """Region found in the user's tfvars (raw expressions): region / aws_region / default_region."""
    for key in ("region", "aws_region", "default_region"):
        m = re.fullmatch(r'"([a-z]{2}(?:-[a-z]+)+-\d)"', tfvars.get(key, "").strip())
        if m:
            return m.group(1)
    return None


# --- Reading 'terraform query -json' ---------------------------------------------------------------------

FoundObjects = Dict[str, List[dict]]  # resource type -> objects found in the account

_RID = re.compile(r"@RID\(([^:)]*):([^)]*)\)@")


def load_query_results(path: Path) -> FoundObjects:
    """'list_resource_found' events of 'terraform query -json' (one JSON object per line), by resource type."""
    found: FoundObjects = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "list_resource_found":
            obj = event["list_resource_found"]
            if isinstance((obj.get("resource_object") or {}).get("id"), str):
                found.setdefault(obj["resource_type"], []).append(obj)
    return found


def object_names(obj: dict) -> List[str]:
    """Names an object goes by: name-like attributes and its Name tag."""
    ro = obj["resource_object"]
    names = [ro[a] for a in NAME_HINT_ATTRIBUTES if "." not in a and a != "name_prefix" and isinstance(ro.get(a), str)]
    tag = (ro.get("tags") or {}).get("Name")
    return names + [tag] if isinstance(tag, str) else names


def _hint_regex(attr: str, value: str, hex_len: Optional[Dict[str, int]] = None, capture: bool = False) -> "re.Pattern[str]":
    """Regex for a name hint; random_id placeholders match hex digits (and are captured when asked)."""
    out, pos = [], 0
    for m in _RID.finditer(value):
        out.append(re.escape(value[pos:m.start()]))
        n = (hex_len or {}).get(f"{m.group(1)}:{m.group(2)}")
        digits = f"[0-9a-f]{{{n}}}" if n else "[0-9a-f]+"
        out.append(f"(?P<rid{len(out)}>{digits})" if capture else digits)
        pos = m.end()
    out.append(re.escape(value[pos:]))
    return re.compile("".join(out) + ("" if attr == "name_prefix" else r"\Z"))


_REF = re.compile(r"^\s*(aws_[a-z0-9_]+)\.([A-Za-z0-9_]+)(?:\[[^\]]*\])?\.id\s*$")
_ELEMENT = re.compile(r"^\s*element\(\s*(aws_[a-z0-9_]+)\.([A-Za-z0-9_]+)\[\*\]\.id\s*,")


def _points_to(expr: str, rtype: str, name: str) -> bool:
    """True when an attribute expression is a plain reference to <rtype>.<name> (one instance or element() of the list)."""
    m = _REF.match(expr) or _ELEMENT.match(expr)
    return bool(m) and (m.group(1), m.group(2)) == (rtype, name)


def _eval_for_res(expr: str, res: ResourceInfo):
    """Evaluate an expression in res's scope with its count.index or each.* bound from instance_key."""
    scope = getattr(res, "scope", None)
    if not scope:
        return None
    old_idx = getattr(scope, "count_index", None)
    old_bindings = getattr(scope, "bindings", {})
    if res.instance_key is not None and str(res.instance_key).isdigit():
        scope.count_index = int(res.instance_key)
    elif res.instance_key is not None:
        scope.bindings = {"each": {"key": res.instance_key, "value": res.instance_key}}
    try:
        return evaluate_expression(expr, scope)
    finally:
        scope.count_index = old_idx
        scope.bindings = old_bindings


def _inverse_filters(res: ResourceInfo, resources: List[ResourceInfo]) -> List[Dict[str, str]]:
    """
    For a resource that others point to (INVERSE_RELATIONS): one filter per resolved child, {cloud field: ID the object
    must carry}. A cloud object fits when its nested blocks hold every ID.
    """
    out = []
    for child_type, link_attr, id_fields in INVERSE_RELATIONS.get(res.resource_type, []):
        for ch in resources:
            if ch.resource_type != child_type or ch.module_prefix != res.module_prefix:
                continue

            link_matches = False
            if getattr(ch, "scope", None) and link_attr in ch.raw_attributes:
                link_val = _eval_for_res(ch.raw_attributes[link_attr], ch)
                if isinstance(link_val, Ref):
                    if (link_val.rtype, link_val.name) == (res.resource_type, res.resource_name):
                        if link_val.key is None or link_val.key == "*" or str(link_val.key) == str(res.instance_key):
                            link_matches = True
                elif _points_to(ch.raw_attributes.get(link_attr, ""), res.resource_type, res.resource_name):
                    link_matches = True
            elif _points_to(ch.raw_attributes.get(link_attr, ""), res.resource_type, res.resource_name):
                link_matches = True

            if not link_matches:
                continue

            for attr, cloud_field in id_fields.items():
                target_id = None
                if getattr(ch, "scope", None) and attr in ch.raw_attributes:
                    attr_val = _eval_for_res(ch.raw_attributes[attr], ch)
                    if isinstance(attr_val, Ref):
                        target = next((r for r in resources if r.is_resolved and r.module_prefix == ch.module_prefix and
                                       r.resource_type == attr_val.rtype and r.resource_name == attr_val.name and
                                       (attr_val.key is None or attr_val.key == "*" or str(r.instance_key) == str(attr_val.key))), None)
                        if target and target.inferred_id:
                            target_id = target.inferred_id
                if not target_id:
                    target = next((r for r in resources if r.is_resolved and r.module_prefix == ch.module_prefix and
                                   _points_to(ch.raw_attributes.get(attr, ""), r.resource_type, r.resource_name)), None)
                    if target and target.inferred_id:
                        target_id = target.inferred_id
                if target_id:
                    out.append({cloud_field: target_id})
    return out


def _has_nested(ro: dict, field: str, value: str) -> bool:
    return any(isinstance(b, dict) and b.get(field) == value for blocks in ro.values() if isinstance(blocks, list) for b in blocks)


def _resolved_relation_target(res: ResourceInfo, attr: str, resources: Optional[List[ResourceInfo]]) -> Optional[str]:
    """If res has an attribute evaluated to a Ref pointing to a specific resolved parent instance, return its inferred_id."""
    if not resources or attr not in res.raw_attributes or not getattr(res, "scope", None):
        return None
    val = _eval_for_res(res.raw_attributes[attr], res)
    if isinstance(val, Ref):
        target = next((p for p in resources if p.module_prefix == res.module_prefix
                       and (p.resource_type, p.resource_name) == (val.rtype, val.name)
                       and (val.key is None or val.key == "*" or str(p.instance_key) == str(val.key))), None)
        if target and target.is_resolved and StateRecoverEngine.is_valid_hcl_id(target.inferred_id or ""):
            return target.inferred_id
    elif isinstance(val, str) and StateRecoverEngine.is_valid_hcl_id(val):
        return val
    return None


def _usable_relations(res: ResourceInfo, parents: Optional[Dict[str, set]]) -> List[str]:
    """Relation attributes the code gives this resource and whose parent type has at least one resolved resource."""
    return [a for a in RELATION_ATTRIBUTES if a in res.raw_attributes and (parents or {}).get(a)]


def candidates_for(res: ResourceInfo, found: FoundObjects, hex_len: Optional[Dict[str, int]] = None,
                   parents: Optional[Dict[str, set]] = None,
                   inverse: Optional[List[Dict[str, str]]] = None,
                   resources: Optional[List[ResourceInfo]] = None) -> List[Tuple[dict, Tuple[bool, int]]]:
    """
    Objects of the right type that fit the resource, with how specific the match is (exact name rather than prefix,
    length of the hint), used to settle two resources claiming the same object. An object fits when:
      - none of the strong attributes found in the code (cidr_block, description...) differs in the cloud, and
      - for each relation attribute the code gives the resource (vpc_id, subnet_id, cluster_identifier...) whose parent
        is already resolved, the object points to one of those parents (parents: attribute -> IDs of resolved parents), and
      - its name fits a name hint; or, without name hint, a strong attribute is equal; or, without either, the
        object was kept by a relation.
    """
    hints = [(a, v, _hint_regex(a, v, hex_len)) for a, v in res.name_hints]
    relations = _usable_relations(res, parents)
    out = []
    for o in found.get(res.resource_type, []):
        ro = o["resource_object"]
        if any(not _has_nested(ro, f, v) for flt in inverse or [] for f, v in flt.items()):
            continue  # a child of this resource sends the traffic to an object this one does not know

        failed_rel = False
        for a in relations:
            ro_val = ro.get(a)
            if not ro_val or not isinstance(ro_val, str):
                continue
            spec_target = _resolved_relation_target(res, a, resources)
            if spec_target:
                if ro_val != spec_target:
                    failed_rel = True
                    break
            elif parents and a in parents and ro_val not in parents[a]:
                failed_rel = True
                break
        if failed_rel:
            continue

        if any(ro.get(a) is not None and str(ro[a]) != "" and str(ro[a]) != v for a, v in res.attr_hints):
            continue
        if hints:
            spec = max(((a != "name_prefix", len(v)) for a, v, rx in hints for n in object_names(o) if rx.match(n)), default=None)
        elif any(str(ro.get(a)) == v for a, v in res.attr_hints):
            spec = (False, 0)
        else:
            by_relation = any(ro.get(a) in parents[a] for a in relations if ro.get(a))
            spec = (False, 0) if by_relation or inverse else None
        if spec:
            out.append((o, spec))
    return out


def _random_hex_len(resources: List[ResourceInfo]) -> Dict[str, int]:
    out = {}
    for r in resources:
        if r.resource_type == "random_id" and r.raw_attributes.get("byte_length", "").isdigit():
            out[f"{r.module_key}:{r.resource_name}"] = int(r.raw_attributes["byte_length"]) * 2
    return out


def infer_random_ids(resources: List[ResourceInfo], found: FoundObjects,
                     known: Dict[str, str]) -> Tuple[Dict[str, str], Dict[str, List[str]]]:
    """
    Value of each random_id, read from the names of the objects found ('cpag-<hex>-vpc' -> '<hex>').
    Returns ({address: hex}, {address: conflicting values}); a random_id is only set when every object agrees.
    """
    hex_len = _random_hex_len(resources)
    values: Dict[str, set] = {}
    for res in resources:
        for attr, value in res.name_hints:
            tokens = list(_RID.finditer(value))
            if len(tokens) != 1 or res.is_resolved:
                continue
            m = tokens[0]
            addr = f"module.{m.group(1).replace('/', '.module.')}.random_id.{m.group(2)}" if m.group(1) else f"random_id.{m.group(2)}"
            if addr in known or m.group(2) in known:
                continue
            rx = _hint_regex(attr, value, hex_len, capture=True)
            for obj in found.get(res.resource_type, []):
                for n in object_names(obj):
                    hit = rx.match(n)
                    if hit:
                        values.setdefault(addr, set()).add(next(iter(hit.groupdict().values())))
    inferred = {a: next(iter(v)) for a, v in values.items() if len(v) == 1 and StateRecoverEngine.normalize_hex(next(iter(v)))}
    conflicts = {a: sorted(v) for a, v in values.items() if len(v) > 1}
    return inferred, conflicts


def _match_pass(resources: List[ResourceInfo], found: FoundObjects, hex_len: Dict[str, int],
                parents: Dict[str, set]) -> Dict[str, int]:
    matches: Dict[int, List[Tuple[dict, Tuple[bool, int]]]] = {}
    taken = {(r.resource_type, r.inferred_id) for r in resources if r.is_resolved and r.id_source and r.id_source.startswith(SOURCE)}
    best: Dict[Tuple[str, str], Tuple[Tuple[bool, int], int]] = {}  # object -> (best specificity, resources reaching it)
    for r in resources:
        r.query_candidates = []
        inverse = _inverse_filters(r, resources)
        if r.is_resolved or not (r.name_hints or r.attr_hints or inverse or _usable_relations(r, parents)):
            continue
        matches[id(r)] = [(o, spec) for o, spec in candidates_for(r, found, hex_len, parents, inverse, resources)
                          if (r.resource_type, o["resource_object"]["id"]) not in taken]  # already given to another resource
        for o, spec in matches[id(r)]:
            key = (r.resource_type, o["resource_object"]["id"])
            top, n = best.get(key, (spec, 0))
            best[key] = (spec, 1) if spec > top or key not in best else (top, n + (spec == top))

    stats = {"resolved": 0, "ambiguous": 0, "not_found": 0}
    for r in resources:
        if id(r) not in matches:
            continue
        # Objects another resource fits better are not candidates of this one
        cands = [o for o, spec in matches[id(r)] if spec == best[(r.resource_type, o["resource_object"]["id"])][0]]
        if not cands:
            stats["not_found"] += 1
            continue
        obj_id = cands[0]["resource_object"]["id"]
        if len(cands) == 1 and best[(r.resource_type, obj_id)][1] == 1 and StateRecoverEngine.is_valid_hcl_id(obj_id):
            r.inferred_id, r.is_resolved = obj_id, True
            r.id_source = f"{SOURCE} {cands[0].get('display_name', obj_id)}"
            stats["resolved"] += 1
        else:
            r.query_candidates = [f"{o['resource_object']['id']}  ({o.get('display_name', '')})" for o in cands]
            stats["ambiguous"] += 1
    return stats


def _resolved_parents(resources: List[ResourceInfo]) -> Dict[str, set]:
    """relation attribute -> IDs of the resolved resources of the type it points to."""
    return {attr: {r.inferred_id for r in resources if r.resource_type == rtype and r.is_resolved and r.inferred_id}
            for attr, rtype in RELATION_ATTRIBUTES.items()}


def _resolve_from_parent_objects(resources: List[ResourceInfo], found: FoundObjects) -> int:
    """
    Resolve child resources whose IDs are stored in the cloud object of their parent.
    e.g.
      - aws_default_network_acl & aws_default_route_table: default_network_acl_id / default_route_table_id of aws_vpc
      - aws_eip: allocation_id of aws_nat_gateway
    """
    resolved_count = 0
    # 1. VPC default resources (ACL, Route Table, Security Group)
    vpcs = [r for r in resources if r.resource_type == "aws_vpc" and r.is_resolved and r.inferred_id]
    for vpc in vpcs:
        vpc_objs = [o for o in found.get("aws_vpc", []) if o.get("resource_object", {}).get("id") == vpc.inferred_id]
        if not vpc_objs:
            continue
        ro = vpc_objs[0]["resource_object"]
        default_map = {
            "aws_default_network_acl": (ro.get("default_network_acl_id"), "default network ACL"),
            "aws_default_route_table": (ro.get("default_route_table_id"), "default route table"),
            "aws_default_security_group": (ro.get("default_security_group_id"), "default security group"),
        }
        for r in resources:
            if r.module_prefix == vpc.module_prefix and not r.is_resolved and r.resource_type in default_map:
                target_id, desc = default_map[r.resource_type]
                if target_id and isinstance(target_id, str) and StateRecoverEngine.is_valid_hcl_id(target_id):
                    r.inferred_id = target_id
                    r.is_resolved = True
                    r.id_source = f"{SOURCE} {desc} of {vpc.address}"
                    r.query_candidates = []
                    resolved_count += 1

    # 2. NAT Gateway EIP allocation
    nat_gws = [r for r in resources if r.resource_type == "aws_nat_gateway" and r.is_resolved and r.inferred_id]
    for nat in nat_gws:
        nat_objs = [o for o in found.get("aws_nat_gateway", []) if o.get("resource_object", {}).get("id") == nat.inferred_id]
        if not nat_objs:
            continue
        ro = nat_objs[0]["resource_object"]
        alloc_id = ro.get("allocation_id")
        if alloc_id and isinstance(alloc_id, str) and StateRecoverEngine.is_valid_hcl_id(alloc_id):
            eips = [r for r in resources if r.module_prefix == nat.module_prefix and r.resource_type == "aws_eip" and not r.is_resolved]
            target_eip = next((r for r in eips if r.instance_key == nat.instance_key), None)
            if target_eip is None and len(eips) == 1 and len([r for r in nat_gws if r.module_prefix == nat.module_prefix]) == 1:
                target_eip = eips[0]
            if target_eip:
                target_eip.inferred_id = alloc_id
                target_eip.is_resolved = True
                target_eip.id_source = f"{SOURCE} allocation ID of {nat.address}"
                target_eip.query_candidates = []
                resolved_count += 1

    # 3. Route53 Zones -> engine.route53_zones
    for o in found.get("aws_route53_zone", []):
        ro = o["resource_object"]
        z_name = ro.get("name", "").strip().rstrip(".")
        z_id = ro.get("zone_id") or ro.get("id")
        if z_name and z_id:
            for r in resources:
                if getattr(r, "scope", None) and getattr(r.scope, "engine", None):
                    r.scope.engine.route53_zones[z_name] = z_id

    # 4. RDS Cluster -> Cluster Parameter Group
    for o in found.get("aws_rds_cluster", []):
        ro = o["resource_object"]
        cpg = ro.get("db_cluster_parameter_group_name")
        if cpg and isinstance(cpg, str) and StateRecoverEngine.is_valid_hcl_id(cpg):
            for r in resources:
                if not r.is_resolved and r.resource_type == "aws_rds_cluster_parameter_group":
                    r.inferred_id = cpg
                    r.is_resolved = True
                    r.id_source = f"{SOURCE} {o.get('display_name', 'aws_rds_cluster')}"
                    r.query_candidates = []
                    resolved_count += 1

    return resolved_count


def apply_query_results(resources: List[ResourceInfo], found: FoundObjects) -> Dict[str, int]:
    """
    Complete the unresolved resources with the objects found by 'terraform query'.
    A resource is resolved only when exactly one object fits it and no other resource fits that object as well or
    better. Otherwise the candidates are kept as comments (query_candidates): the choice is left to the user.
    The matching is repeated while it resolves something: each resolved resource narrows the search for its
    dependants (a VPC gives its subnets, a cluster its instances...), see RELATION_ATTRIBUTES.
    """
    hex_len = _random_hex_len(resources)
    total = 0
    stats = {"resolved": 0, "ambiguous": 0, "not_found": 0}
    for _ in range(10):
        stats = _match_pass(resources, found, hex_len, _resolved_parents(resources))
        extra_parent = _resolve_from_parent_objects(resources, found)
        extra_child = resolve_children(resources).get("resolved", 0)
        extra = extra_parent + extra_child
        total += stats["resolved"] + extra
        if not stats["resolved"] and not extra:
            break
    stats["resolved"] = total
    return stats


def write_recover_tfvars(inferred: Dict[str, str], path: Path) -> List[str]:
    """
    Append the random_id values deduced from the query results to recover.tfvars ('random_id_<name> = "<hex>"').
    Keys already present are left alone. Returns the keys written. Names shared by several random_id are skipped.
    """
    names: Dict[str, List[str]] = {}
    for addr, value in inferred.items():
        names.setdefault(addr.rsplit(".", 1)[-1], []).append(value)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    new = {f"random_id_{n}": v[0] for n, v in names.items() if len(set(v)) == 1 and f"random_id_{n}" not in existing}
    if not new:
        return []
    header = "" if existing else ("# Values deduced by tfstate_recover (terraform query). Terraform does not load this file on its own,\n"
                                  "# the tool reads it back. Delete it once the state is restored.\n")
    lines = "".join(f'{k} = "{v}"\n' for k, v in new.items())
    path.write_text(existing + ("" if not existing or existing.endswith("\n") else "\n") + header + lines, encoding="utf-8")
    return list(new)
