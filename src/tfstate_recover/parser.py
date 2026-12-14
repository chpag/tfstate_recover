# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

"""Lightweight HCL parser: extracts blocks and raw attribute expressions without external dependencies."""

import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .constants import RESOLVE_FILE_NAME
from .evaluator import skip_string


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

    @staticmethod
    def unquote(raw: Optional[str]) -> str:
        """Text of a plain string literal ("abc" -> abc); anything else is returned as is."""
        raw = (raw or "").strip()
        return raw[1:-1] if len(raw) >= 2 and raw[0] == raw[-1] == '"' else raw

    @staticmethod
    def _scan_expr(s: str, i: int, block: bool = False) -> int:
        """
        Index just after the expression starting at s[i]. It ends at a newline outside any bracket or string
        (heredocs included); for a block (s[i] is its '{') it ends after the matching '}'.
        """
        n, depth = len(s), 0
        while i < n:
            c = s[i]
            if c == '"':
                try:
                    i = skip_string(s, i + 1)
                except ValueError:
                    return n
                continue
            if c == "<" and s.startswith("<<", i):
                m = re.match(r'<<-?([A-Za-z_][A-Za-z0-9_]*)[ \t]*\n', s[i:])
                if m:
                    end = re.compile(r'^[ \t]*' + m.group(1) + r'[ \t]*$', re.M).search(s, i + m.end())
                    return end.end() if end else n
            if c in "([{":
                depth += 1
            elif c in ")]}":
                depth -= 1
                if block and depth <= 0:
                    return i + 1
            elif c == "\n" and depth <= 0 and not block:
                return i
            i += 1
        return n

    @classmethod
    def parse_attributes(cls, body: str) -> Dict[str, str]:
        """
        Top-level 'key = expression' pairs of a block body, as RAW expression text: quotes are kept
        (so "abc" and abc stay different) and multi-line values (objects, lists, heredocs) are complete.
        Nested blocks (lifecycle {}, rule {}, validation {}...) are skipped.
        """
        attrs: Dict[str, str] = {}
        key_re = re.compile(r'[A-Za-z0-9_\.\-]+')
        i, n = 0, len(body)
        while i < n:
            if body[i].isspace():
                i += 1
                continue
            m = key_re.match(body, i)
            eol = body.find("\n", i)
            eol = n if eol < 0 else eol
            if not m:
                i = eol
                continue
            j = m.end()
            while j < n and body[j] in " \t":
                j += 1
            if body.startswith("=", j) and not body.startswith("==", j):
                start = j + 1
                end = cls._scan_expr(body, start)
                attrs[m.group(0)] = body[start:end].strip()
                i = end
            else:
                # block header ('name "label" {'): skip the whole block
                brace = body.find("{", j, eol)
                i = cls._scan_expr(body, brace, block=True) if brace >= 0 else eol
        return attrs

    @classmethod
    def load_tfvars(cls, root_dir: Path) -> Dict[str, str]:
        """Variable values (raw expression text) from *.tfvars, *.auto.tfvars and *.tfvars.json."""
        vars_map: Dict[str, str] = {}

        for tfvars_path in sorted(root_dir.glob("*.tfvars")):  # also matches *.auto.tfvars
            if tfvars_path.name == RESOLVE_FILE_NAME:
                continue  # read separately (supports '<module>.<variable>' keys)
            try:
                vars_map.update(cls.parse_attributes(cls.strip_comments(tfvars_path.read_text(encoding="utf-8"))))
            except Exception as e:
                print(f"[!] Warning reading {tfvars_path}: {e}")

        for tfvars_json in sorted(root_dir.glob("*.tfvars.json")):  # also matches *.auto.tfvars.json
            try:
                data = json.loads(tfvars_json.read_text(encoding="utf-8"))
                for k, v in data.items():
                    vars_map[k] = json.dumps(v)  # JSON is a valid HCL expression
            except Exception as e:
                print(f"[!] Warning reading {tfvars_json}: {e}")

        return vars_map

    @classmethod
    def load_resolve_file(cls, path: Path) -> Dict[str, str]:
        """Read the assignments of variables_to_resolve.tfvars (keys may be '<module key>.<variable>'), raw text."""
        if not path.exists():
            return {}
        try:
            return cls.parse_attributes(cls.strip_comments(path.read_text(encoding="utf-8")))
        except Exception as e:
            print(f"[!] Warning reading {path}: {e}")
            return {}
