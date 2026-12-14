# Copyright IBM Corp. 2021, 2026
# SPDX-License-Identifier: MPL-2.0

from tfstate_recover.parser import HCLParser


def test_parse_attributes_keeps_raw_text_and_multiline_values():
    body = (
        'name = "x"\n'
        'tags = {\n  Name = "a"\n  k = var.y\n}\n'
        'lifecycle {\n  ignore_changes = [x]\n}\n'
        'count = var.c ? 1 : 0\n'
        'd = <<-EOT\n  hi\n  EOT\n'
        'z = 3'
    )
    attrs = HCLParser.parse_attributes(body)
    assert attrs["name"] == '"x"'
    assert attrs["tags"] == '{\n  Name = "a"\n  k = var.y\n}'
    assert attrs["count"] == "var.c ? 1 : 0"
    assert attrs["d"] == "<<-EOT\n  hi\n  EOT"
    assert attrs["z"] == "3"
    assert "ignore_changes" not in attrs  # nested block attributes are not the resource's own


def test_unquote_only_plain_strings():
    assert HCLParser.unquote('"abc"') == "abc"
    assert HCLParser.unquote("var.x") == "var.x"


def test_extract_blocks_ignores_comments():
    blocks = HCLParser.extract_blocks('# resource "a" "b" {}\nresource "aws_s3_bucket" "b" {\n  bucket = "x" # note\n}\n')
    assert [(b[0], b[1], b[2]) for b in blocks] == [("resource", "aws_s3_bucket", "b")]
