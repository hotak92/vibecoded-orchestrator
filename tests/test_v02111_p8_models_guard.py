# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The local model files guard (v0.2.111 P8, storage fix round 3).

``vco_lib.local_model_server.provision_wire`` is the ONE home of "where does
``/models`` come from" and "does this host folder overlap it". It guards:

* the launcher's storage commands (``storage_models_guard.rs`` asks
  ``models-mount --as-installed --check …``; its entry points are tested in
  Rust);
* install's storage step, which runs BEFORE the venv exists
  (``install._persist_storage_choice``: the CLI is handed the install
  interpreter; the Python fallback applies the same refusal);
* ``vco_lib.compose_env.write_service_keys``, which projects service data
  binds from ``service_endpoints`` rows.

Each test names the review finding it closes (review file
``V02111-P8-STORAGE-R2-OPUS-REVIEW-2026-12-15.md``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import install  # noqa: E402
from tests.common.child_env import child_env  # noqa: E402
from vco_lib import compose_env  # noqa: E402
from vco_lib import install_storage  # noqa: E402
from vco_lib import service_endpoints as se  # noqa: E402
from vco_lib.local_model_server import provision_plan as pp  # noqa: E402
from vco_lib.local_model_server import provision_wire as pw  # noqa: E402

COMPOSE = REPO_ROOT / "infrastructure" / "docker-compose.yml"
KEY = pw.LOCAL_MODELS_SOURCE_KEY


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    """A fresh machine: an install root with only the compose file, no
    ``infrastructure/.env``, and a private state dir (the default models
    directory is ``<state>/local-models``)."""
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.delenv("VCT_OLLAMA_VOLUME_NAME", raising=False)
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "state"))
    infra = tmp_path / "root" / "infrastructure"
    infra.mkdir(parents=True)
    (infra / "docker-compose.yml").write_text(COMPOSE.read_text(encoding="utf-8"), encoding="utf-8")
    return infra


# ── R2-H1: the guard answers for /models AS INSTALLED ──────────────────────


def test_as_installed_is_the_directory_install_writes_later(fresh, tmp_path):
    """Before install has written the knob, ``models_mount`` (the display)
    names the stand-in volume while the guard's ``as_installed`` answer names
    the directory install WILL mount — the very value
    ``write_infrastructure_env`` then writes.

    RED-PROOF: before the fix the guard asked the current mount (the
    stand-in volume), so a bind path inside ``<state>/local-models`` passed."""
    models = tmp_path / "state" / "local-models"
    assert pw.models_mount(fresh)["kind"] == "volume"
    assert pw.models_mount(fresh, as_installed=True) == {"kind": "bind", "path": str(models)}
    assert pw.bind_path_refusals(fresh, [models / "weaviate"])
    ok, msg = compose_env.write_infrastructure_env(fresh, {})
    assert ok, msg
    assert f"{KEY}={models}" in (fresh / ".env").read_text(encoding="utf-8").splitlines()
    assert pw.models_mount(fresh) == pw.models_mount(fresh, as_installed=True)


