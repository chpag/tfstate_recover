#!/usr/bin/env python3
"""
Terraform State Recovery Utility (tf-state-recover)
===================================================
A standalone CLI utility to reconstruct a Terraform state file (.tfstate)
directly from existing Terraform configuration (.tf files) when HCP Terraform (TFC)
or remote state is lost or inaccessible.

Supports:
- Terraform 1.5+ declarative 'import {}' blocks generation
- Legacy 'terraform import <addr> <id>' shell script generation
- Smart ID heuristic detection for AWS, Azure, GCP, Vault, K8s, GitHub, etc.
- Variable resolution (terraform.tfvars, local values, defaults)
- HCP TF / Cloud backend detacher (switches safely to local backend)
- Interactive and automated import execution
"""

import os
import sys
import re
import json
import argparse
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any

# ==============================================================================
# KNOWN RESOURCE ID HEURISTICS & ATTRIBUTE RESOLUTION MAP
# ==============================================================================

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

# ==============================================================================
# HCL PARSER (Robust token/block extractor without external dependencies)
# ==============================================================================

class ResourceInfo:
    def __init__(self, resource_type: str, resource_name: str, file_path: Path, raw_attributes: Dict[str, str], module_prefix: str = ""):
        self.resource_type = resource_type
        self.resource_name = resource_name
        self.file_path = file_path
        self.raw_attributes = raw_attributes
        self.module_prefix = module_prefix
        self.inferred_id: Optional[str] = None
        self.id_source: Optional[str] = None
        self.is_resolved: bool = False

    @property
    def address(self) -> str:
        if self.module_prefix:
            return f"{self.module_prefix}.{self.resource_type}.{self.resource_name}"
        return f"{self.resource_type}.{self.resource_name}"

    def __repr__(self) -> str:
        return f"<Resource {self.address} (id={self.inferred_id or 'UNKNOWN'})>"


class HCLParser:
    """Lightweight and robust HCL parser for extracting resource blocks and variable values."""

    @staticmethod
    def strip_comments(content: str) -> str:
        # Strip line comments (# and //) and block comments (/* */)
        # Be careful not to strip inside strings
        res = []
        in_string = False
        in_block_comment = False
        i = 0
        n = len(content)

        while i < n:
            c = content[i]
            # Handle block comments
            if in_block_comment:
                if c == '*' and i + 1 < n and content[i + 1] == '/':
                    in_block_comment = False
                    i += 2
                    continue
                i += 1
                continue

            # Handle strings
            if in_string:
                res.append(c)
                if c == '\\' and i + 1 < n:
                    res.append(content[i + 1])
                    i += 2
                    continue
                if c == '"':
                    in_string = False
                i += 1
                continue

            # Start of string
            if c == '"':
                in_string = True
                res.append(c)
                i += 1
                continue

            # Start of block comment
            if c == '/' and i + 1 < n and content[i + 1] == '*':
                in_block_comment = True
                i += 2
                continue

            # Start of line comment
            if (c == '#' or (c == '/' and i + 1 < n and content[i + 1] == '/')):
                # Skip to end of line
                while i < n and content[i] != '\n':
                    i += 1
                continue

            res.append(c)
            i += 1

        return "".join(res)

    @classmethod
    def extract_blocks(cls, content: str) -> List[Tuple[str, str, str, str]]:
        """
        Extract top-level blocks like:
        block_type "label1" "label2" { body }
        Returns list of (block_type, label1, label2, body_str)
        """
        clean_content = cls.strip_comments(content)
        pattern = re.compile(r'([a-zA-Z0-9_\-]+)\s+(?:"([^"]+)"|([a-zA-Z0-9_\-]+))?(?:\s+"([^"]+)")?\s*\{', re.MULTILINE)
        
        blocks = []
        pos = 0
        while True:
            match = pattern.search(clean_content, pos)
            if not match:
                break
            
            block_type = match.group(1)
            label1 = match.group(2) or match.group(3) or ""
            label2 = match.group(4) or ""
            
            # Find the matching closing bracket
            start_bracket = match.end() - 1
            bracket_depth = 1
            cur = start_bracket + 1
            in_str = False
            
            while cur < len(clean_content) and bracket_depth > 0:
                char = clean_content[cur]
                if in_str:
                    if char == '\\':
                        cur += 2
                        continue
                    if char == '"':
                        in_str = False
                else:
                    if char == '"':
                        in_str = True
                    elif char == '{':
                        bracket_depth += 1
                    elif char == '}':
                        bracket_depth -= 1
                cur += 1
            
            if bracket_depth == 0:
                body = clean_content[start_bracket + 1:cur - 1]
                blocks.append((block_type, label1, label2, body))
                pos = cur
            else:
                pos = match.end()
                
        return blocks

    @classmethod
    def parse_attributes(cls, body: str) -> Dict[str, str]:
        """Extract top-level key = value pairs from block body."""
        attrs = {}
        lines = body.splitlines()
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("//"):
                continue
            
            # Match: key = "value" or key = value
            m = re.match(r'^([a-zA-Z0-9_\.\-]+)\s*=\s*(.+)$', line)
            if m:
                key = m.group(1).strip()
                val = m.group(2).strip()
                # Clean trailing commas
                if val.endswith(","):
                    val = val[:-1].strip()
                # Clean enclosing quotes if string literal
                if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                    val = val[1:-1]
                attrs[key] = val
        return attrs

    @classmethod
    def load_tfvars(cls, root_dir: Path) -> Dict[str, str]:
        """Load variable values from terraform.tfvars or *.auto.tfvars or tfvars.json."""
        vars_map = {}
        
        # Check standard tfvars files
        for tfvars_path in list(root_dir.glob("*.tfvars")) + list(root_dir.glob("*.auto.tfvars")):
            try:
                content = tfvars_path.read_text(encoding="utf-8")
                clean = cls.strip_comments(content)
                for line in clean.splitlines():
                    m = re.match(r'^([a-zA-Z0-9_\-]+)\s*=\s*(".*?"|[^#\n]+)', line.strip())
                    if m:
                        k = m.group(1).strip()
                        v = m.group(2).strip()
                        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
                            v = v[1:-1]
                        vars_map[k] = v
            except Exception as e:
                print(f"[!] Warning reading {tfvars_path}: {e}")

        for tfvars_json in list(root_dir.glob("*.tfvars.json")) + list(root_dir.glob("*.auto.tfvars.json")):
            try:
                data = json.loads(tfvars_json.read_text(encoding="utf-8"))
                for k, v in data.items():
                    if isinstance(v, (str, int, float, bool)):
                        vars_map[k] = str(v)
            except Exception as e:
                print(f"[!] Warning reading {tfvars_json}: {e}")

        return vars_map


