# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Host token, file permissions, the OAuth reader, and path/port resolution.

The permission tests are the tri-OS ones. ``chmod 0600`` has no Windows
equivalent, so the gateway applies an owner-only ACL there instead — and the
rule is that a permission call which cannot be applied FAILS LOUDLY rather
than silently leaving a token file readable by every other local user. Each
permission assertion therefore has a POSIX arm and a Windows arm, and each is
skipped on the other OS with a reason NAMING the gap, so the tri-OS CI leg is
where the missing half runs rather than the gap being invisible.

The OAuth reader tests cover the states a real machine produces: never logged
in, logged in, lapsed, file rewritten by a refresh, and file present but not
parseable. "File absent" must be an actionable 401, never a crash — the
credentials file is harness-owned and this package only ever reads it.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.common.env import EnvIsolationMixin

from model_router import auth, config, fileperms

POSIX_ONLY = "POSIX mode bits do not exist on Windows; the Windows arm of this rule is test_host_token_acl_is_owner_only, which runs on the Windows CI leg"
WINDOWS_ONLY = "Windows ACLs cannot be inspected on POSIX; the POSIX arm of this rule is test_host_token_permissions_are_owner_only, which runs on the Linux and macOS CI legs"

FAKE_OAUTH = "wp9-oauth-synthetic-not-a-real-token"


class _TmpCase(EnvIsolationMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp9-auth-")
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)


class HostTokenTests(_TmpCase):
    def test_a_token_is_generated_on_first_use(self) -> None:
        path = self.dir / "model-gateway.token"
        token = auth.ensure_host_token(path)
        self.assertEqual(len(token), 64)
        self.assertTrue(path.is_file())

    def test_the_token_is_stable_across_calls(self) -> None:
        path = self.dir / "model-gateway.token"
        self.assertEqual(auth.ensure_host_token(path), auth.ensure_host_token(path))

    def test_the_parent_directory_is_created(self) -> None:
        path = self.dir / "nested" / "deeper" / "model-gateway.token"
        auth.ensure_host_token(path)
        self.assertTrue(path.is_file())

    @unittest.skipIf(sys.platform == "win32", POSIX_ONLY)
    def test_host_token_permissions_are_owner_only(self) -> None:
        path = self.dir / "model-gateway.token"
        auth.ensure_host_token(path)
        mode = stat.S_IMODE(path.stat().st_mode)
        self.assertEqual(mode, 0o600, oct(mode))

    @unittest.skipUnless(sys.platform == "win32", WINDOWS_ONLY)
    def test_host_token_acl_is_owner_only(self) -> None:  # pragma: no cover
        path = self.dir / "model-gateway.token"
        auth.ensure_host_token(path)
        self.assertEqual(fileperms.owner_only_state(path), "owner_only")

    @unittest.skipIf(sys.platform == "win32", POSIX_ONLY)
    def test_a_loosened_existing_token_file_is_re_tightened(self) -> None:
        """An editor or a restore can widen it after the fact."""
        path = self.dir / "model-gateway.token"
        auth.ensure_host_token(path)
        os.chmod(path, 0o644)
        auth.ensure_host_token(path)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_the_token_is_not_returned_when_it_cannot_be_secured(self) -> None:
        """Serving with a world-readable token would hand any local user the
        ability to proxy under this user's login and paid subscription."""
        path = self.dir / "model-gateway.token"
        original = auth.restrict_to_owner

        def refuse(_path):
            raise fileperms.PermissionHardeningError("simulated ACL failure")

        auth.restrict_to_owner = refuse  # type: ignore[assignment]
        self.addCleanup(setattr, auth, "restrict_to_owner", original)
        with self.assertRaises(fileperms.PermissionHardeningError):
            auth.ensure_host_token(path)
        self.assertFalse(path.exists(), "an unsecurable token file was left behind")

    def test_read_host_token_of_a_missing_file_is_empty_not_an_error(self) -> None:
        self.assertEqual(auth.read_host_token(self.dir / "absent"), "")

    def test_trailing_whitespace_is_tolerated(self) -> None:
        path = self.dir / "t"
        path.write_text("abc123\n", encoding="utf-8")
        self.assertEqual(auth.read_host_token(path), "abc123")


