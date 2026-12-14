# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

"""Command line interface."""

import argparse
import subprocess
import sys
from pathlib import Path

from .children import resolve_children
from .constants import OPTIONAL_IMPORT_TYPES, RECOVER_TFVARS_NAME, RESOLVE_FILE_NAME
from .engine import StateRecoverEngine
from .generator import StateRecoverGenerator
from .parser import HCLParser
from .query import (
    QUERY_DIR_NAME,
    apply_query_results,
    infer_random_ids,
    load_query_results,
    queryable_types,
    region_from_tfvars,
    write_query_project,
    write_recover_tfvars,
)
from .replacements import fix_replacements, load_plan


def print_banner():
    print(r"""
 ╔═══════════════════════════════════════════════════════════════╗
 ║         TERRAFORM STATE RECOVERY UTILITY (tfstate_recover)    ║
 ║         Rebuild .tfstate from code when it is lost            ║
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
       python3 tfstate_recover.py --detach-hcp
  2. Initialize local Terraform:
       terraform init
  3. Scan code and generate imports.tf (Terraform >= 1.5):
       python3 tfstate_recover.py --generate-imports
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
    parser.add_argument("--detach-hcp", action="store_true", help="Comment out HCP Terraform / cloud / remote backend to allow local init")
    parser.add_argument("--localize-modules", action="store_true", help="Replace private registry module sources (app.terraform.io/...) with local module paths")
    parser.add_argument("--modules-dir", help="Directory containing the local copies of the private registry modules (default: <dir>/modules). All private modules must be present there, otherwise the script exits without changes")
    parser.add_argument("--generate-imports", action="store_true", help="Generate 'imports.tf' (Terraform 1.5+ declarative blocks)")
    parser.add_argument("--from-plan", action="store_true", help="Run 'terraform plan' (needs working provider credentials) and use the planned instances to get real count indexes / for_each keys; resources with an empty count/for_each are dropped")
    parser.add_argument("--random-id", action="append", default=[], metavar="NAME=HEX",
                        help="Value (hex) of a random_id found in your cloud resource names, e.g. pre_req_rid=a1b2c3 "
                             "(or a full address: module.x.random_id.name=a1b2c3). Repeatable. "
                             "Can also be set in a *.tfvars file as random_id_<name> = \"a1b2c3\"")
    parser.add_argument("--generate-query", action="store_true",
                        help="Write a separate 'recover_query/' project (terraform query, AWS provider >= 6) with one 'list' block per "
                             "unresolved resource type, to look the missing IDs up in your account")
    parser.add_argument("--query-results", metavar="FILE",
                        help="Output of 'terraform query -json' (see --generate-query): unresolved resources are matched by name with "
                             "the objects found. A single match is used; several are listed as comments, never chosen. "
                             "Also infers random_id values from the names found")
    parser.add_argument("--fix-replacements", metavar="PLAN",
                        help="Plan made with imports.tf ('terraform plan -out=PLAN', or the output of 'terraform show -json'): "
                             "for each imported resource the plan wants to replace, add a temporary 'lifecycle { ignore_changes }' "
                             "on the attributes that force it, in the file that declares the resource (backup: <file>.bak_ignore)")
    parser.add_argument("--list", action="store_true", help="List all discovered resources and their inferred IDs")
    parser.add_argument("-o", "--output", help="Custom output path for imports.tf (or the query project directory with --generate-query)")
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

    # 2. Localize private registry modules if requested
    if args.localize_modules:
        custom_mod_dir = Path(args.modules_dir) if args.modules_dir else None
        localized = StateRecoverGenerator.localize_private_modules(target_dir, custom_mod_dir)
        if localized:
            print("[+] Private registry modules successfully replaced with local paths.")

    # 3. Scan resources
    random_values = {}
    for item in args.random_id:
        if "=" not in item:
            print(f"[X] Invalid --random-id '{item}': expected NAME=HEX")
            sys.exit(1)
        k, v = item.split("=", 1)
        random_values[k.strip()] = v.strip()
    engine = StateRecoverEngine(target_dir, random_values=random_values)
    resources = engine.scan()

    found, deduced = {}, {}
    if args.query_results:
        query_file = Path(args.query_results)
        if not query_file.is_file():
            print(f"[X] File not found: {query_file}")
            sys.exit(1)
        found = load_query_results(query_file)
        print(f"[+] {sum(len(v) for v in found.values())} object(s) read from {query_file.name} ({len(found)} type(s))")
        inferred, conflicts = infer_random_ids(resources, found, random_values)
        deduced = inferred
        for addr, hex_val in inferred.items():
            print(f"[+] random_id deduced from the names found: {addr} = {hex_val}")
            random_values[addr] = hex_val
        for addr, values in conflicts.items():
            print(f"[!] random_id {addr}: the names found disagree ({', '.join(values)}), not used. Use --random-id.")
        if inferred:
            written = write_recover_tfvars(inferred, target_dir / RECOVER_TFVARS_NAME)
            if written:
                print(f"[+] Deduced value(s) saved in {RECOVER_TFVARS_NAME}: {', '.join(written)}")
            engine = StateRecoverEngine(target_dir, random_values=random_values)
            resources = engine.scan()

    if engine.disabled:
        print(f"[i] {len(engine.disabled)} resource(s) / module(s) ignored: their 'count' is 0, they have no instance to import")

    if not resources:
        print("[!] No Terraform resource declarations found in target directory.")
        if not args.detach_hcp:
            print("    Check the path with -d / --dir.")
        return

    print(f"[+] Found {len(resources)} resource(s) across configuration files.")

    if args.from_plan:
        print("[*] Running 'terraform plan' to resolve real instance keys...")
        plan = StateRecoverGenerator.load_plan_json(target_dir, [target_dir / "imports.tf"])
        if plan is None:
            sys.exit(1)
        resources, unmatched = StateRecoverGenerator.expand_from_plan_json(resources, plan)
        print(f"[+] {len(resources)} planned instance(s) matched.")
        for addr in unmatched:
            print(f"[!] Planned but not found in scanned code (skipped): {addr}")
    
    # Load previously resolved IDs from existing imports.tf (if present) to help resolve dependencies
    imports_file = target_dir / "imports.tf"
    if imports_file.exists():
        try:
            known_ids = StateRecoverGenerator.resolved_in_text(imports_file.read_text(encoding="utf-8"))
            for r in resources:
                if not r.is_resolved and r.address in known_ids:
                    r.inferred_id = known_ids[r.address]
                    r.is_resolved = True
                    r.id_source = "existing imports.tf"
        except Exception:
            pass

    if found:
        stats = apply_query_results(resources, found)
        print(f"[+] Matched with the query results: {stats['resolved']} resolved, "
              f"{stats['ambiguous']} with several candidates (listed in comments), {stats['not_found']} not found")

    children = resolve_children(resources)
    if children["resolved"]:
        print(f"[+] {children['resolved']} child resource(s) resolved from their parent (bucket, role + policy...)")

    # 2b. Add the ignore_changes an imported resource needs not to be replaced
    if args.fix_replacements:
        plan_file = Path(args.fix_replacements)
        if not plan_file.is_file():
            print(f"[X] File not found: {plan_file}")
            sys.exit(1)
        plan = load_plan(plan_file, target_dir)
        if plan is None:
            sys.exit(1)
        stats = fix_replacements(resources, plan, target_dir)
        if stats["fixed"]:
            print("\n[NEXT STEPS]")
            print("  1. Run 'terraform plan' again: those resources should not be replaced any more.")
            print("  2. Once the state is rebuilt and 'terraform apply' is done, remove the lines marked 'TEMPORARY (state recovery)'.")
        if stats["failed"]:
            sys.exit(1)

    # 3. Handle --list or default overview
    if args.list or (not args.generate_imports and not args.generate_query and not args.fix_replacements
                              and not args.auto_apply and not args.detach_hcp):
        print("\n" + "=" * 80)
        print(f"{'RESOURCE ADDRESS':<45} | {'INFERRED ID':<25} | {'STATUS'}")
        print("-" * 80)
        for r in resources:
            status = "✓ RESOLVED" if r.is_resolved else "? TO CONFIRM"
            inferred = (r.inferred_id[:22] + "...") if r.inferred_id and len(r.inferred_id) > 25 else (r.inferred_id or "UNKNOWN")
            print(f"{r.address:<45} | {inferred:<25} | {status}")
        print("=" * 80)
        print("\n[i] Run with '--generate-imports' to create 'imports.tf' (Terraform 1.5+)")
        print("[i] Run with '--detach-hcp' to disable HCP backend and recover locally")

    # 4. Generate imports.tf
    if args.generate_imports:
        out_file = Path(args.output) if args.output else target_dir / "imports.tf"
        gained = StateRecoverGenerator.generate_imports_tf(resources, out_file)
        vars_file = target_dir / RESOLVE_FILE_NAME
        todo_vars = StateRecoverGenerator.generate_variables_file(engine, resources, vars_file)
        if vars_file.exists():
            print(f"[+] Input variables to resolve: {todo_vars} still missing -> {vars_file}")
            if todo_vars:
                print("    Fill in the values, then re-run the same command to resolve more IDs.")
        print("\n[NEXT STEPS]")
        step = 1
        if gained:
            print(f"  {step}. {len(gained)} new ID(s) were resolved. Check them with 'terraform validate' then 'terraform plan'"
                  f" (look at 'X to import': no unexpected create or destroy).")
            step += 1
            if deduced:
                print(f"     Deduced random_id value(s) are saved in {RECOVER_TFVARS_NAME}: the next runs read them,"
                      " you do not need --random-id.")
        # Types in OPTIONAL_IMPORT_TYPES are written commented out on purpose: they are not "unresolved"
        optional_left = [r for r in resources if r.resource_type in OPTIONAL_IMPORT_TYPES]
        to_resolve = [r for r in resources if r.resource_type not in OPTIONAL_IMPORT_TYPES]
        unresolved_left = [r for r in to_resolve if not r.is_resolved]
        queryable = queryable_types(to_resolve)
        if unresolved_left and queryable and not args.generate_query:
            n_q = sum(len(v) for v in queryable.values())
            print(f"  {step}. {len(unresolved_left)} ID(s) are still unresolved ({n_q} in listable types):")
            print("     Run with '--generate-query' to create/update the query project (pre-filled with resolved parent IDs),")
            print("     then run 'terraform query -json > query.json' and re-run with '--query-results'.")
            step += 1
        elif unresolved_left:
            print(f"  {step}. {len(unresolved_left)} ID(s) are still unresolved: fill them by hand from the comments in '{out_file.name}'"
                  f" (the objects found by terraform query are listed there when several fit).")
            step += 1
        if optional_left:
            print(f"  {step}. {len(optional_left)} resource(s) are left commented out in '{out_file.name}' on purpose (reason given above each block),"
                  " import them by hand only if you need to:")
            for r in optional_left:
                print(f"       - {r.address}")
            step += 1
        print(f"  {step}. Review '{out_file.name}' and adjust any IDs if needed.")
        print(f"  {step + 1}. Run 'terraform plan' to preview state reconstruction.")
        print(f"  {step + 2}. Run 'terraform apply' to write to 'terraform.tfstate'.")
        print(f"  {step + 3}. Remove '{out_file.name}' when completed.")

    # 4b. Generate the terraform query project looking for the IDs still unresolved
    if args.generate_query:
        out_dir = Path(args.output) if args.output else target_dir / QUERY_DIR_NAME
        region = region_from_tfvars(HCLParser.load_tfvars(target_dir))
        by_type = write_query_project(resources, out_dir, region)
        if not by_type:
            print("[i] Nothing to look up: every unresolved resource type has no 'list' resource in the AWS provider.")
        else:
            n = sum(len(v) for v in by_type.values())
            print(f"\n[+] Query project written to {out_dir}")
            print(f"    - {n} unresolved resource(s) in {len(by_type)} listable type(s)")
            print(f"    - region: {region or 'NOT FOUND, edit the provider block'}")
            print("\n[NEXT STEPS]")
            print(f"  1. cd {out_dir.name} && terraform init")
            print("  2. terraform query -json > query.json   (needs AWS credentials)")
            print(f"  3. python3 tfstate_recover.py -d {target_dir} --generate-imports --query-results {out_dir / 'query.json'}")

    # 5. Auto-apply workflow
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