# ==============================================================================
# DISCOVERY & ID RESOLVER ENGINE
# ==============================================================================

class StateRecoverEngine:
    def __init__(self, root_dir: Path, recursive: bool = False):
        self.root_dir = root_dir.resolve()
        self.recursive = recursive
        self.variables: Dict[str, str] = {}
        self.resources: List[ResourceInfo] = []

    def scan(self) -> List[ResourceInfo]:
        """Scan directory for .tf files and extract all resource declarations, including modules."""
        self.variables = HCLParser.load_tfvars(self.root_dir)
        self.resources.clear()

        # Check for .terraform/modules/modules.json
        modules_json = self.root_dir / ".terraform" / "modules" / "modules.json"
        
        if modules_json.exists():
            print(f"[+] Detected initialized modules index: {modules_json.name}")
            try:
                data = json.loads(modules_json.read_text(encoding="utf-8"))
                mod_list = data.get("Modules", [])
                for mod in mod_list:
                    key = mod.get("Key", "")
                    mod_dir_rel = mod.get("Dir", ".")
                    mod_dir = (self.root_dir / mod_dir_rel).resolve()
                    
                    if not mod_dir.exists():
                        continue

                    if not key:
                        prefix = ""
                    else:
                        parts = key.split(".")
                        prefix = "module." + ".module.".join(parts)

                    self._scan_directory(mod_dir, prefix=prefix)
                return self.resources
            except Exception as e:
                print(f"[!] Could not parse modules.json: {e}. Falling back to standard scan.")

        # Standard file scanning
        self._scan_directory(self.root_dir, prefix="", recursive=self.recursive)
        return self.resources

    def _scan_directory(self, directory: Path, prefix: str = "", recursive: bool = False, allow_dot_terraform: bool = True):
        pattern = "**/*.tf" if recursive else "*.tf"
        tf_files = sorted(directory.glob(pattern))
        tf_files = [f for f in tf_files if not f.name.startswith("imports")]
        if not allow_dot_terraform:
            tf_files = [f for f in tf_files if ".terraform" not in f.parts]

        for tf_file in tf_files:
            try:
                content = tf_file.read_text(encoding="utf-8")
            except Exception as e:
                print(f"[!] Could not read {tf_file}: {e}")
                continue

            blocks = HCLParser.extract_blocks(content)
            for btype, label1, label2, body in blocks:
                if btype == "variable" and label1:
                    var_name = label1
                    var_attrs = HCLParser.parse_attributes(body)
                    if "default" in var_attrs and var_name not in self.variables:
                        self.variables[var_name] = var_attrs["default"]

                if btype == "resource" and label1 and label2:
                    rtype = label1
                    rname = label2
                    attrs = HCLParser.parse_attributes(body)
                    res = ResourceInfo(rtype, rname, tf_file, attrs, module_prefix=prefix)
                    self.resolve_id(res)
                    self.resources.append(res)

    def substitute_variables(self, expr: str) -> str:
        """Substitute var.xxx or ${var.xxx} or simple string interpolation."""
        if not expr:
            return expr

        # Pattern for var.name or ${var.name}
        def repl(match):
            var_name = match.group(1) or match.group(2)
            if var_name in self.variables:
                return str(self.variables[var_name])
            return match.group(0)

        res = re.sub(r'\$\{var\.([a-zA-Z0-9_\-]+)\}|var\.([a-zA-Z0-9_\-]+)', repl, expr)
        # Strip remaining quotes or formatting
        res = res.strip('"\'')
        return res

    def resolve_id(self, res: ResourceInfo):
        """Deduce cloud resource ID using rules and attributes."""
        rtype = res.resource_type
        attrs = res.raw_attributes

        # 1. Check specific rules for this resource type
        candidates = RESOURCE_ID_RULES.get(rtype, [])
        for cand in candidates:
            if cand in attrs:
                raw_val = attrs[cand]
                val = self.substitute_variables(raw_val)
                # Check if resolved to literal (no unresolved expressions)
                if not re.search(r'[a-zA-Z0-9_]+\.[a-zA-Z0-9_]+', val):
                    res.inferred_id = val
                    res.id_source = f"attribute '{cand}'"
                    res.is_resolved = True
                    return
                else:
                    res.inferred_id = val
                    res.id_source = f"expression '{cand}'"
                    return

        # 2. Check generic candidates
        for cand in GENERIC_ID_CANDIDATES:
            if cand in attrs:
                raw_val = attrs[cand]
                val = self.substitute_variables(raw_val)
                if not re.search(r'[a-zA-Z0-9_]+\.[a-zA-Z0-9_]+', val):
                    res.inferred_id = val
                    res.id_source = f"generic attribute '{cand}'"
                    res.is_resolved = True
                    return
                else:
                    res.inferred_id = val
                    res.id_source = f"generic expression '{cand}'"
                    return

        # 3. Fallback: resource name itself for certain common patterns or placeholder
        if rtype.startswith("aws_") or rtype.startswith("azurerm_") or rtype.startswith("google_"):
            res.inferred_id = res.resource_name
            res.id_source = "resource name fallback (verify manually)"
        else:
            res.inferred_id = res.resource_name
            res.id_source = "default fallback"