class TokenComparisonTests(unittest.TestCase):
    def test_matching_tokens_compare_equal(self) -> None:
        self.assertTrue(auth.token_matches("abc", "abc"))

    def test_mismatched_tokens_do_not(self) -> None:
        self.assertFalse(auth.token_matches("abc", "abd"))
        self.assertFalse(auth.token_matches("ab", "abc"))

    def test_an_empty_expected_token_never_matches(self) -> None:
        """Otherwise a gateway that failed to load its token would accept
        an empty Authorization header from anyone."""
        self.assertFalse(auth.token_matches("", ""))
        self.assertFalse(auth.token_matches("anything", ""))

    def test_comparison_is_constant_time(self) -> None:
        import ast

        source = Path(auth.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        function = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "token_matches"
        )
        calls = [
            node.func.attr for node in ast.walk(function)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        ]
        self.assertIn("compare_digest", calls)


class OAuthReaderTests(_TmpCase):
    def _write(self, token, *, expires_in_ms=3_600_000, raw=None) -> Path:
        path = self.dir / ".credentials.json"
        if raw is not None:
            path.write_text(raw, encoding="utf-8")
            return path
        section = {}
        if token is not None:
            section["accessToken"] = token
        section["expiresAt"] = int(time.time() * 1000) + expires_in_ms
        path.write_text(json.dumps({"claudeAiOauth": section}), encoding="utf-8")
        return path

    def test_a_valid_login_reads_as_present(self) -> None:
        state = auth.OAuthReader(self._write(FAKE_OAUTH)).read()
        self.assertEqual(state.state, "present")
        self.assertEqual(state.token, FAKE_OAUTH)
        self.assertIsNone(state.problem)
        self.assertTrue(state.present)

    def test_a_missing_file_is_absent_with_an_actionable_message(self) -> None:
        state = auth.OAuthReader(self.dir / "nope.json").read()
        self.assertEqual(state.state, "absent")
        self.assertIsNone(state.token)
        self.assertIn("does not exist", state.problem or "")
        self.assertIn("`claude`", state.problem or "")

    def test_an_empty_token_is_absent_not_present(self) -> None:
        state = auth.OAuthReader(self._write(None)).read()
        self.assertEqual(state.state, "absent")
        self.assertIn("no access token", state.problem or "")

    def test_an_expired_token_says_expired(self) -> None:
        state = auth.OAuthReader(self._write(FAKE_OAUTH, expires_in_ms=-1)).read()
        self.assertEqual(state.state, "expired")
        self.assertIn("expired", state.problem or "")
        self.assertIsNone(state.token)

    def test_unparseable_json_is_reported_not_raised(self) -> None:
        state = auth.OAuthReader(self._write(None, raw="{not json")).read()
        self.assertEqual(state.state, "unreadable")
        self.assertIn("readable JSON", state.problem or "")

    def test_a_missing_expiry_is_treated_as_no_expiry(self) -> None:
        path = self.dir / ".credentials.json"
        path.write_text(
            json.dumps({"claudeAiOauth": {"accessToken": FAKE_OAUTH}}),
            encoding="utf-8",
        )
        self.assertEqual(auth.OAuthReader(path).read().state, "present")

    def test_a_non_numeric_expiry_does_not_crash(self) -> None:
        path = self.dir / ".credentials.json"
        path.write_text(
            json.dumps({"claudeAiOauth": {"accessToken": FAKE_OAUTH, "expiresAt": "soon"}}),
            encoding="utf-8",
        )
        self.assertEqual(auth.OAuthReader(path).read().state, "present")

    def test_no_token_material_appears_in_any_problem_message(self) -> None:
        for path in (
            self._write(FAKE_OAUTH, expires_in_ms=-1),
            self._write(None),
        ):
            state = auth.OAuthReader(path).read()
            self.assertNotIn(FAKE_OAUTH, state.problem or "")

    def test_expiry_is_re_evaluated_without_the_file_changing(self) -> None:
        """A cached parse must not freeze the verdict: a token can lapse while
        the file sits untouched."""
        path = self._write(FAKE_OAUTH, expires_in_ms=1000)
        reader = auth.OAuthReader(path)
        self.assertEqual(reader.read().state, "present")
        future = int(time.time() * 1000) + 10_000
        self.assertEqual(reader.read(now_ms=future).state, "expired")

    def test_a_refreshed_file_is_picked_up(self) -> None:
        path = self._write(None)
        reader = auth.OAuthReader(path)
        self.assertEqual(reader.read().state, "absent")
        self._write("refreshed-synthetic")
        os.utime(path, (2_000_000, 2_000_000))
        self.assertEqual(reader.read().state, "present")

    def test_a_deleted_file_invalidates_the_cache(self) -> None:
        path = self._write(FAKE_OAUTH)
        reader = auth.OAuthReader(path)
        self.assertEqual(reader.read().state, "present")
        path.unlink()
        self.assertEqual(reader.read().state, "absent")

    def test_the_reader_never_writes_to_the_credentials_file(self) -> None:
        """The file is harness-owned: the Claude CLI writes and refreshes it."""
        path = self._write(FAKE_OAUTH)
        before = path.stat().st_mtime_ns, path.read_bytes()
        auth.OAuthReader(path).read()
        self.assertEqual((path.stat().st_mtime_ns, path.read_bytes()), before)


