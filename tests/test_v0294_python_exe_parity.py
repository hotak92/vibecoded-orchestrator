# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""THE interpreter-ladder parity pin — Python / Rust / shell(sh) / shell(ps1).

``vco_lib/python_exe.py`` and
``launcher/src-tauri/vct-launcher-core/src/python_resolve.rs`` walk the SAME
ladder to answer the same question: "which interpreter can run our own code?".

That is a C-tier mirror under CLAUDE.md's A>B>C rule, and it is the one shape
that genuinely resists A and B: the Rust side has to FIND a Python interpreter
before it can call one, so it cannot delegate to the Python implementation, and
a config file it parsed would still need a parser on both sides for data this
small. What the rule then demands is that only the DATA differs by transport —
and that a test locks it. This is that test.

v0.2.94 review item 2b: there are FOUR ladders, not two. The shipped shell
wrappers resolve the same interpreter through
``templates/scripts/vct_venv_ladder.sh`` and its ``.ps1`` sibling, and those two
had drifted from the other two in every dimension this file pins — a
`Scripts/python3.exe` name no other side probed, a `Scripts/python.exe`-first
order on the PowerShell side, no `bin/python3` there at all, and no
`$VCT_ORCHESTRATOR_ROOT` tier in either shell or Rust. One test, four sources,
so a divergence has nowhere to hide.

It extracts, FROM EACH SOURCE:
  * the env-var names (`$VCT_VENV`, `$VCT_INSTALL_ROOT`, `$VCT_ORCHESTRATOR_ROOT`),
  * the venv directory layouts probed under an install root,
  * the interpreter file names probed inside each layout,
and asserts each against the Python constants, ORDER INCLUDED — order is
behaviour here (a machine with both `.venv` and the legacy
`claude_mcp_servers/.venv` must get the same answer from every side).

Why it matters: the 2026-09-09 field defect was the launcher's bundle path NOT
using this ladder at all. Having fixed that, the two sides now decide the same
thing on every install/update path, and a silent divergence would put us back
where we started — with one half of the system spawning a python the other half
would have rejected.