# ==============================================================================
# CODE GENERATORS & BACKEND DETACHER
# ==============================================================================

class StateRecoverGenerator:
    @staticmethod
    def generate_imports_tf(resources: List[ResourceInfo], output_path: Path) -> None:
        """Generate Terraform 1.5+ declarative 'import {}' blocks."""
        lines = [
            "// ============================================================================",
            "// Generated by tf-state-recover for Terraform >= 1.5",
            "// Run 'terraform plan' to verify, then 'terraform apply' to populate state.",
            "// Delete this file once your state is restored.",
            "// ============================================================================",
            ""
        ]

        resolved_count = 0
        manual_count = 0

        for r in resources:
            is_resolved = r.is_resolved
            val = r.inferred_id or f"TODO_SET_{r.resource_name.upper()}_ID"
            
            if is_resolved:
                resolved_count += 1
                lines.append(f"# Source: {r.file_path.name} ({r.id_source})")
                lines.append("import {")
                lines.append(f"  to = {r.address}")
                lines.append(f'  id = "{val}"')
                lines.append("}")
                lines.append("")
            else:
                manual_count += 1
                lines.append(f"# [!] ATTENTION: Verify ID from cloud provider ({r.id_source})")
                lines.append(f"# File: {r.file_path.name}")
                lines.append("import {")
                lines.append(f"  to = {r.address}")
                lines.append(f'  id = "{val}"')
                lines.append("}")
                lines.append("")

        output_path.write_text("\n".join(lines), encoding="utf-8")
        print(f"\n[+] Generated Terraform import configuration: {output_path}")
        print(f"    - Automatically resolved: {resolved_count}")
        print(f"    - Requires ID confirmation: {manual_count}")

    @staticmethod
    def generate_import_script(resources: List[ResourceInfo], output_path: Path) -> None:
        """Generate legacy 'terraform import' shell script."""
        lines = [
            "#!/usr/bin/env bash",
            "# ============================================================================",
            "# Generated by tf-state-recover (Legacy CLI Import Script)",
            "# Run './import_script.sh' to import resources one by one into state.",
            "# ============================================================================",
            "set -e",
            "",
            "echo '==> Starting Terraform state recovery import...'",
            ""
        ]

        for r in resources:
            val = r.inferred_id or f"<INPUT_{r.resource_name.upper()}_ID>"
            lines.append(f"# Resource: {r.address} (from {r.file_path.name})")
            lines.append(f'echo "--> Importing {r.address} with ID: {val}"')
            lines.append(f'terraform import "{r.address}" "{val}" || echo "[!] Failed to import {r.address}"')
            lines.append("")

        lines.append("echo '==> Import completed! Run terraform plan to check diff.'")
        
        output_path.write_text("\n".join(lines), encoding="utf-8")
        # Make executable
        try:
            output_path.chmod(output_path.stat().st_mode | 0o755)
        except Exception:
            pass
        print(f"\n[+] Generated shell import script: {output_path}")

    @staticmethod
    def detach_hcp_backend(root_dir: Path) -> bool:
        """
        Check for HCP Terraform / Terraform Cloud / Remote backend blocks
        and comment or replace them to enable local backend for state recovery.
        """
        modified = False
        for tf_file in root_dir.glob("*.tf"):
            try:
                content = tf_file.read_text(encoding="utf-8")
            except Exception:
                continue

            # Look for cloud { ... } or backend "remote" { ... } with proper nested brace matching
            new_content = content
            file_modified = False

            for pattern_str in [r'\bcloud\s*\{', r'\bbackend\s+"(?:remote|cloud)"\s*\{']:
                m = re.search(pattern_str, new_content)
                if m:
                    start_idx = m.start()
                    brace_start = m.end() - 1
                    depth = 1
                    curr = brace_start + 1
                    in_str = False

                    while curr < len(new_content) and depth > 0:
                        ch = new_content[curr]
                        if in_str:
                            if ch == '\\':
                                curr += 2
                                continue
                            if ch == '"':
                                in_str = False
                        else:
                            if ch == '"':
                                in_str = True
                            elif ch == '{':
                                depth += 1
                            elif ch == '}':
                                depth -= 1
                        curr += 1

                    if depth == 0:
                        full_block = new_content[start_idx:curr]
                        commented = "\n".join([f"# {line}" for line in full_block.splitlines()])
                        new_content = new_content[:start_idx] + f"# Commented out by tf-state-recover for local recovery\n{commented}" + new_content[curr:]
                        file_modified = True

            if file_modified:
                print(f"[i] Found HCP / Cloud backend configuration in {tf_file.name}")
                backup_file = tf_file.with_suffix(".tf.bak_hcp")
                backup_file.write_text(content, encoding="utf-8")
                print(f"    -> Saved backup to {backup_file.name}")
                tf_file.write_text(new_content, encoding="utf-8")
                print(f"    -> Converted {tf_file.name} to use local backend.")
                modified = True

        return modified


