# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

"""
Resources an import makes Terraform want to replace.

Some attributes cannot be read back by the provider after an import (a block only present in the code, a name stored
as a FQDN, a prefix...). Terraform then sees a difference that forces a replacement of a resource that is fine in the
cloud. This module reads a plan, finds those resources and adds a temporary 'lifecycle { ignore_changes }' on the
attributes responsible, in the file that declares the resource.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .evaluator import skip_string
from .models import ResourceInfo

BACKUP_SUFFIX = ".bak_ignore"
MARKER = "# TEMPORARY (state recovery): the import cannot read these attributes back, the plan would replace the resource."

_HEREDOC = re.compile(r"<<-?[ \t]*([A-Za-z_][A-Za-z0-9_]*)[ \t]*\n")
_LIFECYCLE = re.compile(r"lifecycle\s*\{")
_IGNORE_CHANGES = re.compile(r"ignore_changes\s*=\s*")


# ---- plan --------------------------------------------------------------------------------------------------

def load_plan(path: Path, target_dir: Path) -> Optional[dict]:
    """A plan as JSON ('terraform show -json'), or a saved plan file ('terraform plan -out=FILE'), which is converted."""
    try:
        if path.read_bytes()[:2] == b"PK":  # a saved plan is a zip archive
            proc = subprocess.run(["terraform", "show", "-json", str(path.resolve())],
                                  cwd=str(target_dir), capture_output=True, text=True)
            if proc.returncode != 0:
                print(f"[!] 'terraform show -json' failed (run 'terraform init' in {target_dir} first?): {proc.stderr[-1500:]}")
                return None
            text = proc.stdout
        else:
            text = path.read_text(encoding="utf-8")
        # Provider dev-overrides may print warnings before the JSON document
        return json.loads(text[text.index("{"):])
    except (OSError, ValueError) as exc:
        print(f"[!] Cannot read the plan {path}: {exc}")
        return None


def _has_true(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_has_true(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_true(v) for v in value)
    return value is True


def _show(change: dict, attr: str, side: str) -> str:
    if _has_true((change.get(f"{side}_sensitive") or {}).get(attr)):
        return "(sensitive)"
    if side == "after" and _has_true((change.get("after_unknown") or {}).get(attr)):
        return "(known after apply)"
    text = json.dumps((change.get(side) or {}).get(attr), ensure_ascii=False)
    return text if len(text) <= 70 else text[:67] + "..."


def replaced_after_import(plan: dict) -> List[dict]:
    """
    Imported resources the plan replaces, with the top-level attributes that force it.
    Replacements of resources that are not imported are real differences and are left alone.
    """
    out = []
    for rc in plan.get("resource_changes", []):
        change = rc.get("change") or {}
        actions = change.get("actions") or []
        if rc.get("mode") != "managed" or "delete" not in actions or "create" not in actions or not change.get("importing"):
            continue
        attrs: List[str] = []
        for path in change.get("replace_paths") or []:
            if path and isinstance(path[0], str) and path[0] not in attrs:
                attrs.append(path[0])
        if attrs:
            out.append({
                "address": rc["address"],
                "module_address": rc.get("module_address", ""),
                "type": rc["type"], "name": rc["name"], "attrs": attrs,
                "values": {a: (_show(change, a, "before"), _show(change, a, "after")) for a in attrs},
            })
    return out


# ---- HCL text ----------------------------------------------------------------------------------------------

def _skip(text: str, i: int) -> Optional[int]:
    """When a string, a comment or a heredoc starts at i: the index just after it. None otherwise."""
    if text[i] == '"':
        return skip_string(text, i + 1)
    if text[i] == "#" or text.startswith("//", i):
        j = text.find("\n", i)
        return len(text) if j < 0 else j
    if text.startswith("/*", i):
        j = text.find("*/", i + 2)
        return len(text) if j < 0 else j + 2
    if text.startswith("<<", i):
        m = _HEREDOC.match(text, i)
        if m:
            end = re.compile(r"^[ \t]*" + re.escape(m.group(1)) + r"[ \t]*$", re.M).search(text, m.end())
            return len(text) if end is None else end.end()
    return None


def _closing(text: str, open_idx: int) -> int:
    """Index of the bracket closing the '{' or '[' at open_idx."""
    depth, i = 0, open_idx
    while i < len(text):
        j = _skip(text, i)
        if j is not None:
            i = j
            continue
        if text[i] in "{[":
            depth += 1
        elif text[i] in "}]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("unbalanced brackets")


def _find_at_depth0(text: str, start: int, end: int, pattern: "re.Pattern[str]") -> Optional["re.Match[str]"]:
    """First match of pattern between start and end that is not inside a nested block, list or string."""
    depth, i = 0, start
    while i < end:
        j = _skip(text, i)
        if j is not None:
            i = j
            continue
        c = text[i]
        if c in "{[(":
            depth += 1
        elif c in "}])":
            depth -= 1
        elif depth == 0 and not (text[i - 1].isalnum() or text[i - 1] in "_-"):
            m = pattern.match(text, i)
            if m:
                return m
        i += 1
    return None


def _insert_lines(text: str, close_idx: int, lines: List[str]) -> str:
    """Insert lines before the closing brace at close_idx, indented one level deeper than that brace."""
    line_start = text.rfind("\n", 0, close_idx) + 1
    before = text[line_start:close_idx]
    if before.strip():  # the brace shares its line with other code
        return text[:close_idx] + "\n" + "\n".join("  " + x if x else x for x in lines) + "\n" + text[close_idx:]
    body = "".join((before + "  " + x if x else "") + "\n" for x in lines)
    return text[:line_start] + body + text[line_start:]


def add_ignore_changes(text: str, rtype: str, name: str, attrs: List[str]) -> Tuple[str, List[str]]:
    """
    Add attrs to the 'lifecycle { ignore_changes = [...] }' of the resource, creating what is missing.
    Returns the new text and the attributes actually added (the ones already ignored are left out).
    Raises ValueError when the resource is not found or its ignore_changes cannot be extended (e.g. 'all').
    """
    m = re.search(r'^[ \t]*resource[ \t]+"%s"[ \t]+"%s"[ \t]*\{' % (re.escape(rtype), re.escape(name)), text, re.M)
    if not m:
        raise ValueError(f'resource "{rtype}" "{name}" not found')
    res_close = _closing(text, m.end() - 1)
    lc = _find_at_depth0(text, m.end(), res_close, _LIFECYCLE)
    if lc is None:
        block = ["", MARKER, "lifecycle {", f"  ignore_changes = [{', '.join(attrs)}]", "}"]
        return _insert_lines(text, res_close, block), list(attrs)

    lc_close = _closing(text, lc.end() - 1)
    ic = _find_at_depth0(text, lc.end(), lc_close, _IGNORE_CHANGES)
    if ic is None:
        return _insert_lines(text, lc_close, [MARKER, f"ignore_changes = [{', '.join(attrs)}]"]), list(attrs)
    if text.startswith("all", ic.end()):
        return text, []
    if text[ic.end()] != "[":
        raise ValueError("ignore_changes is not a list literal")
    list_open = ic.end()
    inner = text[list_open + 1:_closing(text, list_open)]
    existing = [x.strip() for x in re.sub(r"(#|//)[^\n]*", "", inner).split(",") if x.strip()]
    new = [a for a in attrs if a not in existing]
    if not new:
        return text, []
    return text[:list_open + 1] + ", ".join(new) + (", " if existing else "") + text[list_open + 1:], new


def _declaring_file(where: Dict[Tuple[str, str, str], Path], item: dict) -> Optional[Path]:
    """File of the resource block: the scan keeps the instance of a module call ('ingress[0]') in its path, the plan too."""
    for module in (item["module_address"], re.sub(r"\[[^\]]*\]", "", item["module_address"])):
        if (module, item["type"], item["name"]) in where:
            return where[(module, item["type"], item["name"])]
    stripped = re.sub(r"\[[^\]]*\]", "", item["module_address"])
    return next((p for (m, t, n), p in where.items()
                 if (t, n) == (item["type"], item["name"]) and re.sub(r"\[[^\]]*\]", "", m) == stripped), None)


# ---- orchestration -----------------------------------------------------------------------------------------

def fix_replacements(resources: List[ResourceInfo], plan: dict, root_dir: Path) -> Dict[str, int]:
    """Print what the plan replaces after an import and add the ignore_changes needed. Returns counters."""
    found = replaced_after_import(plan)
    stats = {"replaced": len(found), "fixed": 0, "already": 0, "failed": 0}
    if not found:
        print("[i] The plan does not replace any imported resource: nothing to do.")
        return stats
    where: Dict[Tuple[str, str, str], Path] = {}
    for r in resources:
        where.setdefault((r.module_prefix, r.resource_type, r.resource_name), r.file_path)
    print(f"[+] {len(found)} imported resource(s) the plan wants to replace:")
    for item in found:
        print(f"    - {item['address']}")
        for attr, (before, after) in item["values"].items():
            print(f"        {attr}: {before} -> {after}")
        path = _declaring_file(where, item)
        if path is None:
            print("      [!] not found in the scanned code, nothing changed")
            stats["failed"] += 1
            continue
        shown = path.relative_to(root_dir) if path.is_relative_to(root_dir) else path
        try:
            text = path.read_text(encoding="utf-8")
            new_text, added = add_ignore_changes(text, item["type"], item["name"], item["attrs"])
        except (OSError, ValueError) as exc:
            print(f"      [!] {shown}: {exc}")
            stats["failed"] += 1
            continue
        if not added:
            print(f"      already ignored in {shown}")
            stats["already"] += 1
            continue
        backup = path.with_name(path.name + BACKUP_SUFFIX)
        if not backup.exists():
            shutil.copy2(path, backup)
        path.write_text(new_text, encoding="utf-8")
        print(f"      ignore_changes += [{', '.join(added)}] in {shown}")
        stats["fixed"] += 1
    return stats