v0.2.112: the same file answers a SECOND question, and that half is pinned
here too rather than by a second parity test — the bootstrap interpreter
("which REAL system Python can run a stdlib-only child such as
``install.py``?"). Its candidate order is data, the same C-tier mirror for the
same reason, and the data lives in ``python_exe.py`` beside the ladder's.
"""

from __future__ import annotations

import collections
import functools
import re
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import python_exe as px  # noqa: E402
from tests.common.rust_source import cfg_test_spans, production_source  # noqa: E402

_RUST = (
    REPO_ROOT
    / "launcher" / "src-tauri" / "vct-launcher-core" / "src" / "python_resolve.rs"
)
_LADDER_SH = REPO_ROOT / "templates" / "scripts" / "vct_venv_ladder.sh"
_LADDER_PS1 = REPO_ROOT / "templates" / "scripts" / "vct_venv_ladder.ps1"


def _rust_source() -> str:
    return _RUST.read_text(encoding="utf-8")


def _join_chain(expr: str) -> str:
    """``root.join("a").join("b")`` → ``"a/b"`` (POSIX-normalised)."""
    return "/".join(re.findall(r'\.join\("([^"]+)"\)', expr))


def _block_after(src: str, header: str) -> str:
    """The bracketed list literal that follows ``header``."""
    start = src.index(header) + len(header)
    depth = 0
    for i, ch in enumerate(src[start:], start=start):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
    raise AssertionError(f"unterminated list after {header!r}")


class RustSourceIsShapedAsExpected(unittest.TestCase):
    """A parity test that silently extracts nothing passes forever."""

    def test_the_rust_file_exists_and_declares_the_pin(self):
        self.assertTrue(_RUST.is_file(), f"{_RUST} is missing")
        src = _rust_source()
        self.assertIn(
            "MUST MATCH `vco_lib/python_exe.py`", src,
            "the Rust mirror must declare its Python counterpart by name — a "
            "mirror nobody knows is a mirror is how mirrors drift",
        )

    def test_the_python_module_declares_the_pin(self):
        body = (REPO_ROOT / "vco_lib" / "python_exe.py").read_text(encoding="utf-8")
        self.assertIn(
            "MUST MATCH launcher/src-tauri/vct-launcher-core/src/python_resolve.rs",
            body,
            "the Python side must name the Rust mirror it is pinned to",
        )


class LadderDataParity(unittest.TestCase):
    def test_env_var_names_match(self):
        src = _rust_source()
        self.assertIn(f'std::env::var("{px.VENV_ENV_VAR}")', src,
                      "the Rust ladder must read the same override env var")
        # v0.2.94: the install-root vars are read through ONE loop over both
        # names (they were a single hardcoded `std::env::var("VCT_INSTALL_ROOT")`
        # before `VCT_ORCHESTRATOR_ROOT` joined), so the literals are asserted
        # rather than the call shape.
        for var in px.INSTALL_ROOT_ENV_VARS:
            self.assertIn(f'"{var}"', src,
                          f"the Rust ladder must read ${var}")

    def test_venv_layouts_match_in_order(self):
        block = _block_after(_rust_source(), "for layout in ")
        rust_layouts = [
            _join_chain(line) for line in block.splitlines()
            if ".join(" in line
        ]
        self.assertEqual(
            rust_layouts, list(px.VENV_LAYOUTS),
            "the venv layouts (and their ORDER — a clone with both must resolve "
            "identically on both sides) drifted between python_exe.py and "
            "python_resolve.rs",
        )

    def test_interpreter_names_match_in_order(self):
        src = _rust_source()
        # The ACTUAL probed list on both sides, compared directly — not a union
        # (R6/9). Both sides probe all three names on every OS: the Rust mirror
        # is one cross-OS binary, and a Python side that skipped `bin/python*`
        # on Windows would decide differently on an MSYS/Git-Bash venv while a
        # union comparison reported agreement.
        expected = list(px.VENV_INTERPRETER_NAMES)
        self.assertEqual(
            expected,
            list(px.POSIX_INTERPRETER_NAMES) + list(px.WINDOWS_INTERPRETER_NAMES),
            "VENV_INTERPRETER_NAMES must stay the concatenation of the two "
            "documented groups",
        )
        # There are TWO such lists in the Rust source (the `$VCT_VENV` rung and
        # the `venv_in` helper); extract every one and require them all to
        # agree with Python — including with each other, which is the
        # within-Rust half of the same drift risk.
        found = []
        idx = 0
        while True:
            try:
                idx = src.index("for candidate in ", idx)
            except ValueError:
                break
            block = _block_after(src[idx:], "for candidate in ")
            found.append([
                _join_chain(line) for line in block.splitlines() if ".join(" in line
            ])
            idx += len("for candidate in ")
        self.assertEqual(
            len(found), 2,
            "expected exactly 2 interpreter-candidate lists in python_resolve.rs "
            f"(the $VCT_VENV rung + venv_in); found {len(found)} — the extractor "
            "is stale, and a parity test that extracts nothing passes forever",
        )
        for names in found:
            self.assertEqual(
                names, expected,
                "the interpreter file names (and their order) drifted between "
                "python_exe.py and python_resolve.rs",
            )

    def test_the_probed_list_is_os_independent_on_both_sides(self):
        """R6/9: there is no per-OS branch left to diverge.

        Python's `interpreter_names()` takes no `os_name` and returns the same
        ordered list everywhere — matching the Rust mirror, which has no
        `cfg!(windows)` in its candidate lists either. The Windows layout is
        reachable from a POSIX runner (and vice versa) simply by being in the
        list, which is also what makes the two sides comparable at all.
        """
        self.assertEqual(px.interpreter_names(), px.VENV_INTERPRETER_NAMES)
        self.assertIn("bin/python", px.VENV_INTERPRETER_NAMES)
        self.assertIn("Scripts/python.exe", px.VENV_INTERPRETER_NAMES)
        src = _rust_source()
        for header in ("for candidate in ", "for layout in "):
            block = _block_after(src, header)
            self.assertNotIn(
                "cfg!(", block,
                "the Rust candidate lists must stay OS-independent, or the "
                "per-OS comparison above stops being the whole story",
            )

    def test_no_ladder_ends_in_a_bare_interpreter_name(self):
        """v0.2.94 review item 2c: the asymmetry is GONE, and that is the pin.

        Rust's last rung used to be a bare `python3`. It made every caller's
        `ok_or_else(...)` / `is_none()` guard unreachable while handing back a
        name that on a PEP-668 machine cannot `import weaviate` — the
        2026-09-09 field shape one layer up. All four ladders now END, and the
        caller decides: Python raises `PythonExeUnresolved`, Rust returns
        `None`, both shells refuse with a message naming every probed tier.

        Mutation check: restore `Some(PathBuf::from("python3"))` as the Rust
        tail and this fails.
        """
        src = _rust_source()
        tail = src[src.index("pub fn resolve_python_for_vco_lib()"):]
        body = tail[: tail.index("\n}\n")]
        self.assertNotIn(
            'PathBuf::from("python3")', body,
            "the Rust ladder must not invent a bare PATH interpreter",
        )
        self.assertNotIn(
            'PathBuf::from("python.exe")', body,
            "the Rust ladder must not invent a bare PATH interpreter",
        )
        self.assertTrue(
            body.rstrip().endswith("None"),
            "the Rust ladder must END with None when no tier qualifies; its "
            f"last line is {body.rstrip().splitlines()[-1]!r}",
        )
        self.assertTrue(
            issubclass(px.PythonExeUnresolved, Exception),
            "the Python side must FAIL LOUDLY rather than hand back a name",
        )
        # The shells: no BARE `python` / `python3` token anywhere. A path
        # ending in one (`.venv/bin/python3`) is a resolution; a quoted bare
        # name is a PATH fallback, which is what both wrappers used to do
        # before v0.2.94 (`exec python "$SCRIPT_DIR/..."`).
        bare = re.compile(r"""(?<![/\\])['"]python3?(\.exe)?['"]""")
        for path, label in ((_LADDER_SH, "sh"), (_LADDER_PS1, "ps1")):
            body = path.read_text(encoding="utf-8-sig")
            hits = bare.findall(body)
            self.assertFalse(
                hits,
                f"the {label} ladder names a bare interpreter ({hits}) — every "
                f"ladder must END rather than fall back to $PATH",
            )


class FourWayLadderParity(unittest.TestCase):
    """The SAME data, extracted from all four ladders (review item 2b).

    Extraction is deliberately shape-specific per source: a regex loose enough
    to match any of them would match nothing meaningful in all of them, and a
    parity test that extracts nothing passes forever. Every extractor therefore
    asserts it found something before comparing.
    """

    def _sh(self) -> str:
        return _LADDER_SH.read_text(encoding="utf-8")

    def _ps1(self) -> str:
        return _LADDER_PS1.read_text(encoding="utf-8-sig")

    def test_the_shell_ladders_exist_and_declare_the_pin(self):
        for path in (_LADDER_SH, _LADDER_PS1):
            self.assertTrue(path.is_file(), f"{path} is missing")
        for body, label in ((self._sh(), "sh"), (self._ps1(), "ps1")):
            self.assertIn(
                "vco_lib/python_exe.py", body,
                f"the {label} ladder must name the ladder it is pinned to",
            )

    def test_env_var_names_match_across_all_four(self):
        names = (px.VENV_ENV_VAR,) + tuple(px.INSTALL_ROOT_ENV_VARS)
        self.assertEqual(
            names, ("VCT_VENV", "VCT_INSTALL_ROOT", "VCT_ORCHESTRATOR_ROOT"),
            "the pinned env-var set changed — update every ladder, not just this",
        )
        rust = _rust_source()
        sh, ps1 = self._sh(), self._ps1()
        for var in names:
            self.assertIn(f'"{var}"', rust, f"Rust ladder ignores ${var}")
            self.assertIn(var, sh, f"sh ladder ignores ${var}")
            self.assertIn(var, ps1, f"ps1 ladder ignores ${var}")

    def test_interpreter_names_and_order_match_across_all_four(self):
        expected = list(px.VENV_INTERPRETER_NAMES)

        # bash: the ordered `if [ -x "$c/<name>" ]` chain in
        # `_vct_ladder_interp_for_candidate`.
        sh = self._sh()
        fn = sh[sh.index("_vct_ladder_interp_for_candidate()"):]
        fn = fn[: fn.index("\n}\n")]
        sh_names = re.findall(r'\[ -x "\$c/([^"]+)" \]', fn)
        self.assertTrue(sh_names, "extracted no interpreter names from the sh ladder")
        self.assertEqual(
            sh_names, expected,
            "the sh ladder's interpreter names (or their order) drifted from "
            "python_exe.py",
        )

        # PowerShell: `Get-VctLadderVenvPythonCandidates` is layout-major, so
        # the names repeat per layout — compare the per-layout slice.
        ps1 = self._ps1()
        block = ps1[ps1.index("function Get-VctLadderVenvPythonCandidates"):]
        block = block[: block.index("\n}\n")]
        joined = re.findall(r'Join-Path \$Root "([^"]+)"', block)
        self.assertTrue(joined, "extracted no candidates from the ps1 ladder")
        ps1_names = [
            p.replace("\\", "/").split("/", 1)[1]
            for p in joined
            if p.replace("\\", "/").startswith(".venv/")
        ]
        self.assertEqual(
            ps1_names, expected,
            "the ps1 ladder's interpreter names (or their order) drifted from "
            "python_exe.py",
        )

    def test_venv_layouts_and_order_match_across_all_four(self):
        expected = list(px.VENV_LAYOUTS)

        sh = self._sh()
        fn = sh[sh.index("vct_venv_ladder_resolve()"):]
        fn = fn[: fn.index("\n}\n")]
        sh_layouts = re.findall(r'"\$\{VCT_INSTALL_ROOT:-\}/([^"]+)"', fn)
        self.assertTrue(sh_layouts, "extracted no layouts from the sh ladder")
        self.assertEqual(
            sh_layouts, expected,
            "the sh ladder's venv layouts (or their order) drifted",
        )

        ps1 = self._ps1()
        block = ps1[ps1.index("function Get-VctLadderVenvPythonCandidates"):]
        block = block[: block.index("\n}\n")]
        joined = [
            p.replace("\\", "/")
            for p in re.findall(r'Join-Path \$Root "([^"]+)"', block)
        ]
        self.assertTrue(joined, "extracted no candidates from the ps1 ladder")
        seen: list = []
        for cand in joined:
            layout = cand.rsplit("/", 2)[0] if cand.count("/") > 1 else cand
            # `<layout>/<name-with-one-slash>` → strip the trailing 2 segments.
            layout = "/".join(cand.split("/")[:-2])
            if layout not in seen:
                seen.append(layout)
        self.assertEqual(
            seen, expected,
            "the ps1 ladder's venv layouts (or their order) drifted",
        )


class BootstrapCandidateParity(unittest.TestCase):
    """v0.2.112: the bootstrap candidate order, Python against Rust.

    Two needs, two answers, one file each side. The ladder above answers
    "which interpreter can import ``vco_lib``"; the bootstrap table answers
    "which REAL system Python can run a stdlib-only child". On a fresh
    Windows 11 the bare ``python`` / ``python3`` on PATH are Microsoft Store
    stubs, which is why the Rust side PROBES every candidate instead of
    trusting a name — and why ``py`` is asked for Python 3 (bare ``py`` starts
    the machine's DEFAULT Python).
    """

    def _rust_table(self, name: str) -> list[tuple[str, tuple[str, ...]]]:
        """``(program, leading_args)`` per entry of the Rust ``const`` table."""
        src = _rust_source()
        m = re.search(
            rf"pub const {name}: &\[BootstrapCandidate\] = &\[(.*?)\n\];",
            src,
            re.S,
        )
        assert m is not None, f"python_resolve.rs no longer declares {name}"
        entries = [
            (program, tuple(re.findall(r'"([^"]*)"', args)))
            for program, args in re.findall(
                r'candidate\("([^"]+)", &\[([^\]]*)\]\)', m.group(1)
            )
        ]
        self.assertTrue(
            entries, f"extracted no entries from {name} — a parity test that "
            "extracts nothing passes forever",
        )
        return entries

    def test_windows_bootstrap_candidates_match_in_order(self):
        # The shape that matters, said in words: `py` FIRST and pinned to 3.
        self.assertEqual(px.WINDOWS_BOOTSTRAP_CANDIDATES[0], ("py", ("-3",)))
        self.assertEqual(
            self._rust_table("BOOTSTRAP_CANDIDATES_WINDOWS"),
            list(px.WINDOWS_BOOTSTRAP_CANDIDATES),
            "the Windows bootstrap candidate order (or its leading args) "
            "drifted between python_exe.py and python_resolve.rs",
        )

    def test_posix_bootstrap_candidates_match_in_order(self):
        self.assertEqual(
            self._rust_table("BOOTSTRAP_CANDIDATES_POSIX"),
            list(px.POSIX_BOOTSTRAP_CANDIDATES),
            "the POSIX bootstrap candidate order drifted between "
            "python_exe.py and python_resolve.rs",
        )

    def test_the_floor_and_the_file_names_match(self):
        src = _rust_source()
        m = re.search(
            r"pub const BOOTSTRAP_MIN_VERSION: \(u32, u32\) = \((\d+), (\d+)\);",
            src,
        )
        assert m is not None, "python_resolve.rs no longer declares BOOTSTRAP_MIN_VERSION"
        self.assertEqual(
            (int(m.group(1)), int(m.group(2))), px.BOOTSTRAP_MIN_VERSION,
            "the lowest version a bootstrap interpreter may report drifted",
        )
        m = re.search(r"pub const BOOTSTRAP_FILE_SUFFIXES: &\[&str\] = &\[([^\]]*)\];", src)
        assert m is not None, "python_resolve.rs no longer declares BOOTSTRAP_FILE_SUFFIXES"
        self.assertEqual(tuple(re.findall(r'"([^"]*)"', m.group(1))), px.BOOTSTRAP_FILE_SUFFIXES)

    def test_the_probe_is_written_once(self):
        """One probe for every candidate: a second inline copy would be a
        second place for the Store-stub rule to be forgotten."""
        src = _rust_source()
        self.assertEqual(src.count("pub const BOOTSTRAP_PROBE: &str"), 1)
        probe = re.search(r'pub const BOOTSTRAP_PROBE: &str = "([^"]+)";', src)
        assert probe is not None, "python_resolve.rs no longer declares BOOTSTRAP_PROBE"
        self.assertIn("sys.version_info", probe.group(1), "the probe reports the version")
        self.assertIn("sys.executable", probe.group(1), "the probe names the interpreter it is")


# ── The spawn guard: product Rust never NAMES a bare interpreter ──────────

#: Every Rust product tree of the workspace. Spelled out directory by
#: directory on purpose: the glob ``launcher/src-tauri/*/src`` handed to
#: ``git`` as a pathspec matches NOTHING (git's ``*`` needs ``:(glob)``
#: there), which is how an earlier survey of these literals missed three of
#: the four crates.
PRODUCT_ROOTS = (
    "launcher/src-tauri/src",
    "launcher/src-tauri/vct-launcher-core/src",
    "launcher/src-tauri/vct-hub/src",
    "launcher/src-tauri/vct-updater/src",
)

#: The ONE home allowed to hold the bare names: it is what turns a name into
#: a probed, absolute interpreter.
ONE_HOME = "launcher/src-tauri/vct-launcher-core/src/python_resolve.rs"

_BARE_INTERPRETER = re.compile(r'"(python3?|python\.exe|py)"')
_PATH_COMPONENT = re.compile(r'\.join\(\s*"(?:python3?|python\.exe)"\s*\)')


def _names_a_bare_interpreter(code_line: str) -> bool:
    """Does one line of comment-stripped Rust NAME a bare interpreter?

    A path COMPONENT (``.join("python")``, ``("Scripts", "python.exe")`` is
    pinned instead, see below) is not a program: nothing resolves it on
    PATH. Everything else is — that is the default, and it is deny.
    """
    if not _BARE_INTERPRETER.search(code_line):
        return False
    return _PATH_COMPONENT.search(code_line) is None


@functools.lru_cache(maxsize=1)
def _product_rust_lines() -> tuple[tuple[str, int, str], ...]:
    """``(relative path, line number, code)`` for every line of PRODUCT Rust
    under :data:`PRODUCT_ROOTS` — ``#[cfg(test)]`` items blanked, comments
    stripped, the one home and test-only ``#[path]`` files left out.

    One pass, cached: the guard's tests each ask it a different question of
    the same text, and the scan is the slow part.
    """
    files = sorted(
        path for root in PRODUCT_ROOTS for path in (REPO_ROOT / root).rglob("*.rs")
    )
    assert files, "the guard scanned no file: PRODUCT_ROOTS moved"
    test_only: set[Path] = set()
    for path in files:
        source = path.read_text(encoding="utf-8")
        lines = source.splitlines()
        for first, last in cfg_test_spans(source):
            # A gated item that pulls a whole file in (`#[cfg(test)]`
            # `#[path = "x.rs"] mod tests;`): that file is test-only too.
            for line in lines[first - 1 : last]:
                m = re.search(r'#\[path\s*=\s*"([^"]+)"\]', line)
                if m:
                    test_only.add((path.parent / m.group(1)).resolve())
    out: list[tuple[str, int, str]] = []
    for path in files:
        if path.resolve() in test_only:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel == ONE_HOME:
            continue
        code = production_source(path.read_text(encoding="utf-8"), strip_comments=True)
        out.extend(
            (rel, number, line) for number, line in enumerate(code.split("\n"), 1)
        )
    return tuple(out)


class BareInterpreterSpawnGuard(unittest.TestCase):
    """v0.2.112: no product Rust site names a bare ``python`` / ``python3`` /
    ``python.exe`` / ``py`` to spawn — the rule, made permanent.

    Why a guard and not just the fix: the defect class is a habit ("fall back
    to python3 on PATH") that was re-learned at each new call-site — the
    2026-09-09 field defect (a bundle update whose detached children all died
    on ``No module named 'vco_lib'``) and the Windows one this closes (the
    bare name is the Microsoft Store stub, which prints the Store text and
    exits 9009) are the same line written in two files, a year apart.

    What is scanned: production code only. Every ``#[cfg(test)]`` item is
    blanked by the shared ``production_source`` helper, a test-only file that
    a gated parent pulls in through ``#[path = ...]`` is skipped whole, and
    comments are stripped (a doc-comment saying ``python3`` is not a spawn).

    What is still allowed, and only while pinned here by its exact text:
    the bare names that are NOT programs to spawn — a language tag, a
    process-name classifier, a path-component tuple — and the DORMANT updater
    engine (``vct-updater/src/engine.rs``, which ``main()`` never dispatches
    to; ``tests/test_v02102_rust_source_scan_gates.py`` pins that). Edit one
    of those lines and this gate asks you to look again.
    """

    #: ``(relative path, exact comment-stripped line)`` of every non-spawn
    #: use. Content-pinned: the line must still be there, exactly once.
    PINNED_NON_SPAWN_USES = {
        # a language tag in the code-graph's language list, not a program
        ("launcher/src-tauri/src/commands/codegraph.rs", '"py",'),
        # process-name classification of an already-running child
        ("launcher/src-tauri/src/commands/update_gate.rs", '.strip_prefix("python")'),
        ("launcher/src-tauri/src/commands/update_gate.rs", '"py" => Runtime::Python,'),
        # venv path-component tuples (directory, interpreter file name)
        ("launcher/src-tauri/src/mcp_registration.rs", '("Scripts", "python.exe")'),
        ("launcher/src-tauri/src/mcp_registration.rs", '("bin", "python")'),
        # the argv ``podman exec`` runs INSIDE the module's container: never
        # a host spawn
        ("launcher/src-tauri/vct-hub/src/module_supervisor.rs", '("python3", vec!["-c", py_expr.as_str()]),'),
        # the `~/.claude.json` entry and the manifest that `for_tests` (debug
        # and test builds only) writes into a test home: JSON data, no spawn
        ("launcher/src-tauri/vct-launcher-core/src/registered_modules.rs",
         '"type": "stdio", "command": "python", "args": [server.to_string_lossy()],'),
        ("launcher/src-tauri/vct-launcher-core/src/registered_modules.rs",
         '"runtime": { "type": "mcp_stdio", "command": "python" },'),
        # DORMANT updater engine (see the class doc): ``vct-updater`` does
        # not depend on the launcher core and must stay a small, static binary
        ("launcher/src-tauri/vct-updater/src/engine.rs", '"python".to_string()'),
        ("launcher/src-tauri/vct-updater/src/engine.rs", '"python3".to_string()'),
    }

    def _scan(self) -> list[tuple[str, int, str]]:
        """Every ``(path, line, code)`` in product Rust that names a bare
        interpreter — the pinned ones included."""
        return [
            (rel, number, line.strip())
            for rel, number, line in _product_rust_lines()
            if _names_a_bare_interpreter(line)
        ]

    def test_product_code_never_names_a_bare_interpreter(self):
        unpinned = sorted(
            key for key in self._keys() if key not in self.PINNED_NON_SPAWN_USES
        )
        self.assertEqual(
            unpinned, [],
            "product Rust names a bare interpreter outside "
            f"{ONE_HOME}. A vco_lib child asks "
            "python_resolve::resolve_python_for_vco_lib() and refuses on None; "
            "a stdlib-only child (install.py) asks bootstrap_python(). If the "
            "line is not a spawn at all, pin its exact text in "
            "PINNED_NON_SPAWN_USES with the reason. Hits: "
            + "; ".join(f"{rel}:{text!r}" for rel, text in unpinned),
        )

    def test_every_pinned_non_spawn_use_is_still_there_exactly_once(self):
        """The pins are a ratchet, not an allow-list in perpetuity."""
        self.assertEqual(
            dict(collections.Counter(self._keys())),
            {key: 1 for key in self.PINNED_NON_SPAWN_USES},
            "a pinned non-spawn use changed, moved or was joined by a second "
            "occurrence — re-review it against the rule before re-pinning",
        )

    def _keys(self) -> list[tuple[str, str]]:
        return [(rel, text) for rel, _number, text in self._scan()]

    def test_the_scanner_reads_code_not_comments_or_test_items(self):
        spawn = 'fn f() { std::process::Command::new("python3"); }'
        for label, source, expected in (
            ("a product spawn", f"{spawn}\n", True),
            (
                "the same spawn in a #[cfg(test)] item",
                f"#[cfg(test)]\nmod tests {{\n    {spawn}\n}}\n",
                False,
            ),
            (
                "production code AFTER a gated helper mid-file",
                "#[cfg(test)]\nuse std::process::Command;\n"
                "#[cfg(test)]\nfn helper() {}\n"
                'fn real() { let _ = "python3"; }\n',
                True,
            ),
            ("a comment that merely says python3", '// run "python3" here\nfn g() {}\n', False),
            (
                "a path component, not a program",
                'let p = root.join(".venv").join("bin").join("python");\n',
                False,
            ),
        ):
            with self.subTest(label):
                code = production_source(source, strip_comments=True)
                found = [
                    line for line in code.split("\n") if _names_a_bare_interpreter(line)
                ]
                self.assertEqual(bool(found), expected, code)

    def test_the_one_home_is_the_only_product_file_with_a_version_probe(self):
        """THE probe is written once. A second inline ``sys.version_info``
        probe in product Rust would be a second place to forget that a
        Microsoft Store stub must be rejected."""
        others = sorted({
            rel
            for rel, _number, line in _product_rust_lines()
            if "sys.version_info" in line
        } - {ONE_HOME})
        self.assertEqual(others, [], "a second inline version probe exists")

if __name__ == "__main__":
    unittest.main()
