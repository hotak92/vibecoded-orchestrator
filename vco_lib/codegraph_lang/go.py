# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Go extractor for the code-graph analyzer (P2f stage 2, v0.2.76).

Moved VERBATIM from ``templates/scripts/analyze_code_graph.py``:
``_go_methods_for_struct`` (V52-O.11.F.2-GO per-struct method
attribution) and ``CodeGraphAnalyzer._analyze_go_file`` — the move itself was verbatim apart from
the mechanical ``self.`` -> ``ctx.`` rename (``ctx`` IS the analyzer
instance) and the analyzer-resident embedding seams reached via ``ctx.``.
Behaviour has since been CORRECTED here (v0.2.92 and WP-5b — see the notes
below), so it is no longer byte-identical to the analyzer's original;
``tests/test_codegraph_golden.py`` pins what it does TODAY, and the
corpus README explains why a snapshot is evidence of behaviour rather
than of correctness.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from vco_lib.codegraph_entities import (
    CodeEntity,
    FileExtraction,
    InteractionGroup,
    KIND_CLASS,
    KIND_FUNCTION,
    ModuleDescriptor,
)
from vco_lib.codegraph_defs import extract_definitions, note_path
from vco_lib.codegraph_lang._shared import (
    _extract_balanced_block,
    _extract_external_calls,
    blank_block_comments_preserving_lines,
    run_pure_extractor,
)


def _go_methods_for_struct(
    content_clean: str,
    struct_name: str,
    source_lines: List[str],
) -> List[str]:
    """V52-O.11.F.2-GO (v0.2.52, 2026-06-09): extract methods declared on
    ``struct_name`` via Go's receiver syntax.

    Replaces the pre-V52-O.11.F.2-GO line that ran
    ``func_pattern.finditer(content_clean)`` unconditionally — the same
    bug as Rust's V52-O.11.F, applied to the Go parser. Audit a79152
    flagged the four parallel sites (Go, JS/TS, Java, C#); this fix
    closes the Go one. A 50-fn Go file with 3 structs produced 150
    incorrect method attributions, drowning real signal in the
    ``query_code_structure(methods, StructName)`` MCP path.

    Go's method-scoping model (CRITICAL difference from Rust):

      Go does NOT use ``impl <Type> { ... }``. Methods are functions
      with a **receiver** declared BEFORE the function name:

          func (recv *Foo) MethodName(args...) ReturnType { ... }
          func (recv  Foo) MethodName(args...) ReturnType { ... }

      The token between the receiver-paren and the close-paren is the
      type. A leading ``*`` denotes a pointer receiver; both pointer
      and value receivers are methods on the same type.

    Algorithm:

      1. Match every ``func (<recv_var> [*&]?<struct_name>) <Name>(``
         pattern in ``content_clean``. The receiver variable name is
         arbitrary (often a single letter), so we accept ``\\w+`` for it.
         Whitespace around the type is lenient because Go style varies.
      2. Collect ``<Name>`` values. Deduplicate, preserving first-seen
         order — a struct can have a method declared on both the
         pointer and value receiver in pathological code, but only one
         name lands in the methods list.
      3. We DO NOT pick up receiver-less ``func Name(...)`` declarations
         — those are package-level free functions, not methods. They
         get processed by the separate function-entry loop downstream.

    Returns empty list if no receiver-bound functions match — common
    for plain data structs (`type Config struct { ... }`) that only
    carry fields, and for interfaces whose method set is defined via
    the interface body itself (the interface body's method declarations
    don't use `func` keyword, so the regex correctly ignores them).

    Limitations:
      - Generic Go methods (Go 1.18+, ``func (s *Foo[T]) Method()...``)
        are matched: the ``[*&]?<struct_name>`` segment captures the
        bare name and the optional ``[T]`` generic parameter follows
        before the close-paren, which we tolerate via a permissive
        post-name pattern (``[^)]*``).
      - Methods declared in another file of the same package on the
        same type are correctly NOT picked up here — they only land
        in the methods list when the OTHER file is being analyzed
        (each file is parsed independently). This is consistent with
        the Rust path's per-file scoping and with how Go's tooling
        itself reports methods.
      - Doesn't follow embedded-struct method promotion (interfaces
        that embed another interface's method set, struct types that
        embed another struct). Those are intentionally out of scope
        for this regex-based parser; tree-sitter is the right tool
        for that level of fidelity (queued as V52-O.11.G in backlog).
    """
    escaped = re.escape(struct_name)
    # Receiver shape:
    #   func ( <recv_var> [*&]? <struct_name> [generics?] ) <Name> (
    # Notes on each piece:
    #   - `func\s*\(` — opening receiver paren, possibly with
    #     whitespace between `func` and `(` (rare but legal style).
    #   - `\s*\w+\s+` — the receiver variable name (e.g. `f`, `recv`,
    #     `self`). Mandatory in Go syntax: anonymous receivers don't
    #     exist (you can use `_` but it's still a word char).
    #   - `[*&]?` — optional pointer marker. `&` isn't legal Go syntax
    #     for receivers, but we include it for robustness against
    #     hand-written test fixtures and the cost of one extra char in
    #     the regex is negligible. Real Go code only uses `*`.
    #   - `{escaped}` — the literal struct name, regex-escaped.
    #   - `[^)]*` — anything else up to the closing receiver paren
    #     (covers generic parameters like `[T]`, type assertions, and
    #     trailing whitespace).
    #   - `\)` — closing receiver paren.
    #   - `\s+(\w+)\s*\(` — the method name (captured) followed by its
    #     own argument paren. The trailing `\(` anchors us to a real
    #     function declaration vs. a stray `func (...)` cast expression.
    method_pattern = re.compile(
        rf"func\s*\(\s*\w+\s+[*&]?{escaped}[^)]*\)\s+(\w+)\s*\(",
        re.MULTILINE,
    )

    methods: List[str] = []
    seen: set = set()
    for m in method_pattern.finditer(content_clean):
        name = m.group(1)
        if name in seen:
            continue
        seen.add(name)
        methods.append(name)
    return methods