def test_the_bootstrap_interpreter_answers_without_site_packages(fresh, tmp_path):
    """Install's storage step runs on the interpreter running install.py,
    before the venv exists: the as-installed host-directory answer and the
    overlap checks import nothing outside the standard library (``-S``: no
    site-packages, so no PyYAML)."""
    models = tmp_path / "state" / "local-models"
    script = (
        "import json, sys\n"
        "from vco_lib.local_model_server import provision_wire as pw\n"
        "code = pw.main(sys.argv[1:])\n"
        "assert 'yaml' not in sys.modules, 'PyYAML was imported'\n"
        "sys.exit(code)\n"
    )
    done = subprocess.run(
        [sys.executable, "-S", "-c", script, "models-mount", "--infra-dir", str(fresh),
         "--as-installed", f"--check={models / 'x'}", f"--check={tmp_path}",
         f"--check={tmp_path / 'apart'}", "--json"],
        cwd=REPO_ROOT, env=child_env({k: v for k, v in os.environ.items() if k != KEY}),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert done.returncode == 0, done.stderr
    reply = json.loads(done.stdout)
    assert reply["ok"] and reply["kind"] == "bind" and reply["path"] == str(models)
    relations = [c["relation"] for c in reply["checks"]]
    assert relations == [pw.OVERLAP_INSIDE, pw.OVERLAP_CONTAINS, ""]
    assert reply["checks"][0]["refusal"] and not reply["checks"][2]["refusal"]


# ── R2-M1: a volume source is a compose KEY; the guard needs its real name ──


def test_a_volume_key_resolves_to_the_real_volume_name(fresh):
    assert pw.models_mount(fresh, {KEY: "ollama_data"}) == {
        "kind": "volume", "volume_key": "ollama_data", "volume": "vco_ollama_data"}
    (fresh / ".env").write_text("VCT_OLLAMA_VOLUME_NAME=my_ollama\n", encoding="utf-8")
    assert pw.models_mount(fresh, {KEY: "ollama_data"})["volume"] == "my_ollama"


def test_a_launcher_alias_key_resolves_to_the_aliased_volume(fresh):
    """The compose-valid form of the first fix's scenario: the launcher's
    override declares ``vco_team_models: {external: true, name: team_x}``."""
    (fresh / ".env").write_text(f"{KEY}=vco_team_models\n", encoding="utf-8")
    with pytest.raises(pp.ProvisionError, match="vco_team_models"):
        pw.models_mount(fresh)  # undeclared: compose itself refuses it
    (fresh / "compose.override.yaml").write_text(
        "volumes:\n  vco_team_models:\n    external: true\n    name: team_x\n", encoding="utf-8")
    assert pw.models_mount(fresh) == {"kind": "volume", "volume_key": "vco_team_models",
                                      "volume": "team_x"}


def test_an_override_redeclaring_a_volume_keeps_the_base_name(fresh):
    """compose merges a later declaration into the earlier one: the custom
    Volume location override (``driver_opts`` only) keeps ``name:``."""
    (fresh / "compose.override.yaml").write_text(
        "volumes:\n  ollama_data:\n    driver: local\n    driver_opts:\n      type: none\n"
        "      o: bind\n      device: /srv/x/ollama\n", encoding="utf-8")
    assert pw.models_mount(fresh, {KEY: "ollama_data"})["volume"] == "vco_ollama_data"


def test_the_cli_refuses_rather_than_guesses_an_unresolvable_mount(fresh, capsys):
    (fresh / ".env").write_text(f"{KEY}=nowhere_declared\n", encoding="utf-8")
    assert pw.main(["models-mount", "--infra-dir", str(fresh), "--json"]) == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["ok"] is False and reply["error"] == "models_mount_unresolved"
    assert "nowhere_declared" in reply["message"]


# ── R2-M2 / R2-L1 / R2-L2: overlap, both directions, symlinks, case ─────────


def test_overlap_is_found_in_both_directions(tmp_path):
    models = tmp_path / "vols" / "ollama"
    models.mkdir(parents=True)
    assert pw.host_path_overlap(models, models) == pw.OVERLAP_SAME
    assert pw.host_path_overlap(f"{models}/", models) == pw.OVERLAP_SAME
    assert pw.host_path_overlap(models / "not-yet" / "x", models) == pw.OVERLAP_INSIDE
    assert pw.host_path_overlap(tmp_path / "vols", models) == pw.OVERLAP_CONTAINS
    assert pw.host_path_overlap(tmp_path / "vols" / "ollama2", models) == ""
    assert pw.host_path_overlap(tmp_path / "vols" / "weaviate", models) == ""


@pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX symlink")
def test_a_symlink_followed_by_dotdot_is_resolved_in_the_kernels_order(tmp_path):
    """RED-PROOF (review R2-L1): the Rust check popped ``..`` lexically
    before resolving links, so ``<link>/../x`` compared as ``<parent of
    link>/x`` while ``cp``/compose landed in ``<models>/x``."""
    models = tmp_path / "models"
    (models / "sub").mkdir(parents=True)
    link = tmp_path / "elsewhere" / "l"
    link.parent.mkdir()
    link.symlink_to(models / "sub")
    assert pw.host_path_overlap(f"{link}/../x", models) == pw.OVERLAP_INSIDE
    assert pw.host_path_overlap(f"{link}/../../elsewhere", models) == ""


@pytest.mark.parametrize("platform, expected", [
    ("darwin", pw.OVERLAP_INSIDE), ("win32", pw.OVERLAP_INSIDE), ("linux", ""),
][1 if sys.platform == "win32" else 0:])  # macOS never sees a drive letter
def test_case_insensitive_hosts_fold_a_missing_tail(tmp_path, platform, expected):
    """Review R2-L2: on Windows and macOS ``LOCAL-MODELS/x`` IS inside
    ``local-models`` even when neither exists yet."""
    models = tmp_path / "state" / "local-models"
    candidate = tmp_path / "state" / "LOCAL-MODELS" / "x"
    assert pw.host_path_overlap(candidate, models, platform=platform) == expected


def test_a_volume_mount_has_no_host_folder_to_overlap(fresh):
    (fresh / ".env").write_text(f"{KEY}=ollama_data\n", encoding="utf-8")
    assert pw.bind_path_refusals(fresh, ["/anything"]) == []


# ── compose_env projects service data binds: the same refusal ─────────────


def _weaviate_row(source: str) -> se.EndpointRow:
    return se.EndpointRow(service="weaviate", mode="vco_managed", port=8081, grpc_port=50052,
                          source="install_probe",
                          data_mount={"kind": "bind", "source": source,
                                      "destination": "/var/lib/weaviate"})


@pytest.mark.parametrize("where", ["inside", "contains", "same"])
def test_the_env_writer_refuses_a_data_bind_overlapping_the_models_directory(fresh, tmp_path, where):
    """Review R2 (outside the diff): ``write_service_keys`` projected
    ``VCT_*_DATA_SOURCE`` binds from ``service_endpoints`` rows with no
    models-directory check. A row's mount is observed on a running container,
    so it is neither dropped (W2R-01) nor projected: the writer refuses, and
    the file is left untouched.

    RED-PROOF: before the fix the bind was written to ``infrastructure/.env``."""
    models = tmp_path / "state" / "local-models"
    source = {"inside": models / "weaviate", "contains": tmp_path / "state",
              "same": models}[where]
    with pytest.raises(ValueError, match="VCT_WEAVIATE_DATA_SOURCE"):
        compose_env.write_service_keys(fresh, {"weaviate": _weaviate_row(str(source))},
                                       runtime="podman")
    assert not (fresh / ".env").exists()


def test_the_env_writer_still_projects_an_unrelated_bind(fresh, tmp_path):
    source = tmp_path / "data" / "weaviate"
    compose_env.write_service_keys(fresh, {"weaviate": _weaviate_row(str(source))},
                                   runtime="podman")
    from vco_lib.envfile import parse_env_line

    pairs = map(parse_env_line, (fresh / ".env").read_text(encoding="utf-8").splitlines())
    assert ("VCT_WEAVIATE_DATA_SOURCE", str(source)) in list(pairs)


# ── install.py's storage step (R2-H1 order, R2-L5 refusal) ──────────────────


class _Proc:
    def __init__(self, returncode: int, stderr: str = "") -> None:
        self.returncode, self.stderr, self.stdout = returncode, stderr, ""


def _choice(path: Path) -> dict:
    return {"mode": "bind", "bind_paths": {"weaviate": str(path)}}


def test_install_hands_the_cli_its_own_interpreter(fresh, tmp_path, monkeypatch):
    """Step 3b runs before the venv exists: the CLI gets ``--python
    <this interpreter>`` so its guard can ask ``vco_lib``."""
    seen: list = []
    monkeypatch.setattr(install, "_ensure_launcher_binary", lambda *a, **k: tmp_path / "vct-launcher")
    monkeypatch.setattr(install.subprocess, "run", lambda cmd, **k: seen.append(cmd) or _Proc(0))
    assert install._persist_storage_choice(_choice(tmp_path / "w"), fresh.parent) == "launcher-cli"
    cmd = seen[0]
    assert cmd[cmd.index("--python") + 1] == sys.executable


def test_a_cli_refusal_is_not_laundered_by_the_fallback(fresh, tmp_path, monkeypatch):
    """Review R2-L5: exit 3 is a verdict; install records nothing.

    RED-PROOF: before the fix any non-zero exit fell through to
    ``_write_storage_toml_direct`` and recorded the refused layout."""
    monkeypatch.setattr(install, "_ensure_launcher_binary", lambda *a, **k: tmp_path / "vct-launcher")
    monkeypatch.setattr(install.subprocess, "run",
                        lambda cmd, **k: _Proc(install_storage.STORAGE_CLI_REFUSED_EXIT, "refused: inside"))
    assert install._persist_storage_choice(_choice(tmp_path / "elsewhere"), fresh.parent) == "refused"
    assert not (tmp_path / "state" / "storage.toml").exists()


def test_the_python_fallback_applies_the_same_refusal_in_install_order(fresh, tmp_path, monkeypatch):
    """No launcher binary (or a crashed one), fresh machine, before the venv:
    the fallback refuses a bind inside the directory install is about to
    mount, saves an unrelated one, and the knob install writes afterwards is
    the directory it protected."""
    monkeypatch.setattr(install, "_ensure_launcher_binary", lambda *a, **k: None)
    models = tmp_path / "state" / "local-models"
    assert install._persist_storage_choice(_choice(models / "weaviate"), fresh.parent) == "refused"
    assert not (tmp_path / "state" / "storage.toml").exists()
    assert install._persist_storage_choice(_choice(tmp_path / "data"), fresh.parent) == "python-fallback"
    assert (tmp_path / "state" / "storage.toml").exists()
    ok, msg = compose_env.write_infrastructure_env(fresh, {})
    assert ok, msg
    assert f"{KEY}={models}" in (fresh / ".env").read_text(encoding="utf-8").splitlines()


def test_a_path_that_cannot_be_resolved_is_refused_not_compared_lexically(tmp_path, monkeypatch):
    """Kimi R3-L1: when resolving a path raises (EACCES on an ancestor, a
    symlink loop), the overlap cannot be decided. A lexical ``abspath``
    fallback collapses ``<link>/..`` the kernel would not, and could answer
    "apart" for a bind the container engine mounts inside /models. Unknown
    refuses."""
    from pathlib import Path

    from vco_lib.local_model_server import provision_wire as pw

    models = tmp_path / "local-models"
    models.mkdir()
    real_resolve = Path.resolve

    def resolve(self, *a, **k):
        if "unreadable" in str(self):
            raise PermissionError(13, "Permission denied", str(self))
        return real_resolve(self, *a, **k)

    monkeypatch.setattr(Path, "resolve", resolve)
    candidate = tmp_path / "unreadable" / "link" / ".." / "x"
    relation = pw.host_path_overlap(candidate, models)
    assert relation == pw.OVERLAP_UNKNOWN
    refusal = pw.overlap_refusal(candidate, relation, models)
    assert refusal and "could not be checked" in refusal
    # A readable, unrelated path is still apart.
    assert pw.host_path_overlap(tmp_path / "data", models) == ""
