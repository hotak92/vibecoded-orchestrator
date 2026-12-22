# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The launcher crate's unit tests must be able to start on Windows.

``tauri-build`` embeds the application manifest (the one that binds
Common-Controls 6) through a resource it links with
``cargo:rustc-link-arg-bins``. That reaches the release binary and no other
target, so on Windows the library's unit-test executable was built without a
manifest, loaded Common-Controls 5.82 and exited ``0xC0000139`` before running
its first test (``TaskDialogIndirect`` does not exist there).

Three things hold the fix, and each is pinned here as text so the assertions
also hold on machines that cannot build the Windows target:

- the manifest file carries the Common-Controls 6.0.0.0 dependency;
- ``build.rs`` has ONE home for that manifest and hands it to both consumers:
  ``tauri_build`` (the release binary) and the resource compiled for the test
  executables;
- the library's unit-test harness asks for that resource on its own link line,
  and nothing else does.

The last point is why the harness declares the resource from a
``cfg(all(test, windows))`` ``extern`` block rather than the build script
printing ``cargo:rustc-link-lib``: a build-script directive reaches every
target that links the library, the release binary included, which already
carries the manifest.
"""
from __future__ import annotations

import re
import tomllib
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = REPO_ROOT / "launcher" / "src-tauri"
MANIFEST = LAUNCHER / "windows-app-manifest.xml"
BUILD_RS = LAUNCHER / "build.rs"
LIB_RS = LAUNCHER / "src" / "lib.rs"
MAIN_RS = LAUNCHER / "src" / "main.rs"
CARGO_TOML = LAUNCHER / "Cargo.toml"
CARGO_LOCK = LAUNCHER / "Cargo.lock"

MANIFEST_INCLUDE = re.compile(r'include_str!\("([^"]+)"\)')
TAURI_MANIFEST = re.compile(r"\.app_manifest\(([A-Z_]+)\)")
TEST_RESOURCE_STEM = re.compile(r'const TEST_MANIFEST_RC: &str = "([A-Za-z0-9_]+)\.rc";')
HARNESS_LINK = re.compile(
    r'#\[cfg\(all\(test, windows\)\)\]\s*'
    r'#\[link\(name = "([A-Za-z0-9_]+)", kind = "static"\)\]\s*'
    r'extern "C" \{\}'
)


def _launcher_dependency_lines(section: str, name: str) -> list[str]:
    """The version requirement ``name`` carries under ``[section]`` of the launcher's Cargo.toml."""
    lines: list[str] = []
    current = ""
    for line in CARGO_TOML.read_text(encoding="utf-8").splitlines():
        if line.startswith("["):
            current = line.strip()
        elif current == section and re.match(rf"{re.escape(name)}\s*=", line):
            lines.append(line)
    return lines


class LauncherTestManifestTests(unittest.TestCase):
    def test_the_manifest_binds_common_controls_6(self) -> None:
        root = ET.fromstring(MANIFEST.read_text(encoding="utf-8"))
        namespace = {"asm": root.tag.split("}")[0].strip("{")}
        identities = [
            (identity.get("name"), identity.get("version"))
            for identity in root.findall(
                "./asm:dependency/asm:dependentAssembly/asm:assemblyIdentity", namespace
            )
        ]
        self.assertIn(
            ("Microsoft.Windows.Common-Controls", "6.0.0.0"),
            identities,
            "the application manifest no longer depends on Common-Controls 6",
        )

    def test_build_rs_hands_the_same_manifest_to_tauri_build_and_the_test_resource(self) -> None:
        build_rs = BUILD_RS.read_text(encoding="utf-8")

        # ONE home: the manifest text is read from exactly one file.
        included = MANIFEST_INCLUDE.findall(build_rs)
        self.assertEqual(len(included), 1, f"build.rs must include exactly one manifest: {included}")
        self.assertEqual(
            MANIFEST,
            (LAUNCHER / included[0]).resolve(),
            "build.rs does not read the pinned manifest file",
        )

        # Consumer 1 — the release binary, through tauri_build.
        passed = TAURI_MANIFEST.findall(build_rs)
        self.assertEqual(len(passed), 1, "build.rs must pass the manifest to tauri_build exactly once")
        self.assertRegex(
            build_rs,
            rf"const {passed[0]}: &str = include_str!\(\"{re.escape(included[0])}\"\);",
            "tauri_build does not receive the manifest read from the pinned file",
        )

        # Consumer 2 — the test executables, through the resource embed-resource compiles.
        stems = TEST_RESOURCE_STEM.findall(build_rs)
        self.assertEqual(len(stems), 1, "build.rs must compile exactly one test-manifest resource")
        self.assertRegex(
            build_rs,
            r"out_dir\.join\(TEST_MANIFEST_RC\)",
            "the test-manifest resource is not written next to the compiled resource",
        )
        self.assertRegex(
            build_rs,
            r"fs::write\(&manifest, " + passed[0] + r"\)",
            "the test-manifest resource is not built from the manifest tauri_build receives",
        )
        self.assertIn("embed_resource::compile_for_tests(", build_rs)
        self.assertIn('"cargo:rustc-link-search=native={}", out_dir.display()', build_rs)

        # Non-Windows hosts compile nothing of this.
        self.assertRegex(build_rs, r'== Ok\("windows"\)')

    def test_only_the_unit_test_harness_asks_for_the_test_resource(self) -> None:
        build_rs = BUILD_RS.read_text(encoding="utf-8")
        lib_rs = LIB_RS.read_text(encoding="utf-8")

        # The harness reaches the compiled resource by the .rc stem: embed-resource 3.0.6 names it
        # `<stem>.lib` (MSVC) / `lib<stem>.a` (GNU) and a `static` link resolves exactly those.
        stem = TEST_RESOURCE_STEM.findall(build_rs)
        linked = HARNESS_LINK.findall(lib_rs)
        self.assertEqual(len(linked), 1, "src/lib.rs must declare the test-manifest resource exactly once")
        self.assertEqual(stem, linked, "src/lib.rs links a resource build.rs does not compile")

        # No directive the build script prints itself: every one of them reaches the release binary
        # too. (The resource compiler prints `cargo:rustc-link-arg-tests`, which skips binaries.)
        for forbidden in ('"cargo:rustc-link-lib', '"cargo:rustc-link-arg='):
            self.assertNotIn(forbidden, build_rs)

    def test_the_test_resource_toolchain_is_pinned_to_the_locked_version(self) -> None:
        requirements = _launcher_dependency_lines("[build-dependencies]", "embed-resource")
        self.assertEqual(len(requirements), 1, "embed-resource must be a direct build-dependency")

        locked = {}
        for block in tomllib.loads(CARGO_LOCK.read_text(encoding="utf-8"))["package"]:
            if block["name"] == "embed-resource":
                locked[block["version"]] = block.get("source", "path")
        self.assertEqual(len(locked), 1, f"Cargo.lock must resolve one embed-resource: {sorted(locked)}")
        self.assertIn(
            f'"={next(iter(locked))}"',
            requirements[0],
            "the direct build-dependency must pin the version Cargo.lock already resolves",
        )

    def test_the_binary_target_has_no_unit_tests(self) -> None:
        # A binary built as a test harness receives BOTH tauri-build's resource (link-arg-bins) and
        # the test-manifest resource (link-arg-tests): two manifests in one executable. Unit tests
        # belong to the library, whose harness asks for the resource itself.
        main_rs = MAIN_RS.read_text(encoding="utf-8")
        self.assertNotIn("#[test]", main_rs)
        self.assertNotIn("#[cfg(test)]", main_rs)


if __name__ == "__main__":
    unittest.main()