def _regex_go_definitions(
    content_clean: str, source_lines: List[str],
) -> Tuple[List[Tuple[str, int, int, List[str]]], List[Tuple[str, str, int, int]]]:
    """REGEX definitions discovery — the FALLBACK when the tree-sitter Go
    grammar cannot load (``vco_lib.codegraph_defs``). Returns
    ``(types, functions)``: types ``(name, start_line, end_line, methods)``,
    functions ``(name, args, start_line, end_line)``. Behaviour is the
    pre-v0.2.102 regex extractor's, unchanged (golden regex snapshots)."""
    # Structs / interfaces as "classes"
    type_pattern = re.compile(r'type\s+([\w]+)\s+(?:struct|interface)\s*\{', re.MULTILINE)
    # v0.2.92 WP-5b: a LIST of (name, start_line), not a dict keyed by name —
    # see the same change in `ruby.py`, where the fixture proves the loss.
    # Two same-named types in ONE file are legal when declared inside
    # different function bodies (`func f() { type cfg struct{…} }`), and
    # this pattern is not anchored to package scope, so the dict
    # silently kept only the last.
    # The writer's occurrence disambiguator keys on `(kind, identity_key)` and
    # already covers KIND_CLASS, so the second declaration lands as `<name>#2`.
    struct_decls: List[Tuple[str, int]] = []
    for m in type_pattern.finditer(content_clean):
        name = m.group(1)
        start_line = content_clean[:m.start()].count('\n') + 1
        struct_decls.append((name, start_line))

    # Functions: func Name(...) and methods: func (recv Type) Name(...)
    func_pattern = re.compile(
        r'func\s+(?:\([^)]+\)\s+)?([\w]+)\s*\(([^)]*)\)',
        re.MULTILINE
    )

    types_out: List[Tuple[str, int, int, List[str]]] = []
    for sname, start_line in struct_decls:
        _class_end_line = _extract_balanced_block(source_lines, start_line, language="go")  # V52-O.11.E (was: start_line + 40)
        # V52-O.11.F.2-GO (v0.2.52): `methods` scoped to receiver-bound funcs.
        methods = _go_methods_for_struct(content_clean, sname, source_lines)
        types_out.append((sname, start_line, _class_end_line, methods))

    funcs_out: List[Tuple[str, str, int, int]] = []
    for m in func_pattern.finditer(content_clean):
        fname, args_str = m.group(1), m.group(2)
        if fname[0].islower() and fname in ('if', 'for', 'switch', 'select'):
            continue
        start_line = content_clean[:m.start()].count('\n') + 1
        end_line = _extract_balanced_block(source_lines, start_line, language="go")  # V52-O.11.E (was: start_line + 40)
        funcs_out.append((fname, args_str, start_line, end_line))
    return types_out, funcs_out


