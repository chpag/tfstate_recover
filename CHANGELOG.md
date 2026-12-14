# Changelog

All notable changes to this project are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.1.0] - 2026-12-14

First release.

### Added

- Rebuild of a lost Terraform state as declarative `import {}` blocks (Terraform 1.5+), straight from the code:
  `--generate-imports` scans the configuration and the modules it calls, resolves the variables, and evaluates the
  expressions that give the ID of each resource (`for`, `merge`, `try`, ternaries, `optional(T, default)`...).
  Standard library only.
- `tfstate_recover` command, `python -m tfstate_recover` and the `tfstate_recover.py` launcher that needs no
  installation.
- `--detach-hcp`: comments out the `cloud {}` and `backend "remote" {}` blocks, keeping a `.bak_hcp` backup.
- `--localize-modules` and `--modules-dir`: replace the Private Registry module sources with local copies.
- `--from-plan`: expands the resources into the instances a plan creates (real `count` indexes and `for_each` keys).
- `--list`: lists every detected resource and its inferred ID.
- `--auto-apply`: runs the guided cycle (init, imports, plan, apply) with confirmation.
- `--generate-query`: writes a `recover_query/` project (`versions.tf` and `discover.tfquery.hcl`) that looks up the
  unresolved IDs with `terraform query`. Parent IDs already resolved are pre-filled in the `list` blocks. The next steps
  include the matching `--generate-imports --query-results` command.
- `--query-results FILE`: matches the unresolved resources with the objects found by `terraform query -json`. A single
  match is used, several are listed as comments and never chosen. It also deduces the `random_id` values from the names
  found and saves them in `recover.tfvars`.
- `--random-id NAME=HEX` and `random_id_<name>` entries in tfvars files for the value of a `random_id`.
- `--fix-replacements PLAN`: reads a plan made with `imports.tf` and, for each imported resource the plan wants to
  replace, adds a temporary `lifecycle { ignore_changes }` on the attributes listed in `replace_paths`, in the file that
  declares the resource. The lines are marked `TEMPORARY (state recovery)`, a backup is kept as `<file>.bak_ignore`, and
  running it twice changes nothing. It accepts a saved plan or the output of `terraform show -json`.
- Child resources get their ID from their parent (bucket, role and policy, security group rules...). The ID of an
  `aws_security_group_rule` lists every CIDR block, IPv6 CIDR block and prefix list of the rule, joined with `_`.
- `imports.tf` header summarising the unresolved IDs: those that depend on input variables and the others.
- When `imports.tf` already exists, the run prints how many IDs were resolved compared with the previous file, and the
  previous file is saved as `imports.tf.bak.<date>-<time>` when it differs.
- Types that Terraform adopts or fills in on its own (`aws_default_route_table`, `aws_secretsmanager_secret_version`) are
  written commented out, with the reason. The next steps list them and do not count them as unresolved.
- `random_password` and `random_string` are written as an active `import` block marked `ATTENTION`: replace the
  provisional ID with the current value, otherwise the resource name (e.g. `rpw`) is imported as the value.
- `pytest` tests with a sample project (`tests/fixtures/basic`), and `ruff` configuration, in `pyproject.toml`.
- Header on every Python file and on `pyproject.toml`: `Copyright IBM Corp. 2021, 2026` and
  `SPDX-License-Identifier: MPL-2.0`.

[Unreleased]: https://github.com/chpag/tfstate_recover/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/chpag/tfstate_recover/releases/tag/v0.1.0
