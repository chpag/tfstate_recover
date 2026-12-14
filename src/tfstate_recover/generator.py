# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

"""Code generators (imports.tf, variables_to_resolve.tfvars, legacy shell script) and backend / module rewriting."""

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .constants import OPTIONAL_IMPORT_TYPES, RESOLVE_FILE_NAME
from .engine import StateRecoverEngine
from .models import ResourceInfo


class StateRecoverGenerator:
    # Placeholder left in a resolved expression where a not-yet-known random_id.<name>.hex belongs
    RID_TOKEN = re.compile(r'@RID\(([^:)]*):([^)]*)\)@')

    # Ready-made AWS CLI listings (one name per line) for resources whose ID is their name
    AWS_LIST_CMDS = {
        "aws_key_pair": "aws ec2 describe-key-pairs --query 'KeyPairs[].KeyName' --output text",
        "aws_cloudwatch_log_group": "aws logs describe-log-groups --query 'logGroups[].logGroupName' --output text",
        "aws_s3_bucket": "aws s3api list-buckets --query 'Buckets[].Name' --output text",
        "aws_iam_role": "aws iam list-roles --query 'Roles[].RoleName' --output text",
        "aws_iam_policy": "aws iam list-policies --scope Local --query 'Policies[].PolicyName' --output text",
        "aws_iam_instance_profile": "aws iam list-instance-profiles --query 'InstanceProfiles[].InstanceProfileName' --output text",
        "aws_security_group": "aws ec2 describe-security-groups --query 'SecurityGroups[].GroupName' --output text",
        "aws_lb": "aws elbv2 describe-load-balancers --query 'LoadBalancers[].LoadBalancerName' --output text",
        "aws_lb_target_group": "aws elbv2 describe-target-groups --query 'TargetGroups[].TargetGroupName' --output text",
        "aws_autoscaling_group": "aws autoscaling describe-auto-scaling-groups --query 'AutoScalingGroups[].AutoScalingGroupName' --output text",
        "aws_launch_template": "aws ec2 describe-launch-templates --query 'LaunchTemplates[].LaunchTemplateName' --output text",
        "aws_db_subnet_group": "aws rds describe-db-subnet-groups --query 'DBSubnetGroups[].DBSubnetGroupName' --output text",
        "aws_rds_cluster": "aws rds describe-db-clusters --query 'DBClusters[].DBClusterIdentifier' --output text",
        "aws_rds_cluster_parameter_group": "aws rds describe-db-cluster-parameter-groups --query 'DBClusterParameterGroups[].DBClusterParameterGroupName' --output text",
        "aws_db_parameter_group": "aws rds describe-db-parameter-groups --query 'DBParameterGroups[].DBParameterGroupName' --output text",
        "aws_kms_alias": "aws kms list-aliases --query 'Aliases[].AliasName' --output text",
        "aws_secretsmanager_secret": "aws secretsmanager list-secrets --query 'SecretList[].Name' --output text",
        "aws_elasticache_replication_group": "aws elasticache describe-replication-groups --query 'ReplicationGroups[].ReplicationGroupId' --output text",
    }

    @classmethod
    def classify_unresolved(cls, r: ResourceInfo) -> Tuple[str, str, List[Tuple[str, str]]]:
        """
        Split an unresolved resource in two groups:
          'variables': a variable with NO value at all (no default, not set by the caller) blocks the ID
          'other'    : everything else, with the reason
        Returns (group, reason, [(module key, variable)]).
        """
        val = r.inferred_id or ""
        causes = r.unknown_causes
        if r.import_id_note:
            return "other", f"import ID is {r.import_id_note}, not the name in the code: only terraform query can give it", []
        if (r.id_source or "").startswith("its ID comes from"):
            return "other", "child resource: its ID is built from a parent that is not resolved yet", []
        has_rid = "@RID(" in val or r.resource_type == "random_id"
        var_list = sorted({(c[1], c[2]) for c in causes if c[0] == "var"})
        if var_list:
            return "variables", "also depends on random_id" if has_rid else "", var_list
        if has_rid:
            return "other", "depends on a random_id (see the random_id block for how to find it)", []
        kinds = {c[1] for c in causes if c[0] == "expr"}
        if "ref" in kinds:
            return "other", "references another resource / data source (value known only once created)", []
        if "each" in kinds:
            return "other", "depends on a for_each / count key", []
        if kinds:
            return "other", "expression that could not be evaluated (unsupported syntax or function)", []
        if "fallback" in (r.id_source or ""):
            return "other", "no ID attribute found in the code (resource name used as a guess)", []
        return "other", "other expression that could not be evaluated", []

    @classmethod
    def generate_variables_file(cls, engine: "StateRecoverEngine", resources: List[ResourceInfo], output_path: Path) -> int:
        """
        Write variables_to_resolve.tfvars: the input variables (var.xxx) that block the resolution of IDs.
        Values already provided by the user are kept; missing ones are listed with an empty value.
        Returns the number of variables still to fill in.
        """
        # (module path, variable) -> resources blocked by it
        blocked: Dict[Tuple[str, str], List[ResourceInfo]] = {}
        for r in resources:
            if r.is_resolved and StateRecoverEngine.is_valid_hcl_id(r.inferred_id or ""):
                continue
            group, _, var_list = cls.classify_unresolved(r)
            if group != "variables":
                continue
            for mod_key, v in var_list:
                blocked.setdefault((mod_key.replace("/", "."), v), []).append(r)

        provided = dict(engine.var_overrides)
        if not blocked and not provided:
            # Nothing to ask: an older generated file (only empty entries, no value of yours) is obsolete
            if output_path.exists():
                output_path.unlink()
                print(f"[i] No input variable is needed anymore: removed obsolete {output_path.name}")
            return 0

        def full_key(mod: str, var: str) -> str:
            return f"{mod}.{var}" if mod else var

        def short(v: str) -> str:
            v = " ".join(v.split())
            return v if len(v) <= 100 else v[:97] + "..."

        def describe(mod: str, var: str) -> List[str]:
            decl = engine.var_decls.get((mod, var), {})
            out = []
            if decl.get("description"):
                out.append(f"# {decl['description'].strip()}")
            if decl.get("type"):
                out.append(f"# type: {short(decl['type'])}")
            if decl.get("default") is not None:
                out.append(f"# default in code: {short(decl['default'])}")
            elif decl:
                out.append("# no default: required variable")
            given = engine.var_inputs.get((mod, var))
            if given:
                out.append(f"# value passed by the calling module: {short(given)}")
            return out

        lines = [
            "# ============================================================================",
            f"# {RESOLVE_FILE_NAME} -- generated by tfstate-recover",
            "#",
            "# Input variables whose value is needed to rebuild the IDs of resources to import.",
            "# Fill in the empty values below, then re-run:  tfstate_recover.py --generate-imports",
            "#",
            "# Key format:  <variable>                    variable of the root module",
            "#              <module>.<variable>           variable of a child module (path as in 'module.<a>.module.<b>' -> a.b)",
            "# Values are HCL expressions: \"text\" for a string, 42, true... Leave a value empty (\"\") to skip it.",
            "# This file is read by the script only: it is NOT a Terraform variable file.",
            "# ============================================================================",
            "",
        ]

        if provided:
            lines.append("# ---- Values you already provided (kept as is) ----")
            for k, v in provided.items():
                lines.append(f"{k} = {v}")
            lines.append("")

        todo = {k: v for k, v in blocked.items() if full_key(*k) not in provided}
        todo_count = 0
        if todo:
            lines.append("# ---- Step 1: input variables still missing ----")
            lines.append("")
            for (mod, var), users in sorted(todo.items()):
                todo_count += 1
                lines.extend(describe(mod, var))
                lines.append(f"# blocks {len(users)} import(s), e.g. {users[0].address}")
                lines.append(f'{full_key(mod, var)} = ""')
                lines.append("")

        output_path.write_text("\n".join(lines), encoding="utf-8")
        return todo_count

    @classmethod
    def unresolved_summary(cls, unresolved: List[ResourceInfo]) -> List[str]:
        """Header lines splitting unresolved resources between input-variable ones and the rest."""
        group_vars: List[Tuple[ResourceInfo, str, List[Tuple[str, str]]]] = []
        group_other: Dict[str, List[ResourceInfo]] = {}
        for r in unresolved:
            group, reason, var_list = cls.classify_unresolved(r)
            if group == "variables":
                group_vars.append((r, reason, var_list))
            else:
                group_other.setdefault(reason, []).append(r)

        n_other = sum(len(v) for v in group_other.values())
        lines = [
            "// ============================================================================",
            f"// UNRESOLVED IDs: {len(unresolved)}  (A: input variables = {len(group_vars)}, B: other = {n_other})",
            "// ============================================================================",
            "//",
            f"// A) Depend on INPUT VARIABLES not statically resolvable ({len(group_vars)})",
            "//    -> give the variable a value (terraform.tfvars / default / module argument) and re-run.",
        ]
        for r, reason, var_list in group_vars:
            note = f"  [{reason}]" if reason else ""
            names = ", ".join((f"{m}." if m else "") + f"var.{v}" for m, v in var_list)
            lines.append(f"//    {r.address}  <-  {names}{note}")
        lines.append("//")
        lines.append(f"// B) Everything else ({n_other})")
        for reason, items in sorted(group_other.items(), key=lambda kv: -len(kv[1])):
            lines.append(f"//    - {reason}: {len(items)}")
            for r in items:
                lines.append(f"//        {r.address}")
        lines.append("//")
        lines.append("")
        return lines

    @classmethod
    def pretty_tokens(cls, text: str) -> str:
        """Display random_id placeholders in a readable way."""
        return cls.RID_TOKEN.sub(lambda m: f"<RID:{m.group(2)}>", text)

    @classmethod
    def _grep_regex(cls, pattern: str, hex_len: Optional[int]) -> str:
        """Build an anchored 'grep -E' regex from a name pattern containing random_id placeholders."""
        hex_re = f"[0-9a-f]{{{hex_len}}}" if hex_len else "[0-9a-f]+"

        def literal(s: str) -> str:
            out = []
            for i, seg in enumerate(re.split(r'(\$\{[^}]*\}|(?<![\w.])(?:var|local)\.[A-Za-z0-9_\-]+)', s)):
                out.append(".*" if i % 2 else re.sub(r'([.^$*+?(){}\[\]|\\])', r'\\\1', seg))
            return "".join(out)

        parts, pos = [], 0
        for m in cls.RID_TOKEN.finditer(pattern):
            parts.append(literal(pattern[pos:m.start()]))
            parts.append(hex_re)
            pos = m.end()
        parts.append(literal(pattern[pos:]))
        return "^" + "".join(parts) + "$"

    @classmethod
    def random_id_hints(cls, r: ResourceInfo, resources: List[ResourceInfo]) -> List[str]:
        """Comment lines explaining how to find the value of an unresolved random_id in the cloud provider."""
        name = r.resource_name
        key = r.module_key
        users, seen = [], set()
        for o in resources:
            val = o.inferred_id or ""
            for m in cls.RID_TOKEN.finditer(val):
                if m.group(1) == key and m.group(2) == name and (o.resource_type, val) not in seen:
                    seen.add((o.resource_type, val))
                    users.append(o)
                    break
        try:
            byte_len: Optional[int] = int(r.raw_attributes.get("byte_length", ""))
        except ValueError:
            byte_len = None
        hex_len = byte_len * 2 if byte_len else None

        full_addr = f"module.{key.replace('/', '.module.')}.random_id.{name}" if key else f"random_id.{name}"
        lines = [
            "# [?] random_id has NO cloud object: it only exists in the lost state.",
            "#     Its value is embedded in the names of the resources listed below.",
            "#     Once you found the hex value, provide it with ONE of:",
            f"#       python3 tfstate_recover.py -d . --generate-imports --random-id {name}=<HEX>",
            f'#       recover.tfvars (next to your .tf files, ignored by terraform):  random_id_{name} = "<HEX>"',
            f"#     (use --random-id {full_addr}=<HEX> if several random_id share the name '{name}')",
        ]
        if hex_len:
            lines.append(f"#     Expected: {hex_len} hex characters (byte_length = {byte_len}).")

        if not users:
            lines.append("#     No resource name built from this random_id.hex was found in the code:")
            lines.append("#     look where its value is consumed (.b64_std / .b64_url / .dec) and use that value instead.")
            return lines

        # Most useful first: known listing command, then plain names (no function calls)
        users.sort(key=lambda o: ("(" in (o.inferred_id or ""), o.resource_type not in cls.AWS_LIST_CMDS))
        lines.append("#     Where to look (resources whose name contains it):")
        for o in users[:3]:
            pattern = o.inferred_id or ""
            lines.append(f"#       {o.address}  ->  {cls.pretty_tokens(pattern)}")
            cmd = cls.AWS_LIST_CMDS.get(o.resource_type)
            if cmd:
                regex = cls._grep_regex(pattern, hex_len)
                lines.append(f"#         {cmd} | tr '\\t' '\\n' | grep -E '{regex}'")
            else:
                lines.append(f"#         (no ready-made command for {o.resource_type}: search its name in the console)")
        if len(users) > 3:
            lines.append(f"#       ... and {len(users) - 3} other resource(s) using it")
        return lines


    @staticmethod
    def expand_from_plan_json(resources: List[ResourceInfo], plan: dict) -> Tuple[List[ResourceInfo], List[str]]:
        """
        Expand scanned resources into the exact instances Terraform plans to create.
        Uses real count indexes / for_each keys, and drops resources whose count/for_each is empty.
        Returns (expanded resources, addresses present in the plan but not found in scanned code).
        """
        by_key: Dict[Tuple[str, str, str], List[ResourceInfo]] = {}
        for r in resources:
            by_key.setdefault((r.module_prefix, r.resource_type, r.resource_name), []).append(r)
        expanded: List[ResourceInfo] = []
        unmatched: List[str] = []

        for rc in plan.get("resource_changes", []):
            if rc.get("mode") != "managed":
                continue
            module_path = re.sub(r'\[[^\]]*\]', '', rc.get("module_address", ""))
            same = by_key.get((module_path, rc["type"], rc["name"]), [])
            # for_each already evaluated by the scan: pick the instance with the key of the plan, else the first one
            keyed = next((r for r in same if r.instance_key is not None and r.instance_key == str(rc.get("index"))), None)
            src = keyed or (same[0] if same else None)
            if src is None:
                unmatched.append(rc["address"])
                continue
            inst = ResourceInfo(src.resource_type, src.resource_name, src.file_path, src.raw_attributes, src.module_prefix)
            inst.inferred_id, inst.id_source, inst.is_resolved = src.inferred_id, src.id_source, src.is_resolved
            inst.unknown_causes, inst.import_id_note, inst.ref_values = src.unknown_causes, src.import_id_note, src.ref_values
            inst.name_hints, inst.attr_hints = src.name_hints, src.attr_hints
            inst.instance_key = src.instance_key
            if src.uses_count_index and not rc["address"].endswith("[0]"):
                # computed with count.index = 0: it says nothing about the other instances
                inst.is_resolved, inst.name_hints, inst.attr_hints, inst.ref_values = False, [], [], {}
                inst.id_source = "depends on count.index (only the first instance is computed)"
            elif src.instance_key is not None and keyed is None:
                # the scan expanded this for_each, but not to the key of the plan: the ID of another key says nothing about it
                inst.is_resolved, inst.name_hints, inst.attr_hints, inst.ref_values = False, [], [], {}
                inst.id_source = "the plan has an instance key the scan did not compute"
            inst.address_override = rc["address"]
            expanded.append(inst)

        return expanded, unmatched

    @staticmethod
    def load_plan_json(target_dir: Path, skip_files: List[Path]) -> Optional[dict]:
        """Run 'terraform plan' (without import blocks) and return its JSON representation."""
        import shutil
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            moved = []
            try:
                # Existing import blocks may be invalid and would make the plan fail
                for f in skip_files:
                    if f.exists():
                        backup = Path(tmp) / f.name
                        shutil.move(str(f), str(backup))
                        moved.append((backup, f))

                plan_file = Path(tmp) / "plan.bin"
                proc = subprocess.run(
                    ["terraform", "plan", "-refresh=false", "-lock=false", "-input=false", "-no-color", f"-out={plan_file}"],
                    cwd=str(target_dir), capture_output=True, text=True)
                if proc.returncode != 0:
                    print("[!] 'terraform plan' failed (check AWS credentials / provider access):")
                    print("\n".join(proc.stdout.splitlines()[-25:]) + proc.stderr[-1500:])
                    return None
                show = subprocess.run(["terraform", "show", "-json", str(plan_file)],
                                      cwd=str(target_dir), capture_output=True, text=True)
                if show.returncode != 0:
                    print(f"[!] 'terraform show -json' failed: {show.stderr[-1500:]}")
                    return None
                # Provider dev-overrides may print warnings before the JSON document
                out = show.stdout
                return json.loads(out[out.index("{"):])
            finally:
                for backup, original in moved:
                    shutil.move(str(backup), str(original))


    IMPORT_BLOCK = re.compile(r'((?:[ \t]*(?:#|//)[^\n]*\n)*)[ \t]*import \{\s*to\s*=\s*(\S+)\s*id\s*=\s*"([^"]*)"', re.M)

    @classmethod
    def resolved_in_text(cls, text: str) -> Dict[str, str]:
        """address -> id of the import blocks of a generated imports.tf that held a real ID (not a TODO / to-confirm guess)."""
        return {m.group(2): m.group(3) for m in cls.IMPORT_BLOCK.finditer(text)
                if "ATTENTION" not in m.group(1) and not m.group(3).startswith("TODO_CONFIRM")}

    @staticmethod
    def generate_imports_tf(resources: List[ResourceInfo], output_path: Path) -> Optional[List[str]]:
        """
        Generate Terraform 1.5+ declarative 'import {}' blocks with strict HCL syntax validity.
        Returns the addresses resolved now and not in the previous file (None when there was no previous file).
        """
        lines = [
            "// ============================================================================",
            "// Generated by tfstate-recover for Terraform >= 1.5",
            "// Run 'terraform plan' to verify, then 'terraform apply' to populate state.",
            "// Delete this file once your state is restored.",
            "// ============================================================================",
            ""
        ]

        resolved_count = 0
        manual_count = 0
        unresolved: List[ResourceInfo] = []

        for r in resources:
            raw_val = r.inferred_id or ""
            # Clean raw expression to single line for comments
            clean_expr_comment = " ".join(StateRecoverGenerator.pretty_tokens(raw_val).replace("\n", " ").split())
            if len(clean_expr_comment) > 60:
                clean_expr_comment = clean_expr_comment[:57] + "..."

            if r.resource_type in OPTIONAL_IMPORT_TYPES:
                reason = OPTIONAL_IMPORT_TYPES[r.resource_type]
                lines.append(f"# Note: {r.resource_type} is {reason}.")
                lines.append(f"# Source: {r.file_path.name} ({r.id_source})")
                lines.append("#import {")
                lines.append(f"#  to = {r.address}")
                lines.append(f'#  id = "{raw_val or r.resource_name}"')
                lines.append("#}")
                lines.append("")
                if r.is_resolved and StateRecoverEngine.is_valid_hcl_id(raw_val):
                    resolved_count += 1
            elif r.is_resolved and StateRecoverEngine.is_valid_hcl_id(raw_val):
                resolved_count += 1
                lines.append(f"# Source: {r.file_path.name} ({r.id_source})")
                lines.append("import {")
                lines.append(f"  to = {r.address}")
                lines.append(f'  id = "{raw_val}"')
                lines.append("}")
                lines.append("")
            else:
                manual_count += 1
                unresolved.append(r)
                # If inferred_id is a clean string (like resource name fallback), use it, otherwise use TODO placeholder
                safe_id = raw_val if StateRecoverEngine.is_valid_hcl_id(raw_val) else f"TODO_CONFIRM_{r.resource_name.upper()}_ID"
                
                lines.append(f"# [!] ATTENTION: Verify ID from cloud provider ({r.id_source})")
                if r.resource_type == "random_id":
                    lines.extend(StateRecoverGenerator.random_id_hints(r, resources))
                if r.query_candidates:
                    lines.append("# [?] terraform query found object(s) that may fit this name, but it could not decide. Check, then set the id:")
                    lines.extend(f"#       {c}" for c in r.query_candidates)
                if clean_expr_comment and clean_expr_comment != safe_id:
                    lines.append(f"# Raw expr: {clean_expr_comment}")
                lines.append(f"# File: {r.file_path.name}")
                lines.append("import {")
                lines.append(f"  to = {r.address}")
                lines.append(f'  id = "{safe_id}"')
                lines.append("}")
                lines.append("")

        if unresolved:
            lines[6:6] = StateRecoverGenerator.unresolved_summary(unresolved)

        content = "\n".join(lines)
        previous = output_path.read_text(encoding="utf-8") if output_path.exists() else None
        gained: Optional[List[str]] = None
        # The file may have been edited by hand: keep the previous version (not named *.tf, so Terraform ignores it)
        if output_path.exists() and output_path.read_text(encoding="utf-8") != content:
            backup = output_path.with_name(f"{output_path.name}.bak.{datetime.now():%Y%m%d-%H%M%S}")
            shutil.copy2(output_path, backup)
            print(f"[+] Previous {output_path.name} saved as {backup.name}")
        output_path.write_text(content, encoding="utf-8")
        print(f"\n[+] Generated Terraform import configuration: {output_path}")
        print(f"    - Automatically resolved: {resolved_count}")
        print(f"    - Requires ID confirmation: {manual_count}")
        if previous is not None:
            before = StateRecoverGenerator.resolved_in_text(previous)
            now = {r.address: r.inferred_id for r in resources if r.is_resolved and r.resource_type not in OPTIONAL_IMPORT_TYPES
                   and StateRecoverEngine.is_valid_hcl_id(r.inferred_id or "")}
            gained = [a for a in now if a not in before]
            lost = [a for a in before if a not in now]
            print(f"    - Compared with the previous {output_path.name}: {len(before)} resolved -> {len(now)} resolved, "
                  f"{len(gained)} new ID(s)")
            for a in gained:
                print(f"        + {a}")
            if lost:
                print(f"[!] {len(lost)} ID(s) held by the previous file are not resolved any more (hand edits are in the backup):")
                for a in lost:
                    print(f"        - {a}")
        if unresolved:
            by_group: Dict[str, int] = {}
            for r in unresolved:
                g = StateRecoverGenerator.classify_unresolved(r)[0]
                by_group[g] = by_group.get(g, 0) + 1
            print(f"        A) depend on input variables: {by_group.get('variables', 0)}")
            print(f"        B) other: {by_group.get('other', 0)}  (details in the header of {output_path.name})")
        return gained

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
                        new_content = new_content[:start_idx] + f"# Commented out by tfstate-recover for local recovery\n{commented}" + new_content[curr:]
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

    @staticmethod
    def localize_private_modules(root_dir: Path, custom_modules_dir: Optional[Path] = None) -> bool:
        """
        Scan .tf files for module sources from Private Module Registry (e.g. app.terraform.io/...)
        and replace them with local paths. Also comments out 'version = "..."'.

        Every private module MUST be present locally in the modules directory
        (<root_dir>/modules by default, or --modules-dir). If any is missing, nothing is
        modified and the script exits with an error.
        """
        modules_root = (custom_modules_dir if custom_modules_dir else root_dir / "modules").resolve()

        modified_any = False
        missing: List[str] = []
        pending_writes: List[Tuple[Path, str, str]] = []  # (file, original content, new content)

        for tf_file in sorted(root_dir.glob("*.tf")):
            try:
                content = tf_file.read_text(encoding="utf-8")
            except Exception:
                continue

            # Match module blocks with remote/private registry sources (e.g. app.terraform.io/<org>/<name>/<provider>)
            pattern = re.compile(
                r'module\s+"([^"]+)"\s*\{([^}]*?source\s*=\s*"app\.terraform\.io/([^/]+)/([^/]+)/([^"]+)"[^}]*?)\}',
                re.DOTALL
            )

            matches = list(pattern.finditer(content))
            if not matches:
                continue

            new_content = content
            file_modified = False

            for m in matches:
                full_block = m.group(0)
                mod_name = m.group(1)
                org = m.group(3)
                pkg = m.group(4)
                provider = m.group(5)

                # Search candidate directory names
                candidates = [
                    f"terraform-{provider}-{pkg}",
                    f"terraform-{pkg}",
                    f"{pkg}",
                    f"terraform-{provider}-{mod_name}",
                    f"terraform-{mod_name}",
                    f"{mod_name}"
                ]

                found_path: Optional[Path] = None

                for cand in candidates:
                    cand_path = modules_root / cand
                    if (cand_path / "main.tf").exists():
                        found_path = cand_path
                        break

                if found_path:
                    try:
                        rel_path = os.path.relpath(found_path, root_dir)
                    except ValueError:
                        rel_path = str(found_path)
                    # Terraform requires local paths to start with ./ or ../ (or be absolute)
                    if not (rel_path.startswith("./") or rel_path.startswith("../") or os.path.isabs(rel_path)):
                        rel_path = "./" + rel_path

                    print(f"[+] Localized module '{mod_name}' (app.terraform.io/{org}/{pkg}/{provider})")
                    print(f"    -> Local path: {rel_path}")

                    new_block = full_block
                    # Replace source
                    new_block = re.sub(
                        r'source\s*=\s*"app\.terraform\.io/[^"]+"',
                        f'source = "{rel_path}" # was app.terraform.io/{org}/{pkg}/{provider}',
                        new_block
                    )
                    # Comment out version line
                    new_block = re.sub(
                        r'(\n\s*)(version\s*=\s*"[^"]+")',
                        r'\1# \2 # disabled for local source',
                        new_block
                    )

                    new_content = new_content.replace(full_block, new_block)
                    file_modified = True
                else:
                    missing.append(f"{mod_name} (app.terraform.io/{org}/{pkg}/{provider}) -> expected one of: {', '.join(candidates[:3])}")

            if file_modified:
                pending_writes.append((tf_file, content, new_content))

        if missing:
            print(f"\n[X] Private registry modules must be available locally in: {modules_root}")
            if not modules_root.is_dir():
                print("    This directory does not exist.")
            for m in missing:
                print(f"    - missing module: {m}")
            print("    Copy/clone the module repositories into that directory (or use --modules-dir) and retry.")
            print("    No file was modified.")
            sys.exit(1)

        for tf_file, content, new_content in pending_writes:
            backup_file = tf_file.with_suffix(".tf.bak_modules")
            backup_file.write_text(content, encoding="utf-8")
            print(f"    -> Saved backup to {backup_file.name}")
            tf_file.write_text(new_content, encoding="utf-8")
            print(f"    -> Updated {tf_file.name} with local module paths.")
            modified_any = True

        return modified_any
