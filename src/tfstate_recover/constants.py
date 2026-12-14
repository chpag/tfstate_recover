# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

"""Known resource ID heuristics: which attribute of a resource holds the ID used by 'terraform import'."""

from typing import Dict, List, Tuple

# Types whose import ID is NOT a name written in the code: a name would make 'terraform plan' fail, so it is never used
# as an ID (it stays a hint to recognise the object in terraform query). {type: what the import ID is}.
# Source: resource_identity_schemas of the AWS provider ('terraform providers schema -json'): the identity of aws_lb,
# aws_lb_target_group, aws_lb_listener, aws_iam_policy, aws_secretsmanager_secret, aws_acm_certificate is the ARN;
# aws_launch_template, aws_security_group, aws_vpc, aws_subnet... use a generated 'id'. aws_route53_record needs zone_id.
_GENERATED_ID = "the generated id ({prefix}...)"
IMPORT_ID_NOT_IN_CODE = {
    "aws_lb": "the ARN", "aws_alb": "the ARN", "aws_lb_target_group": "the ARN", "aws_lb_listener": "the ARN",
    "aws_iam_policy": "the ARN", "aws_acm_certificate": "the ARN", "aws_secretsmanager_secret": "the ARN",
    "aws_security_group": _GENERATED_ID.format(prefix="sg-"),
    "aws_launch_template": _GENERATED_ID.format(prefix="lt-"),
    "aws_vpc": _GENERATED_ID.format(prefix="vpc-"),
    "aws_subnet": _GENERATED_ID.format(prefix="subnet-"),
    "aws_route_table": _GENERATED_ID.format(prefix="rtb-"),
    "aws_internet_gateway": _GENERATED_ID.format(prefix="igw-"),
    "aws_nat_gateway": _GENERATED_ID.format(prefix="nat-"),
    "aws_instance": _GENERATED_ID.format(prefix="i-"),
    "aws_ebs_volume": _GENERATED_ID.format(prefix="vol-"),
    "aws_route53_record": "<zone id>_<name>_<type>",
}

# --- Child resources: their import ID is built from the resource they point to -----------------------------------
# {child type: (attribute, parent type, attributes of the parent that stand for its import ID)}
# For these S3 types the import ID is the bucket name (verified in terraform query output: id = bucket name).
IMPORT_ID_OF_PARENT: Dict[str, Tuple[str, str, Tuple[str, ...]]] = {
    "aws_s3_bucket_versioning": ("bucket", "aws_s3_bucket", ("id", "bucket")),
    "aws_s3_bucket_server_side_encryption_configuration": ("bucket", "aws_s3_bucket", ("id", "bucket")),
    "aws_s3_bucket_lifecycle_configuration": ("bucket", "aws_s3_bucket", ("id", "bucket")),
    "aws_s3_bucket_public_access_block": ("bucket", "aws_s3_bucket", ("id", "bucket")),
}

# Import ID of several parts joined by a separator: {child type: (separator, [(attribute, parent type, parent attributes)])}
# A part is a literal in the code or the import ID of the parent. Verified in terraform query output:
# aws_iam_role_policy_attachment has the id '<role name>/<policy arn>'.
COMPOSITE_IMPORT_ID: Dict[str, Tuple[str, List[Tuple[str, str, Tuple[str, ...]]]]] = {
    "aws_iam_role_policy_attachment": ("/", [("role", "aws_iam_role", ("name", "id")),
                                             ("policy_arn", "aws_iam_policy", ("arn", "id"))]),
}

# Attributes of a child resource that are evaluated during the scan (while each.key / count.index are known) and kept
# in ResourceInfo.ref_values: they point to the parent
CHILD_ATTRIBUTES: Dict[str, Tuple[str, ...]] = {
    **{t: (v[0],) for t, v in IMPORT_ID_OF_PARENT.items()},
    **{t: tuple(p[0] for p in parts) for t, (_, parts) in COMPOSITE_IMPORT_ID.items()},
    "aws_route_table_association": ("subnet_id", "gateway_id", "route_table_id"),
    "aws_route": ("route_table_id", "destination_cidr_block", "destination_ipv6_cidr_block", "destination_prefix_list_id"),
    "aws_secretsmanager_secret_version": ("secret_id", "version_stage"),
    "aws_security_group_rule": ("security_group_id", "type", "protocol", "from_port", "to_port",
                                "cidr_blocks", "source_security_group_id", "self", "ipv6_cidr_blocks", "prefix_list_ids"),
    "aws_lb_listener": ("load_balancer_arn",),
    "aws_lb_listener_rule": ("listener_arn",),
    "aws_lb_target_group_attachment": ("target_group_arn",),
    "aws_route53_record": ("zone_id", "name", "type", "set_identifier"),
    "aws_ecs_service": ("cluster",),
    "aws_eks_node_group": ("cluster_name",),
}

