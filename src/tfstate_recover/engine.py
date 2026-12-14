# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

"""Discovery and ID resolution: scans the configuration and the modules it calls, module by module."""

import base64
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .constants import (
    CHILD_ATTRIBUTES,
    GENERIC_ID_CANDIDATES,
    IMPORT_ID_NOT_IN_CODE,
    NAME_HINT_ATTRIBUTES,
    RESOLVE_FILE_NAME,
    RESOURCE_ID_RULES,
    STRONG_ATTRIBUTES,
)
from .evaluator import Unknown, evaluate_expression, to_text
from .models import ResourceInfo
from .parser import HCLParser
from .typedefs import TypeUnsupported, apply_type


def partition_of(region: str) -> str:
    """AWS partition of a region (the arn prefix): aws, aws-cn or aws-us-gov."""
    if region.startswith("cn-"):
        return "aws-cn"
    return "aws-us-gov" if region.startswith("us-gov-") else "aws"


class Scope:
    """
    Variables and locals visible inside ONE module instance (root or child), evaluated lazily.
    It is the 'env' of evaluate_expression(): var(), local() and random_hex().
    """

    def __init__(self, random_lookup=None, key: str = "", mod_key: str = ""):
        self.random_lookup = random_lookup      # (module key, random_id name) -> hex or None
        self.key = key                          # module path with '/' ('' for root): random_id tokens
        self.mod_key = mod_key                  # module path with '.' ('' for root): causes, variables_to_resolve.tfvars
        self.inputs: Dict[str, Tuple[str, "Scope"]] = {}   # expression passed by the caller + the caller's scope
        self.defaults: Dict[str, str] = {}      # variable defaults (raw expressions)
        self.overrides: Dict[str, str] = {}     # values given in variables_to_resolve.tfvars
        self.local_exprs: Dict[str, str] = {}
        # count.index of the resource being evaluated (0: only the first instance is known), None outside a resource
        self.count_index: Optional[int] = None
        self.count_index_used = False
        # each.key / each.value of the instance being evaluated (and the variables of 'for' expressions)
        self.bindings: Dict[str, Any] = {}
        # Region of the aws provider (None when unknown): value of data.aws_region and, through it, aws_partition
        self.region: Optional[str] = None
        self.types: Dict[str, str] = {}         # variable type constraints (their optional(T, default) are applied)
        self.data_blocks: Dict[Tuple[str, str], Dict[str, str]] = {}   # (data type, name) -> its arguments
        self.output_exprs: Dict[str, str] = {}  # output name -> raw expression
        self.child_scopes: Dict[str, "Scope"] = {}  # module label -> child Scope
        self.resources: List[ResourceInfo] = []  # resources declared in this module scope
        self.engine: Optional[Any] = None
        self._vars: Dict[str, Any] = {}
        self._locals: Dict[str, Any] = {}
        self._outputs: Dict[str, Any] = {}
        self._busy: set = set()

    def _memo(self, cache: Dict[str, Any], kind: str, name: str, compute):
        if name in cache:
            return cache[name]
        if (kind, name) in self._busy:
            return Unknown({("expr", "error", f"{kind}.{name} (circular reference)")})
        self._busy.add((kind, name))
        try:
            val = compute(name)
            if not isinstance(val, Unknown):
                cache[name] = val
            return val
        finally:
            self._busy.discard((kind, name))

    def var(self, name: str):
        return self._memo(self._vars, "var", name, self._compute_var)

    def local(self, name: str):
        return self._memo(self._locals, "local", name, self._compute_local)

    def output(self, name: str):
        return self._memo(self._outputs, "output", name, self._compute_output)

    def _compute_output(self, name: str):
        if name not in self.output_exprs:
            return Unknown({("expr", "ref", f"output.{name} (not found)")})
        old = getattr(self, "_eval_output", False)
        self._eval_output = True
        try:
            return evaluate_expression(self.output_exprs[name], self)
        finally:
            self._eval_output = old

    def module_output(self, mod_name: str, output_name: str, mod_idx=None):
        child = self.child_scopes.get(mod_name)
        if child is None:
            return Unknown({("expr", "ref", f"module.{mod_name}.{output_name}")})
        return child.output(output_name)

    def resource_attr(self, rtype: str, rname: str, key: Any, attr: Optional[str]):
        if not getattr(self, "_eval_output", False):
            return None
        matching = [r for r in self.resources if r.resource_type == rtype and r.resource_name == rname]
        if not matching:
            return None

        if key == "*":
            vals = []
            for res in matching:
                v = self._eval_res_attr(res, attr)
                if v is None or isinstance(v, Unknown):
                    return None
                vals.append(v)
            return vals
        elif key is not None:
            target = None
            for res in matching:
                if str(res.instance_key) == str(key) or (res.instance_key is None and str(key) in ("0", 0)):
                    target = res
                    break
            if target is not None:
                return self._eval_res_attr(target, attr)
            return None
        else:
            if len(matching) == 1:
                return self._eval_res_attr(matching[0], attr)
            return None

    def _eval_res_attr(self, res: ResourceInfo, attr: Optional[str]):
        if not attr or attr == "id":
            if res.is_resolved and res.inferred_id:
                return res.inferred_id
            return None
        if attr and attr in res.raw_attributes:
            old_bindings, old_count = self.bindings, self.count_index
            try:
                self.bindings = {} if res.instance_key is None else {"each": {"key": res.instance_key, "value": res.instance_key}}
                self.count_index = int(res.instance_key) if isinstance(res.instance_key, (int, str)) and str(res.instance_key).isdigit() else 0
                val = evaluate_expression(res.raw_attributes[attr], self)
                if isinstance(val, Unknown):
                    return None
                return val
            finally:
                self.bindings, self.count_index = old_bindings, old_count
        return None

    def random_hex(self, name: str):
        hex_val = self.random_lookup(self.key, name) if self.random_lookup else None
        return hex_val or f"@RID({self.key}:{name})@"

    def data_value(self, kind: str, name: str, attr: str):
        """Value of data.aws_region.<name>.<attr> / data.aws_partition.<name>.partition / data.aws_route53_zone, None when not known."""
        if kind == "aws_route53_zone" and attr in ("id", "zone_id", "name"):
            data_args = self.data_blocks.get((kind, name), {})
            if "name" in data_args:
                z_name = evaluate_expression(data_args["name"], self)
                if isinstance(z_name, str):
                    clean_z = z_name.strip().rstrip(".")
                    if attr == "name":
                        return clean_z
                    if self.engine and clean_z in self.engine.route53_zones:
                        return self.engine.route53_zones[clean_z]
            return None
        if self.region is None or self.data_blocks.get((kind, name)):  # arguments given: another region / partition
            return None
        if kind == "aws_region" and attr in ("name", "region", "id"):
            return self.region
        if kind == "aws_partition" and attr == "partition":
            return partition_of(self.region)
        return None

    def _compute_var(self, name: str):
        """Value of the variable, converted to its declared type (an omitted optional(T, default) attribute gets its default)."""
        val = self._raw_var(name)
        if name in self.types and isinstance(val, (dict, list)):
            try:
                return apply_type(val, self.types[name], self)
            except TypeUnsupported:
                return val
        return val

    def _raw_var(self, name: str):
        given = None
        if name in self.inputs:
            expr, caller = self.inputs[name]
            given = evaluate_expression(expr, caller)
            if given is not None and not isinstance(given, Unknown):
                return given
        # value the caller could not provide: the user may have filled it in variables_to_resolve.tfvars
        if name in self.overrides:
            return evaluate_expression(self.overrides[name], self)
        if isinstance(given, Unknown):
            return given  # keeps the real cause (a variable of the caller, a resource...)
        if name in self.defaults:  # also used when the caller passes null
            return evaluate_expression(self.defaults[name], self)
        if name in self.inputs:
            return None
        return Unknown({("var", self.mod_key, name)})

    def _compute_local(self, name: str):
        if name not in self.local_exprs:
            return Unknown({("expr", "error", f"local.{name} (not defined)")})
        return evaluate_expression(self.local_exprs[name], self)


