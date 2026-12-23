# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.97: the OpenAI key never lands in the project tree.

``install.py --openai-key`` used to write the VALUE into the orchestrator
root's ``.env`` (and its session log recorded it in argv). It now stores it
under the ONE slot name ``openai_api_key`` — the launcher keychain via the
hub when it answers, else the file store through the ``vct`` CLI — and every
Python reader resolves it from there (``vco_lib.openai_key``). A pre-v0.2.97
line VCO wrote is removed only on value evidence.

Every test runs with the hub pinned to the discard port and the file store in
a tmp dir, so nothing reaches a real keychain or ``~/.vct-secrets``. The
canary value is asserted absent from every output, log and file that is not
the store itself.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Iterator
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import install  # type: ignore  # noqa: E402

from vco_lib import openai_key  # noqa: E402
from tests.common.fake_venv import install_fake_venv_python  # noqa: E402

CANARY = "sk-canary-not-a-real-key-7d2c"
OTHER = "sk-other-not-a-real-key-a91e"


@pytest.fixture
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """No hub (discard port), a tmp file store, a clean resolver cache."""
    secrets = tmp_path / "secrets"
    monkeypatch.setenv("VCT_SECRETS_DIR", str(secrets))
    monkeypatch.setenv("VCT_HUB_PORT", "9")
    monkeypatch.delenv("VCT_HUB_TOKEN", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    openai_key._resolved.clear()
    openai_key._warned_env_var = False
    yield secrets
    openai_key._resolved.clear()
    openai_key._warned_env_var = False


def _stored(secrets: Path) -> Path:
    return secrets / "shared" / openai_key.OPENAI_SECRET_NAME


# ─── store ──────────────────────────────────────────────────────────────


def test_store_falls_back_to_the_file_store_under_the_one_slot_name(stores: Path) -> None:
    where = openai_key.store_openai_api_key(CANARY)
    assert where == "file_store"
    assert _stored(stores).read_text().strip() == CANARY
    if sys.platform != "win32":  # no such bits there
        assert _stored(stores).stat().st_mode & 0o077 == 0, "the file store keeps 0600"


def test_store_prefers_the_keychain_when_the_hub_takes_it(stores: Path) -> None:
    with mock.patch.object(openai_key, "_store_in_keychain", return_value=True) as kc:
        assert openai_key.store_openai_api_key(CANARY) == "keychain"
    kc.assert_called_once_with(CANARY)
    assert not _stored(stores).exists(), "no second copy when the keychain took it"


def test_the_keychain_request_uses_the_declared_slot_name(stores: Path) -> None:
    with mock.patch(
        "vco_lib.install_env_secret_scope.post_secrets_to_hub",
        return_value=(["openai_api_key"], [], "shared"),
    ) as post:
        assert openai_key.store_openai_api_key(CANARY) == "keychain"
    (payload,), kwargs = post.call_args
    assert payload == [{"key": "openai_api_key", "value": CANARY}]
    assert kwargs == {"project_id": None}
    manifest = json.loads((Path(install.__file__).parent / "vct-module.json").read_text())
    assert {"key": "openai_api_key", "scope": "shared", "module_id": "user"}.items() <= next(
        s for s in manifest["bundled_secrets"] if s["key"] == "openai_api_key"
    ).items()


# ─── resolve ────────────────────────────────────────────────────────────


def test_the_vco_slot_is_the_only_source_and_the_env_var_is_ignored(
    stores: Path, monkeypatch,
) -> None:
    """v0.2.98 scope rule (owner 2026-09-26). The old rule — ``$OPENAI_API_KEY``
    wins — is exactly the path a project's exported key came in through."""
    assert openai_key.resolve_openai_api_key() == ""
    monkeypatch.setenv("OPENAI_API_KEY", OTHER)
    assert openai_key.resolve_openai_api_key() == "", "the env var is not a source"
    openai_key.store_openai_api_key(CANARY)
    assert openai_key.resolve_openai_api_key() == CANARY, "VCO's own slot is"


def test_the_dedicated_project_key_answers_and_the_slot_name_never_does(
    stores: Path, tmp_path, monkeypatch,
) -> None:
    """v0.2.102 (OD-4 + its 2026-10-09 refinement). A project gives VCO its
    own OpenAI key through the DEDICATED ``vco_openai_api_key`` — that
    per-project copy answers for the project. A per-project
    ``openai_api_key`` under the slot's own name NEVER answers (the
    2026-09-26 ruling stands for it), and neither do the project's
    ``.env`` (either spelling) nor the session environment."""
    project = tmp_path / "rental-app"
    project.mkdir()
    (project / ".vct-project").write_text("rental-app\n")
    (project / ".env").write_text(
        f'OPENAI_API_KEY="{OTHER}"\nopenai_api_key="{OTHER}"\n'
    )
    monkeypatch.setenv("OPENAI_API_KEY", OTHER)

    # No copy anywhere: the env var and the .env lines never answer.
    assert openai_key.resolve_openai_api_key(str(project)) == ""
    # A per-project openai_api_key (the SLOT's name) still never answers.
    slot_name = stores / "projects" / "rental-app" / openai_key.OPENAI_SECRET_NAME
    slot_name.parent.mkdir(parents=True)
    slot_name.write_text(OTHER)
    openai_key._resolved.clear()  # the resolver answers once per project
    assert openai_key.resolve_openai_api_key(str(project)) == ""
    # The DEDICATED name's per-project copy DOES answer (project first).
    dedicated = stores / "projects" / "rental-app" / openai_key.VCO_PROJECT_SECRET_NAME
    dedicated.write_text(OTHER)
    openai_key._resolved.clear()
    assert openai_key.resolve_openai_api_key(str(project)) == OTHER
    # ... and outranks a shared copy of a DIFFERENT value.
    openai_key.store_openai_api_key(CANARY)  # clears the resolver cache
    assert openai_key.resolve_openai_api_key(str(project)) == OTHER
    # Without the dedicated copy, the shared slot serves as before — and
    # the per-project slot-name copy is still ignored.
    dedicated.unlink()
    slot_name.unlink()
    openai_key._resolved.clear()
    assert openai_key.resolve_openai_api_key(str(project)) == CANARY


def test_the_ignored_env_var_is_announced_once_and_never_prints_a_value(
    stores: Path, monkeypatch, capsys,
) -> None:
    """Never a silent loss for a pre-v0.2.98 env-var user: one stderr line
    names the variable and the remedy — and no line ever carries the value."""
    monkeypatch.setenv("OPENAI_API_KEY", OTHER)
    assert openai_key.resolve_openai_api_key() == ""
    err = capsys.readouterr().err
    assert "OPENAI_API_KEY is set" in err
    assert f"vct set --shared --key {openai_key.OPENAI_SECRET_NAME}" in err
    assert OTHER not in err, "a diagnostic never carries the value"

    openai_key._resolved.clear()
    assert openai_key.resolve_openai_api_key() == ""
    assert capsys.readouterr().err == "", "once per process, not once per call"


def test_a_clean_miss_never_claims_more_than_it_can_prove(
    stores: Path, monkeypatch, capsys,
) -> None:
    """The miss sentence asserts only what is ALWAYS true — no key was
    RESOLVED. It must not say the slot is empty: an unreachable hub with file
    fallback on reaches this branch as a plain ``SecretNotFound`` too, and
    "hub down" is not "empty". The remedy states its own precondition."""
    monkeypatch.setenv("OPENAI_API_KEY", OTHER)
    assert openai_key.resolve_openai_api_key() == ""
    err = capsys.readouterr().err
    assert "no OpenAI key was resolved from VCO's own slot" in err
    assert "no OpenAI key in VCO's own slot" not in err, "never asserts absence"
    assert "must be running for the keychain to be readable" in err


def test_a_slot_that_cannot_be_read_is_never_reported_as_an_absent_key(
    stores: Path, monkeypatch, capsys,
) -> None:
    """A locked keychain / refusal / OS error is a READ FAILURE, not an
    absence. Asserting the slot is empty would send the user to store a
    SECOND copy of a key that is already there — the exact divergence this
    module exists to prevent — so the branch must name the failure instead."""
    from vco_lib import agent_secrets

    monkeypatch.setenv("OPENAI_API_KEY", OTHER)

    def _locked(*_a, **_kw):
        raise agent_secrets.KeychainLocked("keychain is locked")

    monkeypatch.setattr(agent_secrets, "get", _locked)
    assert openai_key.resolve_openai_api_key() == ""
    err = capsys.readouterr().err
    assert "could not READ" in err and "KeychainLocked" in err, "names the failure"
    assert "no OpenAI key" not in err, "never claims an absence"
    assert "do NOT save a second copy" in err, "warns against the divergence"
    assert f"vct set --shared --key {openai_key.OPENAI_SECRET_NAME}" not in err, (
        "no store-it remedy on a key that may already be stored"
    )
    assert OTHER not in err, "a diagnostic never carries the value"


def test_the_embedding_service_reads_through_the_resolver(stores: Path) -> None:
    from vco_lib import embedding_service

    openai_key.store_openai_api_key(CANARY)
    snapshot = embedding_service._redacted_env_snapshot()
    assert snapshot["OPENAI_API_KEY"] == f"<redacted len={len(CANARY)}>"
    assert CANARY[:4] not in json.dumps(snapshot)


# ─── migrate a pre-v0.2.97 .env line ────────────────────────────────────

_LEGACY = (
    "EMBEDDING_MODEL=text-embedding-3-small\n"
    "# OpenAI (for embeddings)\n"
    "OPENAI_API_KEY={value}\n"
    "EMBEDDING_PROVIDER=openai\n"
)


def test_migrate_moves_an_unstored_vco_line_into_the_file_store(stores, tmp_path, capsys) -> None:
    (tmp_path / ".env").write_text(_LEGACY.format(value=CANARY))
    result = openai_key.migrate_dotenv_openai_key(tmp_path)
    assert result["status"] == "migrated"
    text = (tmp_path / ".env").read_text()
    assert CANARY not in text
    assert text == "EMBEDDING_MODEL=text-embedding-3-small\n# OpenAI (for embeddings)\nEMBEDDING_PROVIDER=openai\n"
    assert _stored(stores).read_text().strip() == CANARY
    assert CANARY not in json.dumps(result) + capsys.readouterr().out


def test_migrate_removes_a_line_equal_to_the_stored_value_without_rewriting_it(stores, tmp_path) -> None:
    openai_key.store_openai_api_key(CANARY)
    before = _stored(stores).stat().st_mtime_ns
    (tmp_path / ".env").write_text(_LEGACY.format(value=CANARY))
    assert openai_key.migrate_dotenv_openai_key(tmp_path)["status"] == "migrated"
    assert CANARY not in (tmp_path / ".env").read_text()
    assert _stored(stores).stat().st_mtime_ns == before


def test_migrate_leaves_a_line_that_differs_from_the_stored_value(stores, tmp_path) -> None:
    openai_key.store_openai_api_key(OTHER)
    original = _LEGACY.format(value=CANARY)
    (tmp_path / ".env").write_text(original)
    result = openai_key.migrate_dotenv_openai_key(tmp_path)
    assert result["status"] == "left_differs"
    assert (tmp_path / ".env").read_text() == original
    assert _stored(stores).read_text().strip() == OTHER, "the store is never overwritten"
    assert CANARY not in json.dumps(result) and OTHER not in json.dumps(result)


def test_migrate_never_touches_a_line_the_user_wrote(stores, tmp_path) -> None:
    original = f"OPENAI_API_KEY={CANARY}\n"
    (tmp_path / ".env").write_text(original)
    assert openai_key.migrate_dotenv_openai_key(tmp_path)["status"] == "absent"
    assert (tmp_path / ".env").read_text() == original
    assert not _stored(stores).exists()


def test_migrate_leaves_the_line_when_it_cannot_be_stored(stores, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(openai_key, "_vct_cli", lambda: None)
    original = _LEGACY.format(value=CANARY)
    (tmp_path / ".env").write_text(original)
    result = openai_key.migrate_dotenv_openai_key(tmp_path)
    assert result["status"] == "left_unverified"
    assert (tmp_path / ".env").read_text() == original
    assert CANARY not in json.dumps(result)


def test_migrate_never_stores_over_a_paused_key(stores, tmp_path, monkeypatch, capsys) -> None:
    """v0.2.101 (audit P3-1): a hub `key_paused` answer means the key
    EXISTS and the owner paused it. The migration must NOT plant a
    file-store copy that would shadow the pause (tier 2 serves every
    project without a `.no-shared-fallback` marker) — it leaves the line,
    says why once on stderr, and never carries the value."""
    from vco_lib import agent_secrets

    original = _LEGACY.format(value=CANARY)
    (tmp_path / ".env").write_text(original)
    monkeypatch.setattr(
        agent_secrets,
        "lookup_stored",
        lambda *_a, **_k: (agent_secrets.STORED_PAUSED, None),
    )
    result = openai_key.migrate_dotenv_openai_key(tmp_path)
    assert result["status"] == "left_paused"
    assert (tmp_path / ".env").read_text() == original, "the line stays"
    assert not _stored(stores).exists(), "a paused key is never shadowed"
    err = capsys.readouterr().err
    assert "paused" in err, "one stderr line names the pause"
    assert CANARY not in err and CANARY not in json.dumps(result)


def test_migrate_still_stores_on_a_genuine_absence(stores, tmp_path, monkeypatch) -> None:
    """The paused gate must not widen: a PROVEN absence (the hub answered
    `absent`, tier 2 empty) still stores, exactly as before."""
    from vco_lib import agent_secrets

    calls = iter([
        (agent_secrets.STORED_ABSENT, None),   # pre-store lookup
        (agent_secrets.STORED_FILE, CANARY),   # read-back after storing
    ])
    (tmp_path / ".env").write_text(_LEGACY.format(value=CANARY))
    monkeypatch.setattr(
        agent_secrets, "lookup_stored", lambda *_a, **_k: next(calls)
    )
    assert openai_key.migrate_dotenv_openai_key(tmp_path)["status"] == "migrated"
    assert _stored(stores).read_text().strip() == CANARY
    assert CANARY not in (tmp_path / ".env").read_text()


# ─── install.py end to end ──────────────────────────────────────────────


def _run_write_env(root: Path, **embed) -> None:
    (root / "state" / "logs").mkdir(parents=True, exist_ok=True)
    orig = install.PROJECT_ROOT
    install.PROJECT_ROOT = root
    install._PENDING_EVENTS.clear()
    try:
        cfg = dict(install.EMBEDDING_CONFIGS["openai"])
        cfg.update(embed)
        args = mock.Mock(telemetry="off", yes=True)
        install._write_env_config(cfg, args)
    finally:
        install.PROJECT_ROOT = orig


def test_install_openai_key_goes_to_the_store_never_the_tree(stores, tmp_path, capsys) -> None:
    root = tmp_path / "orch"
    root.mkdir()
    _run_write_env(root, openai_key=CANARY)

    env_text = (root / ".env").read_text()
    assert CANARY not in env_text
    assert "OPENAI_API_KEY=" not in env_text
    assert "EMBEDDING_PROVIDER=openai" in env_text
    assert _stored(stores).read_text().strip() == CANARY
    out = capsys.readouterr().out
    assert CANARY not in out and "file store" in out
    for path in root.rglob("*"):
        if path.is_file():
            assert CANARY not in path.read_text(errors="replace"), path


def test_install_migrates_a_legacy_root_env_line_on_rerun(stores, tmp_path) -> None:
    root = tmp_path / "orch"
    root.mkdir()
    (root / ".env").write_text("KG_COLLECTION=Gamma_KG\n" + _LEGACY.format(value=CANARY))
    # v0.2.97: the migration runs as a SUBPROCESS of the install venv's
    # python (in-process it would import `requests` on the launching
    # interpreter) — the fake venv answers the resolver for it.
    install_fake_venv_python(root)
    _run_write_env(root)
    text = (root / ".env").read_text()
    assert CANARY not in text and text.startswith("KG_COLLECTION=Gamma_KG\n")
    assert _stored(stores).read_text().strip() == CANARY


def test_update_reconcile_moves_a_legacy_line_out_of_the_reconciled_env(stores, tmp_path) -> None:
    """``install.py --update`` (``_reconcile_env_keys``) runs the same
    migration on the folder it reconciles — never on another tree. The venv
    interpreter is resolved from the INSTALL root (the reconciled folder may
    be a project without one), so the fake venv goes there."""
    (tmp_path / ".env").write_text("KG_COLLECTION=Gamma_KG\n" + _LEGACY.format(value=CANARY))
    install_fake_venv_python(tmp_path)
    orig = install.PROJECT_ROOT
    install.PROJECT_ROOT = tmp_path
    try:
        install._reconcile_env_keys(tmp_path / ".env")
    finally:
        install.PROJECT_ROOT = orig
    assert CANARY not in (tmp_path / ".env").read_text()
    assert _stored(stores).read_text().strip() == CANARY


# ─── review R5 F38: every run that accepts the flag stores it ───────────


def test_update_stores_the_openai_key(stores, tmp_path, capsys) -> None:
    """``install.py --update --openai-key``: the key lands in the store (it
    used to be accepted and dropped — step 8 skips the fresh write)."""
    root = tmp_path / "orch"
    (root / "state" / "logs").mkdir(parents=True)
    (root / ".env").write_text("KG_COLLECTION=Gamma_KG\n")
    orig = install.PROJECT_ROOT
    install.PROJECT_ROOT = root
    try:
        install._update_env_config(mock.Mock(openai_key=CANARY))
    finally:
        install.PROJECT_ROOT = orig
    assert _stored(stores).read_text().strip() == CANARY
    assert CANARY not in (root / ".env").read_text()
    assert CANARY not in capsys.readouterr().out


def test_lightweight_stores_the_openai_key(stores, tmp_path, monkeypatch) -> None:
    root = tmp_path / "orch"
    (root / "state" / "logs").mkdir(parents=True)
    monkeypatch.setattr(install, "PROJECT_ROOT", root)
    # Stop right after the store: the rest of the lightweight path is not
    # under test here.
    monkeypatch.setattr(install, "_lightweight_venv_triage",
                        mock.Mock(side_effect=SystemExit(0)), raising=False)
    monkeypatch.setattr(install, "_lightweight_rewrite_paths",
                        mock.Mock(side_effect=SystemExit(0)))
    args = mock.Mock(openai_key=CANARY, lightweight_old_path="/old")
    with pytest.raises(SystemExit):
        install._run_lightweight(args)
    assert _stored(stores).read_text().strip() == CANARY


@pytest.mark.parametrize("flag", [
    "--uninstall", "--desktop-icon-only", "--adopt-project-dry-run", "--no-adopt-project",
])
def test_a_run_that_stores_nothing_refuses_the_flag_loudly(stores, monkeypatch, capsys, flag) -> None:
    monkeypatch.setattr(install.sys, "argv", ["install.py", flag, "--openai-key", CANARY])
    with pytest.raises(SystemExit) as done:
        install.main()
    assert done.value.code == 2
    err = capsys.readouterr().err
    assert f"--openai-key cannot be used with {flag}" in err
    assert CANARY not in err
    assert not _stored(stores).exists()


# ─── review R5 F34: the line is read with the ONE grammar ───────────────


@pytest.mark.parametrize("line", [
    f'OPENAI_API_KEY="{CANARY}"\n',          # the reviewer's probe B
    f"OPENAI_API_KEY='{CANARY}'\n",  # vco-secret-scan: test-placeholder
    f"export OPENAI_API_KEY={CANARY}\n",
    f'export OPENAI_API_KEY="{CANARY}"\n',
    f"OPENAI_API_KEY={CANARY}\r\n",          # CRLF file
    f"  OPENAI_API_KEY = {CANARY}  \n",
])
def test_migrate_stores_the_parsed_value_not_the_raw_text(stores, tmp_path, line) -> None:
    """Act: whatever shape the VCO line was edited into, the store holds the
    value a READER of the line gets (quotes/export stripped), the line goes,
    and resolving afterwards returns that same value."""
    crlf = line.endswith("\r\n")
    nl = "\r\n" if crlf else "\n"
    (tmp_path / ".env").write_bytes(
        f"A=1{nl}# OpenAI (for embeddings){nl}{line}B=2{nl}".encode()
    )
    result = openai_key.migrate_dotenv_openai_key(tmp_path)
    assert result["status"] == "migrated", result
    assert _stored(stores).read_text().strip() == CANARY
    assert openai_key.resolve_openai_api_key() == CANARY
    assert (tmp_path / ".env").read_bytes() == f"A=1{nl}# OpenAI (for embeddings){nl}B=2{nl}".encode()


def test_migrate_compares_the_parsed_value_against_the_store(stores, tmp_path) -> None:
    """Act + leave-alone: a quoted line EQUAL to the stored key goes; a quoted
    line whose parsed value differs stays (``left_differs``)."""
    openai_key.store_openai_api_key(CANARY)
    (tmp_path / ".env").write_text(f'# OpenAI (for embeddings)\nOPENAI_API_KEY="{CANARY}"\n')
    assert openai_key.migrate_dotenv_openai_key(tmp_path)["status"] == "migrated"

    other = tmp_path / "other"
    other.mkdir()
    original = f'# OpenAI (for embeddings)\nOPENAI_API_KEY="{OTHER}"\n'
    (other / ".env").write_text(original)
    assert openai_key.migrate_dotenv_openai_key(other)["status"] == "left_differs"
    assert (other / ".env").read_text() == original


@pytest.mark.parametrize("line", [
    f"OPENAI_API_KEY={CANARY} # my key\n",   # trailing comment
    f"OPENAI_API_KEY=\"{CANARY}\n",           # unmatched quote
    f"OPENAI_API_KEY={CANARY} extra\n",
    "OPENAI_API_KEY=\n",
])
def test_a_value_that_does_not_parse_cleanly_is_left_and_reported(stores, tmp_path, line) -> None:
    """Leave-alone: a value that is not one clean token is never stored (it
    would plant a broken key) and the line stays, byte-identical."""
    original = f"# OpenAI (for embeddings)\n{line}"
    (tmp_path / ".env").write_text(original)
    result = openai_key.migrate_dotenv_openai_key(tmp_path)
    assert result["status"] == "left_unparsed", result
    assert (tmp_path / ".env").read_text() == original
    assert not _stored(stores).exists()
    assert CANARY not in json.dumps(result)


def test_the_session_log_argv_never_carries_the_key() -> None:
    red = install._install_companions.redact_secret_argv(
        ["--yes", "--openai-key", CANARY, f"--openai-key={CANARY}"]
    )
    assert red == ["--yes", "--openai-key", "<redacted>", "--openai-key=<redacted>"]