class FilePermissionTests(_TmpCase):
    @unittest.skipIf(sys.platform == "win32", POSIX_ONLY)
    def test_files_become_0600_and_directories_0700(self) -> None:
        target = self.dir / "f"
        target.write_text("x", encoding="utf-8")
        fileperms.restrict_to_owner(target)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        sub = self.dir / "d"
        sub.mkdir()
        fileperms.restrict_to_owner(sub)
        self.assertEqual(stat.S_IMODE(sub.stat().st_mode), 0o700)

    def test_a_missing_path_raises_rather_than_no_ops(self) -> None:
        with self.assertRaises(fileperms.PermissionHardeningError):
            fileperms.restrict_to_owner(self.dir / "absent")

    @unittest.skipIf(sys.platform == "win32", POSIX_ONLY)
    def test_the_probe_is_a_tri_state(self) -> None:
        target = self.dir / "f"
        target.write_text("x", encoding="utf-8")
        os.chmod(target, 0o644)
        self.assertEqual(fileperms.owner_only_state(target), "broader")
        os.chmod(target, 0o600)
        self.assertEqual(fileperms.owner_only_state(target), "owner_only")
        self.assertEqual(fileperms.owner_only_state(self.dir / "absent"), "unknown")

    def test_the_windows_classifier_compares_principals_by_sid(self) -> None:
        """icacls prints account names even when the grant used a SID."""
        path = r"C:\Users\someone\.vct\model-gateway.token"
        owner_sid = "S-1-5-21-111-222-333-1001"
        owner_only = (
            f"{path} WORKGROUP\\marti:(R,W)\n"
            "                          NT AUTHORITY\\SYSTEM:(F)\n"
            "\nSuccessfully processed 1 files; Failed processing 0 files\n"
        )
        shared = owner_only.replace(
            "NT AUTHORITY\\SYSTEM:(F)", "WORKGROUP\\otheruser:(R)",
        )
        sids = {
            "workgroup\\marti": owner_sid,
            "workgroup\\otheruser": "S-1-5-21-111-222-333-1002",
            "nt authority\\system": "S-1-5-18",
        }
        self.assertEqual(
            fileperms._classify_icacls_output(
                owner_only, owner_sid, path, sid_resolver=sids.get,
            ),
            "owner_only",
        )
        self.assertEqual(
            fileperms._classify_icacls_output(
                shared, owner_sid, path, sid_resolver=sids.get,
            ),
            "broader",
        )
        self.assertEqual(
            fileperms._classify_icacls_output(
                owner_only, owner_sid, path, sid_resolver=lambda _name: None,
            ),
            "unknown",
        )
        self.assertEqual(
            fileperms._classify_icacls_output("", owner_sid, path), "unknown",
        )

    def test_ctypes_token_user_dereferences_the_sid_at_offset_zero(self) -> None:
        """Run the REAL Win32 body: TOKEN_USER starts with a PSID, not a SID."""
        import ctypes
        from ctypes import wintypes
        from types import SimpleNamespace

        owner_sid = "S-1-5-21-111-222-333-1001"
        sid_storage = ctypes.create_string_buffer(16)
        sid_address = ctypes.addressof(sid_storage)
        wide_sid = ctypes.create_unicode_buffer(owner_sid)
        converted = []
        advapi32 = SimpleNamespace()
        kernel32 = SimpleNamespace()

        def get_current_process():
            return 1

        def open_process_token(_process, _access, token_ptr):
            ctypes.cast(token_ptr, ctypes.POINTER(ctypes.c_void_p))[0] = 99
            return 1

        def get_token_information(_token, _kind, buffer, _length, size_ptr):
            ctypes.cast(size_ptr, ctypes.POINTER(wintypes.DWORD))[0] = ctypes.sizeof(ctypes.c_void_p)
            if buffer is None:
                return 0
            ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0] = sid_address
            return 1

        def convert_sid(sid, text_ptr):
            converted.append(sid)
            if sid != sid_address:
                return 0
            ctypes.cast(text_ptr, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(wide_sid)
            return 1

        def close_handle(_handle):
            return 1

        def local_free(_pointer):
            return None

        kernel32.GetCurrentProcess = get_current_process
        kernel32.CloseHandle = close_handle
        kernel32.LocalFree = local_free
        advapi32.OpenProcessToken = open_process_token
        advapi32.GetTokenInformation = get_token_information
        advapi32.ConvertSidToStringSidW = convert_sid
        with (
            mock.patch.object(fileperms, "_windows_sid_apis", return_value=(advapi32, kernel32)),
            mock.patch.object(fileperms, "_set_last_windows_error"),
            mock.patch.object(fileperms, "_last_windows_error", return_value=122),
        ):
            self.assertEqual(fileperms._current_user_sid_ctypes(), owner_sid)
        self.assertEqual(converted, [sid_address])

    def test_windows_benign_aces_are_matched_by_sid_in_any_locale(self) -> None:
        path = r"C:\state\key"
        owner_sid = "S-1-5-21-111-222-333-1001"
        output = (
            f"{path} MartinoC\\marti:(R,W)\n"
            " NT AUTHORITY\\SYSTEM:(F)\n"
            " BUILTIN\\Administratori:(F)\n"
            " DIRITTI PROPRIETARIO:(F)\n"
        )
        sids = {
            "martinoc\\marti": owner_sid,
            "nt authority\\system": "S-1-5-18",
            "builtin\\administratori": "S-1-5-32-544",
            "diritti proprietario": "S-1-3-4",
        }
        self.assertEqual(
            fileperms._classify_icacls_output(
                output, owner_sid, path, sid_resolver=sids.get,
            ),
            "owner_only",
        )

    def test_default_sid_resolver_is_used_for_nonempty_icacls_output(self) -> None:
        target = self.dir / "f"
        target.write_text("x", encoding="utf-8")
        self.set_env("SystemRoot", r"C:\Windows")
        with (
            mock.patch.object(fileperms, "_IS_WINDOWS", True),
            mock.patch.object(
                fileperms, "_current_user_sid", return_value="S-1-5-21-111-222-333-1001",
            ),
            mock.patch.object(fileperms, "_windows_principal_sid", side_effect=OSError("unmapped")) as resolve,
            mock.patch.object(fileperms.subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess(
                [], 0, f"{target} WORKGROUP\\marti:(R,W)\n", "",
            )
            self.assertEqual(fileperms.owner_only_state(target), "unknown")
        resolve.assert_called_once_with("workgroup\\marti")

    def test_malformed_whoami_sid_row_raises(self) -> None:
        self.set_env("SystemRoot", r"C:\Windows")
        with (
            mock.patch.object(fileperms, "_current_user_sid_ctypes", side_effect=OSError("no token")),
            mock.patch.object(fileperms.subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess(
                [], 0, '"WORKGROUP\\marti","not-a-sid"\n', "",
            )
            with self.assertRaises(fileperms.PermissionHardeningError):
                fileperms._windows_grant_identity()

    def test_whoami_never_falls_back_to_a_cwd_searched_executable(self) -> None:
        self.set_env("SystemRoot", None)
        with (
            mock.patch.object(fileperms, "_current_user_sid_ctypes", side_effect=OSError("no token")),
            mock.patch.object(fileperms.subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess(
                [], 0, '"HOST\\user","S-1-5-18"\n', "",
            )
            with self.assertRaises(fileperms.PermissionHardeningError):
                fileperms._windows_grant_identity()
        run.assert_not_called()

    def test_windows_acl_grant_uses_the_process_token_sid(self) -> None:
        target = self.dir / "f"
        target.write_text("x", encoding="utf-8")
        sid = "S-1-5-21-111-222-333-1001"
        self.set_env("USERDOMAIN", "WORKGROUP")
        self.set_env("USERNAME", "marti")
        self.set_env("SystemRoot", r"C:\Windows")
        with (
            mock.patch.object(fileperms, "_IS_WINDOWS", True),
            mock.patch.object(fileperms, "_current_user_sid", return_value=sid),
            mock.patch.object(fileperms.subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            fileperms.restrict_to_owner(target)
        self.assertEqual(
            run.call_args.args[0],
            [r"C:\Windows\System32\icacls.exe", str(target), "/inheritance:r", "/grant:r", f"*{sid}:(R,W)"],
        )

    def test_windows_owner_probe_compares_icacls_names_by_sid(self) -> None:
        target = self.dir / "f"
        target.write_text("x", encoding="utf-8")
        self.set_env("SystemRoot", r"C:\Windows")
        sid = "S-1-5-21-111-222-333-1001"
        output = f"{target} WORKGROUP\\marti:(R,W)\n"
        with (
            mock.patch.object(fileperms, "_IS_WINDOWS", True),
            mock.patch.object(fileperms, "_current_user_sid", return_value=sid),
            mock.patch.object(fileperms, "_windows_principal_sid", return_value=sid),
            mock.patch.object(fileperms.subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess([], 0, output, "")
            self.assertEqual(fileperms.owner_only_state(target), "owner_only")

    def test_whoami_is_the_fallback_when_ctypes_sid_lookup_fails(self) -> None:
        sid = "S-1-5-21-111-222-333-1001"
        self.set_env("SystemRoot", r"C:\Windows")
        with (
            mock.patch.object(
                fileperms, "_current_user_sid_ctypes", side_effect=OSError("no token"),
            ),
            mock.patch.object(fileperms.subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess(
                [], 0, f'"WORKGROUP\\marti","{sid}","User"\n', "",
            )
            self.assertEqual(fileperms._windows_grant_identity(), f"*{sid}")
        self.assertEqual(run.call_args.args[0], [r"C:\Windows\System32\whoami.exe", "/user", "/fo", "csv", "/nh"])

    def test_ctypes_sid_lookup_is_preferred_over_whoami(self) -> None:
        sid = "S-1-5-21-111-222-333-1001"
        with (
            mock.patch.object(fileperms, "_current_user_sid_ctypes", return_value=sid),
            mock.patch.object(fileperms.subprocess, "run") as run,
        ):
            self.assertEqual(fileperms._windows_grant_identity(), f"*{sid}")
        run.assert_not_called()

    def test_a_windows_identity_cannot_be_guessed(self) -> None:
        self.set_env("USERDOMAIN", "WORKGROUP")
        self.set_env("USERNAME", "marti")
        self.set_env("SystemRoot", r"C:\Windows")
        with (
            mock.patch.object(
                fileperms, "_current_user_sid_ctypes", side_effect=OSError("no token"),
            ),
            mock.patch.object(fileperms.subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess([], 1, "", "")
            with self.assertRaises(fileperms.PermissionHardeningError):
                fileperms._windows_grant_identity()


class HostTokenStampTests(_TmpCase):
    """Issue 10: the (path, mtime_ns, size) stamp of the loaded token file."""

    def test_the_stamp_matches_a_fresh_stat(self) -> None:
        path = self.dir / "model-gateway.token"
        path.write_text("tok\n", encoding="utf-8")
        stamp = auth.host_token_stamp(path)
        st = path.stat()
        self.assertEqual(stamp["path"], str(path))
        self.assertEqual(stamp["mtime_ns"], st.st_mtime_ns)
        self.assertEqual(stamp["size"], st.st_size)

    def test_a_rewritten_file_carries_a_different_stamp(self) -> None:
        """The pair is what tells a regenerated token file from the one the
        daemon loaded — the shape 2 diagnostic. Size alone suffices here;
        mtime_ns equality between two writes is possible on coarse clocks."""
        path = self.dir / "model-gateway.token"
        path.write_text("short", encoding="utf-8")
        first = auth.host_token_stamp(path)
        path.write_text("a-much-longer-token-value", encoding="utf-8")
        second = auth.host_token_stamp(path)
        self.assertNotEqual(first["size"], second["size"])

    def test_a_missing_file_stamps_none(self) -> None:
        self.assertIsNone(auth.host_token_stamp(self.dir / "absent"))

    def test_the_stamp_carries_no_token_content(self) -> None:
        path = self.dir / "model-gateway.token"
        token = "wp9-stamp-synthetic-not-a-real-token"
        path.write_text(token, encoding="utf-8")
        stamp = auth.host_token_stamp(path)
        self.assertNotIn(token, repr(stamp))
        self.assertEqual(sorted(stamp), ["mtime_ns", "path", "size"])


class ConfigResolutionTests(_TmpCase):
    def setUp(self) -> None:
        super().setUp()
        for key in (
            "VCT_MODEL_GATEWAY_PORT", "VCT_MODEL_GATEWAY_HOST",
            "VCT_MODEL_GATEWAY_CREDENTIALS", "VCT_MODEL_GATEWAY_CONTEXT_TABLE",
            "VCT_MODEL_GATEWAY_SECRET_PROJECT", "VCT_MODEL_GATEWAY_CATALOG_TTL",
            "VCT_MODEL_GATEWAY_STATIC_RETRY_TTL", "VCT_MODEL_GATEWAY_KEY_TTL",
            "VCT_MODEL_GATEWAY_KEY_STALE_MAX_S",
        ):
            self.set_env(key, None)
        self.set_env("VCT_STATE_DIR", str(self.dir))

    def test_every_state_file_lives_under_the_resolved_state_root(self) -> None:
        """No ``Path.home()`` reconstruction: a redirected state dir moves all
        of them together."""
        for path in (
            config.token_path(), config.pid_path(), config.port_path(),
            config.host_path(),
            config.export_path(), config.log_path(),
        ):
            with self.subTest(path=str(path)):
                self.assertTrue(str(path).startswith(str(self.dir)), str(path))

    def test_port_defaults_to_the_documented_value(self) -> None:
        self.assertEqual(config.resolve_port(), config.DEFAULT_PORT)

    def test_port_file_is_used_when_present(self) -> None:
        config.port_path().write_text("12345\n", encoding="utf-8")
        self.assertEqual(config.resolve_port(), 12345)

    def test_env_beats_the_port_file(self) -> None:
        config.port_path().write_text("12345\n", encoding="utf-8")
        os.environ["VCT_MODEL_GATEWAY_PORT"] = "23456"
        self.assertEqual(config.resolve_port(), 23456)

    def test_a_nonsense_port_falls_back_rather_than_crashing(self) -> None:
        for value in ("banana", "0", "70000", "-1", ""):
            with self.subTest(value=value):
                os.environ["VCT_MODEL_GATEWAY_PORT"] = value
                self.assertEqual(config.resolve_port(), config.DEFAULT_PORT)

    def test_host_defaults_to_loopback(self) -> None:
        self.assertEqual(config.resolve_host(), "127.0.0.1")

    def test_localhost_is_accepted(self) -> None:
        os.environ["VCT_MODEL_GATEWAY_HOST"] = "localhost"
        self.assertEqual(config.resolve_host(), "localhost")

    def test_a_routable_bind_address_is_refused(self) -> None:
        """The token authorises proxying under a paid subscription; binding it
        to a routable interface is an error, not a footgun."""
        os.environ["VCT_MODEL_GATEWAY_HOST"] = "0.0.0.0"
        with self.assertRaises(config.HostNotLoopbackError):
            config.resolve_host()

    def test_an_unresolvable_host_is_not_treated_as_loopback(self) -> None:
        self.assertFalse(config.is_loopback("no-such-host.invalid"))

    def test_credentials_path_is_overridable(self) -> None:
        os.environ["VCT_MODEL_GATEWAY_CREDENTIALS"] = str(self.dir / "creds.json")
        self.assertEqual(config.credentials_path(), self.dir / "creds.json")

    def test_export_path_is_overridable(self) -> None:
        os.environ["VCT_MODEL_GATEWAY_CONTEXT_TABLE"] = str(self.dir / "t.json")
        self.assertEqual(config.export_path(), self.dir / "t.json")

    def test_secret_project_defaults_to_none(self) -> None:
        self.assertIsNone(config.GatewayConfig.from_env().secret_project)

    def test_secret_project_is_read_from_the_documented_env_key(self) -> None:
        os.environ["VCT_MODEL_GATEWAY_SECRET_PROJECT"] = "Acme"
        self.assertEqual(config.GatewayConfig.from_env().secret_project, "Acme")

    def test_key_stale_max_age_defaults_to_six_hours(self) -> None:
        """Issue 12's bound: 6 h covers an update's hub-stop window with room
        to spare while a revoked key stops being served the same day."""
        self.assertEqual(
            config.GatewayConfig.from_env().key_stale_max_age_s, 6 * 3600,
        )
        self.assertEqual(
            config.DEFAULT_SERVE_STALE_MAX_AGE_S, 6 * 3600,
        )

    def test_key_stale_max_age_is_read_from_the_documented_env_key(self) -> None:
        os.environ["VCT_MODEL_GATEWAY_KEY_STALE_MAX_S"] = "120"
        self.assertEqual(
            config.GatewayConfig.from_env().key_stale_max_age_s, 120,
        )

    def test_a_nonsense_key_stale_bound_falls_back_to_the_default(self) -> None:
        """A non-positive or non-numeric bound must not reach the resolver:
        an unbounded stale serve is not a state a typo should reach."""
        for value in ("banana", "0", "-5", ""):
            with self.subTest(value=value):
                os.environ["VCT_MODEL_GATEWAY_KEY_STALE_MAX_S"] = value
                self.assertEqual(
                    config.GatewayConfig.from_env().key_stale_max_age_s,
                    6 * 3600,
                )

    def test_every_documented_env_key_is_actually_read(self) -> None:
        """A knob nobody reads is a promise, not a feature."""
        documented = {
            "VCT_MODEL_GATEWAY_PORT", "VCT_MODEL_GATEWAY_HOST",
            "VCT_MODEL_GATEWAY_CREDENTIALS", "VCT_MODEL_GATEWAY_CONTEXT_TABLE",
            "VCT_MODEL_GATEWAY_SECRET_PROJECT", "VCT_MODEL_GATEWAY_CATALOG_TTL",
            "VCT_MODEL_GATEWAY_STATIC_RETRY_TTL", "VCT_MODEL_GATEWAY_KEY_TTL",
            "VCT_MODEL_GATEWAY_KEY_STALE_MAX_S",
        }
        source = Path(config.__file__).read_text(encoding="utf-8")
        docstring = source.split('"""')[1]
        for key in documented:
            with self.subTest(key=key):
                self.assertIn(key, docstring, f"{key} is read but undocumented")
                self.assertGreaterEqual(
                    source.count(key), 2,
                    f"{key} appears only in the docstring — nothing reads it",
                )

    def test_no_undocumented_gateway_env_key_is_read(self) -> None:
        import re

        source = Path(config.__file__).read_text(encoding="utf-8")
        docstring = source.split('"""')[1]
        for key in set(re.findall(r"VCT_MODEL_GATEWAY_[A-Z_]+", source)):
            with self.subTest(key=key):
                self.assertIn(key, docstring)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