# ==============================================================================
# CLI COMMANDS & INTERACTIVE WORKFLOW
# ==============================================================================

def print_banner():
    print(r"""
 ╔═══════════════════════════════════════════════════════════════╗
 ║         TERRAFORM STATE RECOVERY UTILITY (tf-state-recover)   ║
 ║         Rebuild .tfstate from code when HCP TF is lost        ║
 ╚═══════════════════════════════════════════════════════════════╝
    """)


def main():
    print_banner()
    parser = argparse.ArgumentParser(
        description="Reconstruct Terraform state from HCL code when HCP TF / remote state is lost.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Typical Recovery Workflow:
  1. Detach HCP TF backend:
       python3 tf_state_recover.py --detach-hcp
  2. Initialize local Terraform:
       terraform init
  3. Scan code and generate imports.tf (Terraform >= 1.5):
       python3 tf_state_recover.py --generate-imports
  4. Review generated 'imports.tf' and adjust any ID marked with TODO.
  5. Apply the imports to create the new state file:
       terraform plan
       terraform apply
  6. Clean up:
       rm imports.tf
  7. Verify:
       terraform plan  (should show 0 changes)
        """
    )

    parser.add_argument("-d", "--dir", default=".", help="Directory containing Terraform files (default: current directory)")
    parser.add_argument("-r", "--recursive", action="store_true", help="Scan subdirectories recursively")
    parser.add_argument("--detach-hcp", action="store_true", help="Comment out HCP Terraform / cloud / remote backend to allow local init")
    parser.add_argument("--generate-imports", action="store_true", help="Generate 'imports.tf' (Terraform 1.5+ declarative blocks)")
    parser.add_argument("--generate-script", action="store_true", help="Generate 'import_script.sh' (legacy CLI import commands)")
    parser.add_argument("--list", action="store_true", help="List all discovered resources and their inferred IDs")
    parser.add_argument("-o", "--output", help="Custom output file path for imports.tf or script")
    parser.add_argument("--auto-apply", action="store_true", help="Run terraform init, plan and apply with generated imports (with confirmation)")

    args = parser.parse_args()
    target_dir = Path(args.dir).resolve()

    if not target_dir.exists():
        print(f"[X] Directory does not exist: {target_dir}")
        sys.exit(1)

    print(f"[*] Target Directory: {target_dir}")

    # 1. Detach HCP Backend if requested or if cloud blocks are detected
    if args.detach_hcp:
        detached = StateRecoverGenerator.detach_hcp_backend(target_dir)
        if not detached:
            print("[i] No active HCP TF / Cloud backend block detected to detach.")
        else:
            print("[+] Backend detached. You can now safely run 'terraform init'.")

    # 2. Scan resources
    engine = StateRecoverEngine(target_dir, recursive=args.recursive)
    resources = engine.scan()

    if not resources:
        print("[!] No Terraform resource declarations found in target directory.")
        if not args.detach_hcp:
            print("    Check the path with -d / --dir or add -r for recursive scanning.")
        return

    print(f"[+] Found {len(resources)} resource(s) across configuration files.")
    
    # 3. Handle --list or default overview
    if args.list or (not args.generate_imports and not args.generate_script and not args.auto_apply and not args.detach_hcp):
        print("\n" + "=" * 80)
        print(f"{'RESOURCE ADDRESS':<45} | {'INFERRED ID':<25} | {'STATUS'}")
        print("-" * 80)
        for r in resources:
            status = "✓ RESOLVED" if r.is_resolved else "? TO CONFIRM"
            inferred = (r.inferred_id[:22] + "...") if r.inferred_id and len(r.inferred_id) > 25 else (r.inferred_id or "UNKNOWN")
            print(f"{r.address:<45} | {inferred:<25} | {status}")
        print("=" * 80)
        print(f"\n[i] Run with '--generate-imports' to create 'imports.tf' (Terraform 1.5+)")
        print(f"[i] Run with '--generate-script' to create 'import_script.sh' (Legacy CLI)")
        print(f"[i] Run with '--detach-hcp' to disable HCP backend and recover locally")

    # 4. Generate imports.tf
    if args.generate_imports:
        out_file = Path(args.output) if args.output else target_dir / "imports.tf"
        StateRecoverGenerator.generate_imports_tf(resources, out_file)
        print(f"\n[NEXT STEPS]")
        print(f"  1. Review '{out_file.name}' and adjust any IDs if needed.")
        print(f"  2. Run 'terraform plan' to preview state reconstruction.")
        print(f"  3. Run 'terraform apply' to write to 'terraform.tfstate'.")
        print(f"  4. Remove '{out_file.name}' when completed.")

    # 5. Generate legacy shell script
    if args.generate_script:
        out_file = Path(args.output) if args.output else target_dir / "import_script.sh"
        StateRecoverGenerator.generate_import_script(resources, out_file)
        print(f"\n[NEXT STEPS]")
        print(f"  1. Review and edit '{out_file.name}'.")
        print(f"  2. Run './{out_file.name}' to import into local state.")

    # 6. Auto-apply workflow
    if args.auto_apply:
        print("\n[*] Starting Guided Recovery...")
        # Check backend
        StateRecoverGenerator.detach_hcp_backend(target_dir)
        
        # Run terraform init
        print("\n===> Running 'terraform init'...")
        subprocess.run(["terraform", "init"], cwd=str(target_dir), check=False)
        
        # Generate imports.tf
        imports_file = target_dir / "imports.tf"
        StateRecoverGenerator.generate_imports_tf(resources, imports_file)
        
        print("\n===> Running 'terraform plan' with import blocks...")
        subprocess.run(["terraform", "plan"], cwd=str(target_dir), check=False)
        
        confirm = input("\n[?] Do you want to execute 'terraform apply' to regenerate the state? [y/N]: ").strip().lower()
        if confirm == 'y':
            subprocess.run(["terraform", "apply"], cwd=str(target_dir), check=False)
            print("\n[+] State regeneration complete! You can now remove imports.tf.")


if __name__ == "__main__":
    main()
