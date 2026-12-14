# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

import json

from tfstate_recover.engine import StateRecoverEngine
from tfstate_recover.replacements import add_ignore_changes, fix_replacements, load_plan, replaced_after_import


def _plan(*changes):
    return {"resource_changes": list(changes)}


def _rc(address, rtype, name, module="", actions=("delete", "create"), importing=True, paths=(("a",),)):
    return {"address": address, "mode": "managed", "type": rtype, "name": name, "module_address": module,
            "change": {"actions": list(actions), "importing": {"id": "x"} if importing else None,
                       "replace_paths": [list(p) for p in paths],
                       "before": {"a": "old"}, "after": {"a": "new"}, "after_unknown": {}}}


# ---- reading the plan -------------------------------------------------------------------------------------

def test_only_imported_replacements_are_kept():
    plan = _plan(
        _rc("aws_x.imported", "aws_x", "imported"),
        _rc("aws_x.new", "aws_x", "new", importing=False),
        _rc("aws_x.updated", "aws_x", "updated", actions=("update",)),
        _rc("aws_x.fine", "aws_x", "fine", actions=("no-op",)),
    )
    assert [i["address"] for i in replaced_after_import(plan)] == ["aws_x.imported"]


def test_attributes_come_from_replace_paths_without_duplicates():
    plan = _plan(_rc("aws_x.r", "aws_x", "r", paths=(("tags", "Name"), ("tags", "Env"), ("name",))))
    assert replaced_after_import(plan)[0]["attrs"] == ["tags", "name"]


def test_sensitive_and_unknown_values_are_not_shown():
    rc = _rc("aws_x.r", "aws_x", "r")
    rc["change"]["before"], rc["change"]["after"] = {"a": "secret-old"}, {"a": None}
    rc["change"]["before_sensitive"], rc["change"]["after_unknown"] = {"a": True}, {"a": True}
    shown = replaced_after_import(_plan(rc))[0]["values"]["a"]
    assert shown == ("(sensitive)", "(known after apply)")


def test_load_plan_reads_json_with_a_warning_before(tmp_path):
    f = tmp_path / "plan.json"
    f.write_text('Warning: dev overrides\n' + json.dumps({"resource_changes": []}), encoding="utf-8")
    assert load_plan(f, tmp_path) == {"resource_changes": []}


# ---- editing the HCL --------------------------------------------------------------------------------------

def test_lifecycle_is_created():
    text = 'resource "aws_x" "r" {\n  name = "a"\n}\n'
    new, added = add_ignore_changes(text, "aws_x", "r", ["name"])
    assert added == ["name"]
    assert "  lifecycle {\n    ignore_changes = [name]\n  }\n}" in new
    assert "TEMPORARY (state recovery)" in new


def test_ignore_changes_is_added_to_an_existing_lifecycle():
    text = 'resource "aws_x" "r" {\n  lifecycle {\n    create_before_destroy = true\n  }\n}\n'
    new, added = add_ignore_changes(text, "aws_x", "r", ["name"])
    assert added == ["name"]
    assert "    create_before_destroy = true\n" in new and "    ignore_changes = [name]\n  }" in new


def test_attribute_is_appended_to_an_existing_list():
    text = 'resource "aws_x" "r" {\n  lifecycle {\n    ignore_changes = [tags]\n  }\n}\n'
    new, added = add_ignore_changes(text, "aws_x", "r", ["name", "tags"])
    assert added == ["name"]
    assert "ignore_changes = [name, tags]" in new


def test_attribute_already_ignored_changes_nothing():
    text = 'resource "aws_x" "r" {\n  lifecycle {\n    ignore_changes = [name]\n  }\n}\n'
    assert add_ignore_changes(text, "aws_x", "r", ["name"]) == (text, [])


def test_ignore_changes_all_is_left_alone():
    text = 'resource "aws_x" "r" {\n  lifecycle {\n    ignore_changes = all\n  }\n}\n'
    assert add_ignore_changes(text, "aws_x", "r", ["name"]) == (text, [])


def test_only_the_named_resource_is_edited_and_braces_in_strings_are_ignored():
    text = ('resource "aws_x" "other" {\n  name = "}"\n}\n\n'
            'resource "aws_x" "r" {\n  name = "{ # not a comment"\n  # lifecycle { in a comment\n'
            '  tags = { a = "}" }\n}\n')
    new, added = add_ignore_changes(text, "aws_x", "r", ["name"])
    assert added == ["name"]
    assert new.count("lifecycle {") == 2  # the one of the comment, and the new one
    assert new.index("ignore_changes") > new.index('resource "aws_x" "r"')
    assert 'resource "aws_x" "other" {\n  name = "}"\n}' in new


def test_lifecycle_of_a_nested_block_is_not_taken_for_the_resource_one():
    text = ('resource "aws_x" "r" {\n  dynamic "p" {\n    for_each = []\n    content {\n      lifecycle = 1\n    }\n  }\n}\n')
    new, _ = add_ignore_changes(text, "aws_x", "r", ["name"])
    assert new.rstrip().endswith("  lifecycle {\n    ignore_changes = [name]\n  }\n}")


def test_unknown_resource_raises():
    try:
        add_ignore_changes('resource "aws_x" "r" {\n}\n', "aws_x", "missing", ["name"])
    except ValueError as exc:
        assert "not found" in str(exc)
    else:
        raise AssertionError("ValueError expected")


# ---- end to end -------------------------------------------------------------------------------------------

def test_fix_replacements_edits_the_declaring_file_of_a_module(tmp_path):
    (tmp_path / "main.tf").write_text('module "ing" {\n  source = "./mod"\n  count  = 1\n}\n', encoding="utf-8")
    (tmp_path / "mod").mkdir()
    mod = tmp_path / "mod" / "main.tf"
    mod.write_text('resource "aws_x" "r" {\n  name = "a"\n}\n', encoding="utf-8")
    resources = StateRecoverEngine(tmp_path).scan()
    plan = _plan(_rc("module.ing[0].aws_x.r", "aws_x", "r", module="module.ing[0]", paths=(("name",),)))

    stats = fix_replacements(resources, plan, tmp_path)
    assert stats == {"replaced": 1, "fixed": 1, "already": 0, "failed": 0}
    assert "ignore_changes = [name]" in mod.read_text(encoding="utf-8")
    assert (tmp_path / "mod" / "main.tf.bak_ignore").read_text(encoding="utf-8") == 'resource "aws_x" "r" {\n  name = "a"\n}\n'

    again = fix_replacements(StateRecoverEngine(tmp_path).scan(), plan, tmp_path)
    assert again["fixed"] == 0 and again["already"] == 1


def test_fix_replacements_reports_a_resource_missing_from_the_code(tmp_path):
    (tmp_path / "main.tf").write_text('resource "aws_x" "r" {\n}\n', encoding="utf-8")
    plan = _plan(_rc("aws_y.gone", "aws_y", "gone"))
    stats = fix_replacements(StateRecoverEngine(tmp_path).scan(), plan, tmp_path)
    assert stats["failed"] == 1 and stats["fixed"] == 0