class StateRecoverEngine:
    # Arguments of a module block that are not module input variables
    MODULE_META_ARGS = {"source", "version", "count", "for_each", "providers", "depends_on"}

    def __init__(self, root_dir: Path, random_values: Optional[Dict[str, str]] = None):
        self.root_dir = root_dir.resolve()
        self.resources: List[ResourceInfo] = []
        # Resources / modules whose 'count' evaluates to 0: they have no instance, so nothing to import
        self.disabled: List[str] = []
        self.modules_index: Dict[str, Path] = {}
        # Variable metadata gathered during the scan, keyed by (module key, variable name); root key is ''
        self.var_decls: Dict[Tuple[str, str], Dict[str, Optional[str]]] = {}
        self.var_inputs: Dict[Tuple[str, str], str] = {}  # expression given by the calling module
        # Values the user provided for module variables: '<module key>.<variable>' -> value
        self.var_overrides: Dict[str, str] = {}
        # Discovered Route 53 zones: zone_name -> zone_id
        self.route53_zones: Dict[str, str] = {}
        # random_id values (hex) provided by the user: key is either 'NAME' or a full address
        self.random_values: Dict[str, str] = {}
        for k, v in (random_values or {}).items():
            self._add_random_value(k, v)

    @staticmethod
    def normalize_hex(v: str) -> Optional[str]:
        v = (v or "").strip().lower()
        return v if v and len(v) % 2 == 0 and re.fullmatch(r'[0-9a-f]+', v) else None

    @staticmethod
    def hex_to_b64url(h: str) -> str:
        """Import ID of a random_id: unpadded URL-safe base64 of its bytes."""
        return base64.urlsafe_b64encode(bytes.fromhex(h)).rstrip(b"=").decode()

    def _add_random_value(self, name: str, value: str) -> None:
        norm = self.normalize_hex(value)
        if norm is None:
            print(f"[!] Ignoring random_id value for '{name}': '{value}' is not a valid hex string (even number of 0-9a-f characters)")
            return
        self.random_values.setdefault(name, norm)

    def _random_value(self, key: str, name: str) -> Optional[str]:
        addr = f"module.{key.replace('/', '.module.')}.random_id.{name}" if key else f"random_id.{name}"
        return self.random_values.get(addr) or self.random_values.get(name)

    def _load_modules_index(self) -> None:
        """Map module keys (e.g. 'pre_req_primary.database') to their directory using .terraform/modules/modules.json."""
        self.modules_index = {}
        modules_json = self.root_dir / ".terraform" / "modules" / "modules.json"
        if not modules_json.exists():
            return
        try:
            data = json.loads(modules_json.read_text(encoding="utf-8"))
            for m in data.get("Modules", []):
                mod_key = m.get("Key", "")
                mod_dir = (self.root_dir / m.get("Dir", ".")).resolve()
                if mod_key and mod_dir.is_dir():
                    self.modules_index[mod_key] = mod_dir
        except Exception as e:
            print(f"[!] Could not parse modules.json: {e}")
            return
        if self.modules_index:
            print("[+] Detected initialized modules index: modules.json")

    def scan(self) -> List[ResourceInfo]:
        """Scan the root directory and every module it calls, resolving values per module instance."""
        self.resources.clear()
        self.disabled.clear()
        self.var_decls.clear()
        self.var_inputs.clear()
        self._load_modules_index()
        # '<module key>.<variable> = ""' lines are placeholders for values still to be provided
        self.var_overrides = {
            k: v for k, v in HCLParser.load_resolve_file(self.root_dir / RESOLVE_FILE_NAME).items()
            if v.strip() not in ("", '""', "null")
        }
        raw_tfvars = HCLParser.load_tfvars(self.root_dir)
        for k, v in raw_tfvars.items():
            if k.startswith("random_id_"):
                self._add_random_value(k[len("random_id_"):], HCLParser.unquote(v))
        root = Scope(self._random_value)
        root.engine = self
        literal_env = Scope()  # tfvars values are literals: nothing to look up
        for k, v in raw_tfvars.items():
            root.inputs[k] = (v, literal_env)
        self._scan_directory(self.root_dir, root, prefix="", key="")
        return self.resources

    def _resolve_module_dir(self, directory: Path, src: str, mod_key: str) -> Optional[Path]:
        """Find the directory of a module call: local path first, otherwise the terraform init index."""
        if src.startswith(("./", "../", "/")):
            mod_dir = (directory / src).resolve()
            if mod_dir.is_dir():
                return mod_dir
        if mod_key in self.modules_index:
            return self.modules_index[mod_key]
        if src and not src.startswith(("git::", "http://", "https://", "app.terraform.io")):
            mod_dir = (directory / src).resolve()
            if mod_dir.is_dir():
                return mod_dir
        return None

    def _scan_directory(self, directory: Path, scope: Scope, prefix: str = "", key: str = "",
                        visited_dirs: Optional[set] = None):
        if visited_dirs is None:
            visited_dirs = set()

        dir_key = str(directory.resolve()) + ":" + prefix
        if dir_key in visited_dirs:
            return
        visited_dirs.add(dir_key)

        tf_files = sorted(directory.glob("*.tf"))
        tf_files = [f for f in tf_files if not f.name.startswith("imports") and ".terraform" not in f.parts]

        parsed = []
        for tf_file in tf_files:
            try:
                content = tf_file.read_text(encoding="utf-8")
            except Exception as e:
                print(f"[!] Could not read {tf_file}: {e}")
                continue
            for btype, label1, label2, body in HCLParser.extract_blocks(content):
                parsed.append((tf_file, btype, label1, label2, body))

        # Pass 1: variable defaults and locals of THIS module (files are read in any order)
        region_expr = None
        for tf_file, btype, label1, label2, body in parsed:
            if btype == "variable" and label1:
                var_attrs = HCLParser.parse_attributes(body)
                self.var_decls[(key, label1)] = {
                    "type": var_attrs.get("type"),
                    "description": HCLParser.unquote(var_attrs.get("description")) if "description" in var_attrs else None,
                    "default": var_attrs.get("default"),
                }
                if "default" in var_attrs:
                    scope.defaults[label1] = var_attrs["default"]
                if var_attrs.get("type"):
                    scope.types[label1] = var_attrs["type"]
                # value provided by the user in variables_to_resolve.tfvars, if any
                override = self.var_overrides.get(f"{key}.{label1}" if key else label1)
                if override is not None:
                    scope.overrides[label1] = override
            elif btype == "locals":
                scope.local_exprs.update(HCLParser.parse_attributes(body))
            elif btype == "data" and label1 and label2:
                scope.data_blocks[(label1, label2)] = HCLParser.parse_attributes(body)
            elif btype == "output" and label1:
                out_attrs = HCLParser.parse_attributes(body)
                if "value" in out_attrs:
                    scope.output_exprs[label1] = out_attrs["value"]
            elif btype == "provider" and label1 == "aws":
                provider_attrs = HCLParser.parse_attributes(body)
                if "alias" not in provider_attrs and "region" in provider_attrs:  # the default aws provider
                    region_expr = provider_attrs["region"]
        if region_expr is not None:
            region = evaluate_expression(region_expr, scope)
            scope.region = region if isinstance(region, str) and region else None

        # Pass 2: resources are resolved with this module's scope; module calls build the child scope
        child_modules = []
        for tf_file, btype, label1, label2, body in parsed:
            if btype == "resource" and label1 and label2:
                # Top-level attributes only: 'id'/'name' inside nested blocks (rule {}, ingress {}...) are not the resource's own
                attrs = HCLParser.parse_attributes(body)
                label = f"{prefix + '.' if prefix else ''}{label1}.{label2}"
                if self.has_no_instance(attrs, scope):
                    self.disabled.append(label)
                    continue
                instances = self.for_each_instances(attrs, scope)
                if instances == []:  # for_each is known and empty
                    self.disabled.append(label)
                    continue
                counts = self.count_instances(attrs, scope)
                if counts == []:
                    self.disabled.append(label)
                    continue

                if instances is not None:
                    for inst_key, each_value in instances:
                        res = ResourceInfo(label1, label2, tf_file, attrs, module_prefix=prefix)
                        self.resolve_instance(res, scope, inst_key, each_value)
                        scope.resources.append(res)
                        self.resources.append(res)
                elif counts is not None and len(counts) > 0:
                    for idx in counts:
                        inst_key = str(idx)
                        res = ResourceInfo(label1, label2, tf_file, attrs, module_prefix=prefix)
                        self.resolve_instance(res, scope, inst_key, None, count_index=idx)
                        scope.resources.append(res)
                        self.resources.append(res)
                else:
                    res = ResourceInfo(label1, label2, tf_file, attrs, module_prefix=prefix)
                    self.resolve_instance(res, scope, "0" if "count" in attrs else None, None)
                    scope.resources.append(res)
                    self.resources.append(res)

            elif btype == "module" and label1:
                mod_attrs = HCLParser.parse_attributes(body)
                mod_key = f"{key}.{label1}" if key else label1
                if self.has_no_instance(mod_attrs, scope):
                    self.disabled.append(f"{prefix + '.' if prefix else ''}module.{label1}")
                    continue
                src = HCLParser.unquote(mod_attrs.get("source", ""))
                mod_dir = self._resolve_module_dir(directory, src, mod_key)
                if mod_dir is None:
                    print(f"[!] Module '{mod_key}' (source: {src or 'unknown'}) could not be located: "
                          f"use --localize-modules / run 'terraform init' first. Its resources are skipped.")
                    continue

                mod_suffix = ""
                if "count" in mod_attrs:
                    mod_suffix = "[0]"
                elif "for_each" in mod_attrs:
                    for_each_inst = self.for_each_instances(mod_attrs, scope)
                    if for_each_inst and len(for_each_inst) == 1:
                        mod_suffix = f'["{for_each_inst[0][0]}"]'

                child = Scope(self._random_value, mod_key.replace(".", "/"), mod_key)
                child.engine = self
                if "providers" not in mod_attrs:  # the module uses the provider of its caller
                    child.region = scope.region
                for k, v in mod_attrs.items():
                    if k not in self.MODULE_META_ARGS:
                        child.inputs[k] = (v, scope)  # evaluated lazily, in the caller's scope
                        self.var_inputs[(mod_key, k)] = v
                scope.child_scopes[label1] = child
                if mod_suffix:
                    scope.child_scopes[f"{label1}{mod_suffix}"] = child
                child_prefix = f"{prefix}.module.{label1}{mod_suffix}" if prefix else f"module.{label1}{mod_suffix}"
                child_modules.append((mod_dir, child, child_prefix, mod_key))

        for mod_dir, child_scope, child_prefix, mod_key in child_modules:
            self._scan_directory(mod_dir, child_scope, prefix=child_prefix, key=mod_key,
                                 visited_dirs=visited_dirs)

    @staticmethod
    def count_instances(attrs: Dict[str, str], scope: Scope) -> Optional[List[int]]:
        """
        [0, 1, ..., N-1] when 'count' is evaluated to an integer N >= 1.
        [] when count == 0.
        None when there is no count, or count is not statically known.
        """
        if "count" not in attrs:
            return None
        val = evaluate_expression(attrs["count"], scope)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        n = int(val)
        return list(range(n)) if n >= 0 else None

    @staticmethod
    def for_each_instances(attrs: Dict[str, str], scope: Scope) -> Optional[List[Tuple[str, Any]]]:
        """
        (each.key, each.value) of every instance when 'for_each' can be evaluated, [] when it is empty.
        None when there is no for_each or its value / keys are not known: the resource then stays a single entry.
        """
        if "for_each" not in attrs:
            return None
        coll = evaluate_expression(attrs["for_each"], scope)
        if isinstance(coll, dict):
            return list(coll.items())
        if isinstance(coll, list) and all(isinstance(k, str) for k in coll):  # a set of strings: key == value
            return [(k, k) for k in coll]
        return None

    def resolve_instance(self, res: ResourceInfo, scope: Scope, key: Optional[str], each_value: Any, count_index: Optional[int] = None) -> None:
        """Resolve one instance of a resource (key: its for_each / count key, None otherwise) with each.* / count.index bound."""
        res.instance_key = key
        res.scope = scope
        scope.bindings = {} if each_value is None else {"each": {"key": key, "value": each_value}}
        scope.count_index, scope.count_index_used = (count_index if count_index is not None else (0 if "count" in res.raw_attributes else None)), False
        try:
            self.resolve_id(res, scope)
            res.name_hints = self.name_hints(res, scope)
            res.attr_hints = self.attr_hints(res, scope)
            res.uses_count_index = scope.count_index_used
            res.ref_values = {a: evaluate_expression(res.raw_attributes[a], scope)
                              for a in CHILD_ATTRIBUTES.get(res.resource_type, ()) if a in res.raw_attributes}
        finally:
            scope.bindings, scope.count_index = {}, None

    @staticmethod
    def has_no_instance(attrs: Dict[str, str], scope: Scope) -> bool:
        """True when 'count' is known and equals 0: the resource / module exists in the code but never in the cloud."""
        if "count" not in attrs:
            return False
        val = evaluate_expression(attrs["count"], scope)
        return isinstance(val, (int, float)) and not isinstance(val, bool) and val == 0

    @staticmethod
    def name_hints(res: ResourceInfo, scope: Scope) -> List[Tuple[str, str]]:
        """(attribute, value) of the name-like attributes that can be evaluated (random_id placeholders may remain)."""
        hints = []
        for cand in NAME_HINT_ATTRIBUTES:
            root, _, sub = cand.partition(".")
            if root not in res.raw_attributes:
                continue
            val = evaluate_expression(res.raw_attributes[root], scope)
            if sub and isinstance(val, dict):
                val = val.get(sub)
            if isinstance(val, str) and val and "${" not in val:
                hints.append((cand, val))
        return hints

    @staticmethod
    def attr_hints(res: ResourceInfo, scope: Scope) -> List[Tuple[str, str]]:
        """(attribute, value) of the STRONG_ATTRIBUTES that can be evaluated."""
        hints = []
        for attr in STRONG_ATTRIBUTES:
            if attr in res.raw_attributes:
                val = evaluate_expression(res.raw_attributes[attr], scope)
                if val is not None and not isinstance(val, Unknown):
                    s_val = str(val).strip()
                    if s_val and "${" not in s_val and "@RID(" not in s_val:
                        hints.append((attr, s_val))
        return hints

    @staticmethod
    def is_valid_hcl_id(val: Optional[str]) -> bool:
        """Check if string is a valid, clean literal ID for an HCL import block."""
        if not val or not isinstance(val, str):
            return False
        if "\n" in val or "\r" in val or '"' in val:
            return False
        if re.search(r'[\$\{\}\(\)\[\]\?\=]', val):
            return False
        # Reference to another object (e.g. aws_security_group.tls.id), not a literal ID
        if re.match(r'^(?:data|module|local|var|each|count|self|path|(?:aws|random|time|tls|null|terraform|cloudinit|http)_[a-z0-9_]+)\.', val.strip()):
            return False
        # Allow alphanumeric, hyphens, underscores, dots, slashes, colons, asterisks, at signs, pipes
        return bool(re.match(r'^[a-zA-Z0-9_\-\./:@*|]+$', val.strip()))

    def resolve_id(self, res: ResourceInfo, scope: Scope):
        """Deduce cloud resource ID using rules and attributes."""
        rtype = res.resource_type

        # random_id has no cloud object: its import ID comes from the value found in resource names
        if rtype == "random_id":
            hex_val = self._random_value(scope.key, res.resource_name)
            if hex_val:
                res.inferred_id = self.hex_to_b64url(hex_val)
                res.id_source = "random_id value provided via --random-id / tfvars"
                res.is_resolved = True
            else:
                res.inferred_id = None
                res.id_source = "random_id: value must be found in your cloud provider, see hints"
            return

        self._resolve_from_attributes(res, scope)
        note = IMPORT_ID_NOT_IN_CODE.get(rtype)
        if note and res.is_resolved and not res.id_source.endswith(("'arn'", "'id'")):
            # The name written in the code is not what 'terraform import' expects: kept for the hints, never used as the ID
            res.is_resolved, res.import_id_note = False, note
            res.id_source = f"the import ID of {rtype} is {note}, not the name in the code"

    def _resolve_from_attributes(self, res: ResourceInfo, scope: Scope):
        rtype, attrs = res.resource_type, res.raw_attributes
        # Specific rules for this resource type first, then generic candidates
        for label, candidates in (("attribute", RESOURCE_ID_RULES.get(rtype, [])),
                                  ("generic attribute", GENERIC_ID_CANDIDATES)):
            for cand in candidates:
                root, _, sub = cand.partition(".")  # 'tags.Name' -> attribute 'tags', key 'Name'
                if root not in attrs:
                    continue
                val = evaluate_expression(attrs[root], scope)
                if sub and isinstance(val, dict):
                    val = val.get(sub)
                if isinstance(val, Unknown):
                    res.unknown_causes = val.causes
                    res.inferred_id = " ".join(attrs[root].split())
                    res.id_source = f"expression '{cand}'"
                    return
                if val is None or isinstance(val, (list, dict)) or sub and not isinstance(val, (str, int, float, bool)):
                    continue  # null or not an ID: try the next candidate
                text = to_text(val)
                res.inferred_id = text
                if self.is_valid_hcl_id(text):
                    res.id_source = f"{label} '{cand}'"
                    res.is_resolved = True
                    return
                if text:
                    res.id_source = f"{label} expression '{cand}'"  # e.g. still holds a random_id placeholder
                    return

        # Fallback: resource name itself for certain common patterns or placeholder
        res.inferred_id = re.sub(r'[^a-zA-Z0-9_\-]', '_', res.resource_name)
        res.id_source = "resource name fallback (verify manually)"
