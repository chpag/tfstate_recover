# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run(*args):
    return subprocess.run([sys.executable, "-m", "tfstate_recover", *args], capture_output=True, text=True,
                          env={"PYTHONPATH": str(ROOT / "src"), "PATH": ""})


def test_generate_imports(basic_dir):
    proc = run("-d", str(basic_dir), "--generate-imports")
    assert proc.returncode == 0, proc.stderr
    content = (basic_dir / "imports.tf").read_text(encoding="utf-8")
    assert "to = aws_s3_bucket.data_bucket" in content
    assert 'id = "superapp-prod-data"' in content


def test_optional_import_types_are_commented_out(tmp_path):
    (tmp_path / "main.tf").write_text(
        'resource "aws_default_route_table" "default" {\n  default_route_table_id = "rtb-12345"\n}\n'
        'resource "aws_secretsmanager_secret_version" "v" {\n  secret_id = "arn:aws:secretsmanager:eu-west-3:123:secret:s"\n}\n',
        encoding="utf-8",
    )
    proc = run("-d", str(tmp_path), "--generate-imports")
    assert proc.returncode == 0, proc.stderr
    content = (tmp_path / "imports.tf").read_text(encoding="utf-8")
    assert "#import {" in content
    assert "#  to = aws_default_route_table.default" in content
    assert "#  to = aws_secretsmanager_secret_version.v" in content


def test_random_password_and_string_are_real_imports_to_confirm(tmp_path):
    (tmp_path / "main.tf").write_text(
        'resource "random_password" "p" {\n  length = 16\n}\nresource "random_string" "s" {\n  length = 8\n}\n',
        encoding="utf-8",
    )
    proc = run("-d", str(tmp_path), "--generate-imports")
    assert proc.returncode == 0, proc.stderr
    content = (tmp_path / "imports.tf").read_text(encoding="utf-8")
    assert "#import {" not in content
    assert "\nimport {\n  to = random_password.p\n" in content
    assert "\nimport {\n  to = random_string.s\n" in content
    assert "ATTENTION" in content


def test_detach_hcp_comments_cloud_block_and_keeps_backup(basic_dir):
    assert run("-d", str(basic_dir), "--detach-hcp").returncode == 0
    assert "# cloud {" in (basic_dir / "main.tf").read_text(encoding="utf-8")
    assert (basic_dir / "main.tf.bak_hcp").exists()


def test_localize_modules_exits_without_changes_when_module_missing(tmp_path):
    main = ('module "m" {\n  source  = "app.terraform.io/org/m/aws"\n  version = "1.0.0"\n}\n')
    (tmp_path / "main.tf").write_text(main, encoding="utf-8")
    proc = run("-d", str(tmp_path), "--localize-modules")
    assert proc.returncode == 1
    assert (tmp_path / "main.tf").read_text(encoding="utf-8") == main