# Attributes that hold the name of a cloud object: used to recognise it among the objects found by 'terraform query'
NAME_HINT_ATTRIBUTES = ("name", "name_prefix", "bucket", "identifier", "cluster_identifier", "key_name", "tags.Name")

RESOURCE_ID_RULES: Dict[str, List[str]] = {
    # --- AWS ---
    "aws_s3_bucket": ["bucket", "bucket_prefix"],
    "aws_s3_bucket_acl": ["bucket"],
    "aws_s3_bucket_versioning": ["bucket"],
    "aws_s3_bucket_server_side_encryption_configuration": ["bucket"],
    "aws_s3_bucket_lifecycle_configuration": ["bucket"],
    "aws_s3_bucket_policy": ["bucket"],
    "aws_s3_bucket_public_access_block": ["bucket"],
    "aws_iam_role": ["name"],
    "aws_iam_policy": ["arn", "name"],
    "aws_iam_user": ["name"],
    "aws_iam_group": ["name"],
    "aws_iam_instance_profile": ["name"],
    "aws_security_group": ["name", "id"],
    "aws_security_group_rule": ["security_group_id"],
    "aws_vpc": ["id", "tags.Name", "tags.name"],
    "aws_subnet": ["id", "tags.Name", "tags.name"],
    "aws_route_table": ["id", "tags.Name"],
    "aws_internet_gateway": ["id", "tags.Name"],
    "aws_nat_gateway": ["id", "tags.Name"],
    "aws_instance": ["id", "tags.Name", "tags.name"],
    "aws_ebs_volume": ["id", "tags.Name"],
    "aws_key_pair": ["key_name"],
    "aws_kms_key": ["key_id", "arn"],
    "aws_kms_alias": ["name"],
    "aws_dynamodb_table": ["name"],
    "aws_sqs_queue": ["name", "url"],
    "aws_sns_topic": ["name", "arn"],
    "aws_lambda_function": ["function_name"],
    "aws_secretsmanager_secret": ["name", "arn"],
    "aws_ssm_parameter": ["name"],
    "aws_route53_zone": ["name", "zone_id"],
    "aws_route53_record": ["name"],
    "aws_ecs_cluster": ["name"],
    "aws_ecs_service": ["name"],
    "aws_ecs_task_definition": ["arn", "family"],
    "aws_eks_cluster": ["name"],
    "aws_eks_node_group": ["cluster_name/node_group_name", "node_group_name"],
    "aws_lb": ["name", "arn"],
    "aws_alb": ["name", "arn"],
    "aws_lb_target_group": ["name", "arn"],
    "aws_lb_listener": ["arn"],
    "aws_db_instance": ["identifier"],
    "aws_db_subnet_group": ["name"],
    "aws_db_parameter_group": ["name"],
    "aws_elasticache_cluster": ["cluster_id"],
    "aws_elasticache_replication_group": ["replication_group_id"],
    "aws_cloudwatch_log_group": ["name"],
    "aws_acm_certificate": ["domain_name", "arn"],

    # --- Azure (azurerm) ---
    "azurerm_resource_group": ["name"],
    "azurerm_storage_account": ["name"],
    "azurerm_storage_container": ["name"],
    "azurerm_virtual_network": ["name"],
    "azurerm_subnet": ["name"],
    "azurerm_network_security_group": ["name"],
    "azurerm_network_interface": ["name"],
    "azurerm_public_ip": ["name"],
    "azurerm_linux_virtual_machine": ["name"],
    "azurerm_windows_virtual_machine": ["name"],
    "azurerm_kubernetes_cluster": ["name"],
    "azurerm_key_vault": ["name"],
    "azurerm_key_vault_secret": ["name"],
    "azurerm_log_analytics_workspace": ["name"],
    "azurerm_app_service_plan": ["name"],
    "azurerm_app_service": ["name"],
    "azurerm_linux_web_app": ["name"],
    "azurerm_sql_server": ["name"],
    "azurerm_mssql_server": ["name"],
    "azurerm_mssql_database": ["name"],

    # --- GCP (google) ---
    "google_storage_bucket": ["name"],
    "google_compute_instance": ["name"],
    "google_compute_network": ["name"],
    "google_compute_subnetwork": ["name"],
    "google_compute_firewall": ["name"],
    "google_compute_router": ["name"],
    "google_compute_disk": ["name"],
    "google_container_cluster": ["name"],
    "google_container_node_pool": ["name"],
    "google_service_account": ["account_id", "email"],
    "google_project": ["project_id"],
    "google_project_service": ["service"],
    "google_pubsub_topic": ["name"],
    "google_pubsub_subscription": ["name"],
    "google_secret_manager_secret": ["secret_id"],
    "google_sql_database_instance": ["name"],

    # --- Vault ---
    "vault_mount": ["path"],
    "vault_policy": ["name"],
    "vault_auth_backend": ["path"],
    "vault_generic_secret": ["path"],
    "vault_kv_secret_v2": ["name", "mount"],

    # --- GitHub ---
    "github_repository": ["name"],
    "github_team": ["name"],
    "github_branch": ["repository/branch", "repository"],
    "github_repository_collaborator": ["repository/username"],

    # --- Kubernetes ---
    "kubernetes_namespace": ["metadata.name", "metadata.0.name"],
    "kubernetes_service": ["metadata.name", "metadata.0.name"],
    "kubernetes_config_map": ["metadata.name", "metadata.0.name"],
    "kubernetes_secret": ["metadata.name", "metadata.0.name"],
    "kubernetes_deployment": ["metadata.name", "metadata.0.name"],

    # --- Terraform / TFE ---
    "tfe_workspace": ["name", "organization/name"],
    "tfe_organization": ["name"],
    "tfe_variable": ["key"],

    # --- Generic / Others ---
    "random_string": ["result", "id"],
    "random_password": ["result", "id"],
    "random_id": ["id", "hex"],
    "tls_private_key": ["id"],
    "local_file": ["filename"],
    "null_resource": ["id"],
}

