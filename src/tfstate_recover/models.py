# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

"""Data model of a discovered Terraform resource."""

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class ResourceInfo:
    def __init__(self, resource_type: str, resource_name: str, file_path: Path, raw_attributes: Dict[str, str], module_prefix: str = ""):
        self.resource_type = resource_type
        self.resource_name = resource_name
        self.file_path = file_path
        self.raw_attributes = raw_attributes
        self.module_prefix = module_prefix
        self.address_override: Optional[str] = None
        self.inferred_id: Optional[str] = None
        self.id_source: Optional[str] = None
        self.is_resolved: bool = False
        # Why the ID expression could not be evaluated (see Unknown.causes); empty when it was
        self.unknown_causes: frozenset = frozenset()
        # True when the ID / hints were computed with count.index = 0: they are valid for the first instance only
        self.uses_count_index = False
        # (attribute, value) pairs naming the cloud object (name, bucket, tags.Name...); values may hold random_id tokens
        self.name_hints: List[Tuple[str, str]] = []
        # (attribute, value) pairs of STRONG_ATTRIBUTES that can be evaluated: cidr_block, description...
        self.attr_hints: List[Tuple[str, str]] = []
        # Objects found by 'terraform query' when several match this resource (shown as comments, never chosen)
        self.query_candidates: List[str] = []
        # for_each key of this instance (for_each evaluated), or "0" for a resource with count (only the first instance)
        self.instance_key: Optional[str] = None
        # Set when the import ID of this type is not the name found in the code (see constants.IMPORT_ID_NOT_IN_CODE)
        self.import_id_note: Optional[str] = None
        # Set when a child resource waits for its parent (whose ID is not known yet): says which one
        self.waiting_for: Optional[str] = None
        # Value of the attributes the child rules read (IMPORT_ID_OF_PARENT, COMPOSITE_IMPORT_ID): text or a Ref
        self.ref_values: Dict[str, Any] = {}
        # Module scope in which this resource was declared (for lazy output/reference re-evaluation)
        self.scope: Optional[Any] = None

    @property
    def module_path(self) -> str:
        """Module path as in .terraform/modules/modules.json: 'module.a.module.b' -> 'a.b' ('' for root)."""
        return self.module_prefix.replace("module.", "") if self.module_prefix else ""

    @property
    def module_key(self) -> str:
        """Module path as used in tokens: 'module.a.module.b' -> 'a/b' ('' for root)."""
        return self.module_prefix.replace("module.", "").replace(".", "/")

    @property
    def has_for_each(self) -> bool:
        return "for_each" in self.raw_attributes

    @property
    def address(self) -> str:
        if self.address_override:
            return self.address_override
        if self.module_prefix:
            base = f"{self.module_prefix}.{self.resource_type}.{self.resource_name}"
        else:
            base = f"{self.resource_type}.{self.resource_name}"
        # Import targets must carry an instance key when the resource uses count/for_each
        if self.has_for_each:
            if self.instance_key is not None:
                return base + '["' + self.instance_key.replace("\\", "\\\\").replace('"', '\\"') + '"]'
            return f'{base}["<KEY>"]'
        if "count" in self.raw_attributes:
            idx = self.instance_key if self.instance_key is not None else "0"
            return f"{base}[{idx}]"
        return base

    def __repr__(self) -> str:
        return f"<Resource {self.address} (id={self.inferred_id or 'UNKNOWN'})>"
