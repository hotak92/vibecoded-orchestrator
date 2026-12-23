# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: ``//`` inside a string is not a comment, so a literal
``https://`` call is found in the languages whose comments start with ``//``."""
from __future__ import annotations

import re
import types
from pathlib import Path

import pytest

from vco_lib.codegraph_extractor_generation import extraction_gains
from vco_lib.codegraph_lang import _shared
from vco_lib.codegraph_lang._shared import strip_comments
from vco_lib.codegraph_lang.cpp import extract_cpp_file
from vco_lib.codegraph_lang.csharp import extract_csharp_file
from vco_lib.codegraph_lang.go import extract_go_file
from vco_lib.codegraph_lang.java import extract_java_file
from vco_lib.codegraph_lang.javascript import extract_js_file
from vco_lib.codegraph_lang.rust import extract_rust_file

U = "https://api.example.com/v1/items"
HELPERS = types.SimpleNamespace(project_name="P", generate_embedding=lambda *_a: None)


def _calls(extract, name: str, source: str, tmp_path: Path) -> list:
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    fx = extract(source, path, tmp_path, HELPERS)
    found = [(i["protocol"], i["raw_target"]) for g in fx.interactions for i in g.interactions]
    assert extraction_gains(fx) is bool(found)
    return found


@pytest.mark.parametrize("extract,name,call,verb", [
    (extract_js_file, "a.js", f'const r = await fetch("{U}");', "GET"),
    (extract_js_file, "a.ts", f"axios.post('{U}', body);", "POST"),
    (extract_js_file, "a.ts", f"const r = await fetch(`{U}`);", "GET"),
    (extract_go_file, "a.go", f'import "net/http"\nfunc f() {{ http.Get("{U}") }}', "GET"),
    (extract_go_file, "a.go",
     f'import "net/http"\nfunc f() {{ http.NewRequestWithContext(ctx, "PUT", "{U}", nil) }}', "PUT"),
    (extract_java_file, "A.java",
     f'class A {{ void f() {{ HttpRequest.newBuilder(URI.create("{U}")).build(); }} }}', "GET"),
    (extract_csharp_file, "A.cs",
     f'class A {{ async Task F() {{ await _client.PostAsync("{U}", body); }} }}', "POST"),
    (extract_csharp_file, "A.cs",
     f'class A {{ async Task F() {{ await http.GetFromJsonAsync<Item>("{U}"); }} }}', "GET"),
    (extract_cpp_file, "a.cpp", f'void f() {{ client.get("{U}"); }}', "GET"),
    (extract_rust_file, "a.rs", f'async fn f() {{ reqwest::get("{U}").await; }}', "GET"),
    (extract_rust_file, "a.rs", f'fn f() {{ client.delete("{U}").send(); }}', "DELETE"),
])
def test_a_literal_url_call_is_found(extract, name, call, verb, tmp_path: Path) -> None:
    comment = f'// client.get("{U}/old")\n/* fetch("{U}/older") */\n'
    assert _calls(extract, name, comment + call + "\n", tmp_path) == [(verb, U)]


@pytest.mark.parametrize("call", ['session.get("some-key-name")', 'got("something else")', 'client("abcdef")'])
def test_without_an_import_only_a_whole_url_counts(call: str, tmp_path: Path) -> None:
    assert _calls(extract_js_file, "a.js", call + ";\n", tmp_path) == []


def test_strip_comments_keeps_strings_and_lines() -> None:
    source = (
        'a("http://x"); // gone "http://y"\n'
        "b('// kept'); /* gone */ c();\n"
        "int/*x*/y; /* one\n two // still\n three */ d();\n"
        "`multi // kept\n line // kept`; e(); // gone\n"
        "no_marks_here()\n"
    )
    out = strip_comments(source, "javascript")
    assert out.count("\n") == source.count("\n")
    assert "gone" not in out and "still" not in out and "int y" in out
    assert out.count("kept") == 3 and '"http://x"' in out and "d();" in out and "e();" in out


def test_a_block_comment_that_never_closes_hides_nothing() -> None:
    source = "class A {}\n/* never closed\nclass B {}\n"
    assert strip_comments(source, "java") == source


def test_no_extractor_cuts_a_line_at_two_slashes_itself() -> None:
    cut = re.compile(r"re\.sub\(r?['\"]//")
    owners = [p.name for p in Path(_shared.__file__).parent.glob("*.py")
              if cut.search(p.read_text(encoding="utf-8"))]
    assert owners == ["_shared.py"]