# File listing the input variables the script could not resolve; the user fills in values, then re-runs
# Attributes whose value, when equal in the code and in the cloud object, is real evidence of identity
STRONG_ATTRIBUTES = ("cidr_block", "description", "family", "port", "protocol")

# Attribute pointing to a parent object -> resource type of that parent. A cloud object whose attribute holds the ID of a
# resolved resource of that type is a child of it: this is how already resolved resources help to find their dependants
RELATION_ATTRIBUTES = {
    "vpc_id": "aws_vpc",
    "subnet_id": "aws_subnet",
    "route_table_id": "aws_route_table",
    "network_acl_id": "aws_network_acl",
    "security_group_id": "aws_security_group",
    "internet_gateway_id": "aws_internet_gateway",
    "nat_gateway_id": "aws_nat_gateway",
    "kms_key_id": "aws_kms_key",
    "cluster_identifier": "aws_rds_cluster",
    "bucket": "aws_s3_bucket",
    "role": "aws_iam_role",
    "load_balancer_arn": "aws_lb",
    "target_group_arn": "aws_lb_target_group",
}

# Inverse relation. A resource of the key type is recognised by the objects that point to it: aws_route.X sets
# route_table_id = aws_route_table.T and sends the traffic to an already resolved gateway, so T is the route table whose
# cloud 'route' blocks contain that gateway. {parent type: [(child type, attribute pointing to the parent,
# {child attribute holding an ID: field of the cloud route block})]}
INVERSE_RELATIONS = {
    "aws_route_table": [("aws_route", "route_table_id",
                         {"gateway_id": "gateway_id", "nat_gateway_id": "nat_gateway_id"})],
}

RESOLVE_FILE_NAME = "variables_to_resolve.tfvars"
# Values deduced by the tool (random_id from terraform query). Not auto-loaded by Terraform, read back by the tool
RECOVER_TFVARS_NAME = "recover.tfvars"

# Resource types that should be generated commented out in imports.tf (e.g. adoption resources that cause empty result on import)
OPTIONAL_IMPORT_TYPES: Dict[str, str] = {
    "aws_default_route_table": "adopted automatically by its parent aws_vpc (explicit import block often causes 'empty result' in AWS provider)",
    "aws_secretsmanager_secret_version": "managed automatically with its parent aws_secretsmanager_secret (explicit import requires exact Version UUID and is populated on apply)",
}

# Generic fallback attribute candidates
GENERIC_ID_CANDIDATES = [
    "name",
    "id",
    "bucket",
    "identifier",
    "account_id",
    "path",
    "key",
    "arn",
    "domain_name",
    "cluster_id",
    "replication_group_id",
    "filename",
    "title",
]