def extract_go_file(
    source_text: str, file_path: Path, repo_root: Path, helpers: Any,
) -> FileExtraction:
    """Pure producer: parse a Go file, RETURN a :class:`FileExtraction`."""
    content = source_text
    source_lines = content.split('\n')
    loc = len([line for line in source_lines
               if line.strip() and not line.strip().startswith('//')])
    file_hash = hashlib.sha256(content.encode()).hexdigest()
    relative_path = file_path.relative_to(repo_root).as_posix()

    # Strip comments
    content_clean = re.sub(r'//.*$', '', content, flags=re.MULTILINE)
    content_clean = blank_block_comments_preserving_lines(content_clean)

    # Imports
    single_imports = re.findall(r'import\s+"([^"]+)"', content)
    # NOT a comment scrub (v0.2.92 §3.3): this flattens a parenthesised import
    # BLOCK so the quoted paths can be harvested. Its result feeds `findall` and
    # is discarded — no line number is ever derived from it, so it is exempt
    # from the newline-preserving rule that governs `blank_block_comments_*`.
    block_imports = re.findall(r'"([^"]+)"', re.sub(r'import\s*\(([^)]*)\)', r'\1', content, flags=re.DOTALL))
    imports = list(dict.fromkeys(single_imports + block_imports))

    # Types + functions: tree-sitter first (v0.2.102), regex fallback.
    # Records: types (name, start_line, end_line, methods, is_struct_or_interface);
    #          funcs (name, args, start_line, end_line).
    defs = extract_definitions("go", content, origin=relative_path)
    #: The receiver type of a method (names same-named twins).
    owners: Dict[Tuple[str, int], Optional[str]] = {}
    if defs is not None:
        note_path("go", "tree-sitter")
        types = [
            (c.name, c.start_line, c.end_line, defs.methods_of(c.name), c.keyword in ("struct", "interface"))
            for c in defs.classes
        ]
        funcs = [(f.name, f.params, f.start_line, f.end_line) for f in defs.functions]
        owners = {(f.name, f.start_line): f.container for f in defs.functions}
    else:
        note_path("go", "regex")
        regex_types, funcs = _regex_go_definitions(content_clean, source_lines)
        types = [(n, s_, e_, m, True) for n, s_, e_, m in regex_types]

    #: Unique type names in source order — what the module summary lists.
    struct_names: List[str] = list(dict.fromkeys(t[0] for t in types))

    # Module summary
    pkg_match = re.search(r'^package\s+(\w+)', content, re.MULTILINE)
    pkg_name = pkg_match.group(1) if pkg_match else file_path.stem
    file_comment = ''
    for line in source_lines[:15]:
        s = line.strip()
        if s.startswith('//'):
            file_comment = s.lstrip('/').strip()
            break
    summary_parts = [f"Go module: {relative_path} (package {pkg_name})"]
    if file_comment:
        summary_parts.append(file_comment)
    if struct_names:
        summary_parts.append(f"Types: {', '.join(struct_names[:8])}")
    module_summary = '\n'.join(summary_parts)

    complexity = float(1 + sum(content_clean.count(kw)
                               for kw in ['if ', 'for ', 'switch ', 'select {']))

    module = ModuleDescriptor(
        path=relative_path, language="Go", loc=loc, complexity=complexity,
        last_modified=datetime.fromtimestamp(file_path.stat().st_mtime, tz=timezone.utc),
        file_hash=file_hash, imports=imports, module_summary=module_summary,
    )
    entities: List[CodeEntity] = []
    stats: Dict[str, int] = {'modules': 1, 'classes': 0, 'functions': 0}

    # Struct/interface entries
    # v0.2.92 — the `end_line` convention. `_extract_balanced_block` returns
    # the 1-indexed CLOSING line, and its docstring states that IS the
    # `end_line` at every caller site. This loop used to store
    # `start_line + len(class_lines)`, which is that line PLUS ONE, while the
    # FUNCTION loop below already used the returned value directly. One
    # convention now; the golden corpus had ratified the +1 across 7 languages.
    for sname, start_line, _class_end_line, methods, struct_like in types:
        class_lines = source_lines[max(0, start_line - 1):_class_end_line]
        class_body = '\n'.join(class_lines)
        # Struct/interface rows keep their pre-v0.2.102 signature; other named
        # types (`type ID string`, func types, aliases — tree-sitter only)
        # are labelled plainly.
        signature = f"type {sname} struct/interface" if struct_like else f"type {sname}"
        # `methods` (V52-O.11.F.2-GO): receiver-bound functions of `sname` —
        # from the tree-sitter receiver types, or `_go_methods_for_struct`
        # on the regex fallback.
        entities.append(CodeEntity(
            kind=KIND_CLASS, file_path_rel=relative_path,
            name=sname, full_name=f"{pkg_name}.{sname}",
            body=class_body, signature=signature, doc="",
            start_line=start_line, end_line=_class_end_line,
            project=helpers.project_name,
            extras={"methods": methods[:20]},
            deferred_embed=(
                lambda sig=signature, cb=class_body:
                helpers.embed_class(sig, cb, language="go")
            ),
        ))
        stats['classes'] += 1

    # Function entries
    for fname, args_str, start_line, end_line in funcs:
        body = '\n'.join(source_lines[max(0, start_line - 1):end_line])
        full_name = f"{pkg_name}.{fname}"
        signature = f"func {fname}({args_str})"
        entities.append(CodeEntity(
            kind=KIND_FUNCTION, file_path_rel=relative_path,
            name=fname, full_name=full_name,
            body=body, signature=signature, doc="",
            start_line=start_line, end_line=end_line,
            owner=owners.get((fname, start_line)),
            is_async=False, project=helpers.project_name,
            deferred_embed=(
                lambda sig=signature, fb=body:
                helpers.embed_function(sig, fb, language="go")
            ),
        ))
        stats['functions'] += 1

    # Cross-language interactions (writer replays with the module UUID).
    interactions: List[InteractionGroup] = []
    ix = _extract_external_calls(content_clean, imports, "Go", relative_path)
    if ix:
        interactions.append(InteractionGroup(interactions=ix, language="Go"))

    return FileExtraction(
        module=module, entities=entities, interactions=interactions,
        imports=[], stats=stats,
    )


def analyze_go_file(ctx: Any, file_path: Path, repo_root: Path) -> Dict[str, int]:
    """Thin shim: skip gates analyzer-side, then extract -> write."""
    return run_pure_extractor(
        ctx, file_path, repo_root, extract_go_file,
        {'modules': 0, 'classes': 0, 'functions': 0},
    )
