# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.100 WP-04 — install.py step 5's extracted compose tail
(`vco_lib.install_services_up`), driven end to end with fakes.

No runtime, no systemctl, no compose is ever run: `compose_run` and `run` are
injected; install.py's helpers are stubs in :class:`Step5Hooks`."""
from __future__ import annotations

import os
import argparse
import contextlib
import io
import json
import shlex
import subprocess
from pathlib import Path

from vco_lib import compose_provider as cp
from vco_lib import compose_recovery as cr
from vco_lib import install_services_up as isu

REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS = {c["id"]: c["stderr"] for c in json.loads(
    (REPO_ROOT / "tests" / "fixtures" / "compose_failure_corpus.json").read_text(
        encoding="utf-8"))["cases"]}
BANNER_DC = '>>>> Executing external compose provider "/usr/local/bin/docker-compose". <<<<\n'
BANNER_PC = '>>>> Executing external compose provider "/usr/bin/podman-compose". <<<<\n'


def _cp(argv, rc=0, out="", err=""):
    return subprocess.CompletedProcess(argv, rc, out, err)


class Ledger:
    def __init__(self):
        self.entries = []

    def add_entry(self, e):
        self.entries.append(e)

    @property
    def cids(self):
        return [e.condition_id for e in self.entries]


class World:
    def __init__(self, tmp: Path, *, runtime="podman", compose=("podman", "compose"),
                 banner=BANNER_DC, compose_results=((0, ""),), reachable=True,
                 has_gpu=True, gpu_vendor="nvidia", ps_attached="",
                 net_labels=None):
        self.infra = tmp / "infrastructure"
        self.infra.mkdir()
        self.compose_file = self.infra / "docker-compose.yml"
        self.compose_file.write_text("services: {}\n", encoding="utf-8")
        for name in ("docker-compose.gpu.yml", "podman-compose.gpu.yml"):
            (self.infra / name).write_text("services: {}\n", encoding="utf-8")
        self.runtime, self.compose, self.banner = runtime, list(compose), banner
        self.results = list(compose_results)
        self.compose_calls, self.probe_calls, self.events = [], [], []
        self.reachable_v, self.ps_attached = reachable, ps_attached
        # the field case: podman-compose made the network for project `infrastructure`
        self.net_labels = ({"io.podman.compose.project": "infrastructure"}
                           if net_labels is None else net_labels)
        self.started, self.cdi = [], []
        self.ledger = Ledger()
        self.plan = isu.Step5Plan(
            runtime=runtime, has_gpu=has_gpu, gpu_vendor=gpu_vendor, infra_dir=self.infra,
            compose_file=self.compose_file, embed_config={}, services_to_start=[],
            services_to_recreate=["code_embed"], recreate_for_rebuild=["code_embed"],
            build_services=["code_embed"], args=argparse.Namespace(update=False),
            detected={}, deferral_report=self.ledger, install_root=tmp)

    # -- seams ---------------------------------------------------------------
    def compose_run(self, argv, **kw):
        self.compose_calls.append(list(argv))
        rc, err = self.results.pop(0)
        return _cp(argv, rc, "", err)

    def run(self, argv, **kw):
        self.probe_calls.append(list(argv))
        if argv[-1] == "version":
            return _cp(argv, 0, "", self.banner)
        if argv[1:3] == ["network", "inspect"]:
            return _cp(argv, 0, json.dumps(self.net_labels))
        if argv[1] == "ps" and any(a.startswith("network=") for a in argv):
            return _cp(argv, 0, self.ps_attached)
        if argv[1:3] == ["network", "rm"]:
            return _cp(argv)
        if argv[1] == "inspect":  # the provider-mismatch label read: unreadable here
            return _cp(argv, 125, "", "no such container")
        raise AssertionError(f"unexpected probe {argv}")

    def hooks(self, **over):
        h = dict(
            log_event=lambda *a, **k: self.events.append((a, k)),
            reachable=lambda rt: self.reachable_v,
            heal_podman=lambda: (self.started.append("podman"),
                                 cp.HealResult(False, ["systemctl --user restart podman.socket"],
                                               "restart failed", cr.CID_SOCKET_HEAL_FAILED))[1],
            try_start_docker=lambda: (False, "n/a"),
            emit_podman_start_failed=lambda report, detail: report.add_entry(
                type("E", (), {"condition_id": "podman_daemon_start_failed"})()),
            get_compose_command=lambda rt: list(self.compose),
            write_infra_env=lambda cfg: None,
            compose_subst_env=lambda cfg: {},
            gpu_tool_live=lambda tool, args: False,
            ensure_cdi=lambda: self.cdi.append(1),
            run=self.run, compose_run=self.compose_run,
            system=lambda: "Linux",
            socket_status=lambda rt: cp.SocketStatus(cp.SOCKET_OK),
        )
        h.update(over)
        return isu.Step5Hooks(**h)

    def go(self, **over):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            outcome = isu.compose_up_step(self.plan, self.hooks(**over))
        return outcome, buf.getvalue()


def test_success_argv_carries_the_full_f_chain_and_project(tmp_path):
    w = World(tmp_path)
    outcome, out = w.go()
    assert outcome == isu.OK and "  OK" in out
    argv = w.compose_calls[0]
    assert argv[:4] == ["podman", "compose", "-f", str(w.compose_file)]
    assert ["-p", "infrastructure"] == argv[argv.index("-p"):argv.index("-p") + 2]
    assert "--build" in argv and "--force-recreate" in argv and argv[-1] == "code_embed"


def test_provider_picks_the_overlay_docker_compose_delegate(tmp_path):
    w = World(tmp_path, banner=BANNER_DC)
    _, out = w.go()
    argv = w.compose_calls[0]
    assert str(w.infra / "docker-compose.gpu.yml") in argv
    assert str(w.infra / "podman-compose.gpu.yml") not in argv
    assert "docker-compose" in out and w.cdi == [1]  # podman still needs the CDI spec


def test_provider_picks_the_overlay_podman_compose_delegate(tmp_path):
    w = World(tmp_path, banner=BANNER_PC)
    w.go()
    assert str(w.infra / "podman-compose.gpu.yml") in w.compose_calls[0]


def _printed(argv) -> str:
    """``argv`` as VCO prints it for the user's shell (PowerShell on Windows)."""
    if os.name == "nt":
        return " ".join(f"'{arg}'" for arg in argv)
    return shlex.join(argv)


def test_failure_prints_the_exact_manual_command_and_a_typed_cause(tmp_path):
    w = World(tmp_path, compose_results=((1, CORPUS["podman_name_conflict_known_container"]),))
    outcome, out = w.go()
    assert outcome == isu.FAIL
    assert _printed(w.compose_calls[0]) in out
    assert "not running" not in out.lower()
    assert "was not created by this compose" in out


def test_network_label_with_nothing_attached_self_heals_and_retries(tmp_path):
    w = World(tmp_path, compose_results=((1, CORPUS["field_2026_09_29_network_label"]), (0, "")))
    outcome, out = w.go()
    assert outcome == isu.OK
    assert ["podman", "network", "rm", "infrastructure_default"] in w.probe_calls
    # v0.2.101: this World is a podman host whose only compose delegates to
    # docker-compose with the GPU overlay selected, so the no-CDI-tool row is
    # EXPECTED here (the post-start probe itself answers unknown → nothing).
    assert len(w.compose_calls) == 2 and w.ledger.cids == ["compose_gpu_device_missing"]


def test_network_label_with_attached_containers_is_ledgered_and_left(tmp_path):
    w = World(tmp_path, compose_results=((1, CORPUS["field_2026_09_29_network_label"]),),
              ps_attached="abc123def456\n")
    outcome, _ = w.go()
    assert outcome == isu.FAIL
    assert not any(c[1:3] == ["network", "rm"] for c in w.probe_calls)
    assert cr.CID_NETWORK_LABEL_ATTACHED in w.ledger.cids


def test_network_label_on_a_foreign_network_is_ledgered_and_left(tmp_path):
    """W1R-01 end to end: nothing attached, but the network's own labels do
    not name this project (hand-made) → never removed, one ledger row."""
    w = World(tmp_path, compose_results=((1, CORPUS["field_2026_09_29_network_label"]),),
              net_labels={})
    outcome, _ = w.go()
    assert outcome == isu.FAIL and len(w.compose_calls) == 1
    assert not any(c[1:3] == ["network", "rm"] for c in w.probe_calls)
    # + the hard-stop row the exit-path flush writes (v0.2.100 AD-9); the
    # v0.2.101 no-CDI-tool row lands first (podman + docker-compose delegate
    # + GPU overlay — see the sibling test above).
    assert w.ledger.cids == ["compose_gpu_device_missing",
                             cr.CID_NETWORK_LABEL_ATTACHED, "services_compose_up_failed"]


def test_socket_error_with_a_healthy_socket_is_one_attempt_and_no_heal_event(tmp_path):
    """W1R-04 end to end: the socket compose named is fine → no "healed"
    retry loop, no `heal` install event, no ledger row."""
    w = World(tmp_path, compose_results=((1, CORPUS["field_2026_09_29_socket_file_missing"]),))
    outcome, _ = w.go(heal=lambda f, **k: cr.heal(
        f, socket_heal=lambda: cp.heal_socket("podman", status=cp.SocketStatus(cp.SOCKET_OK)),
        **k))
    assert outcome == isu.FAIL and len(w.compose_calls) == 1
    assert not any(a and a[1] == "heal" for a, _k in w.events)
    assert cr.CID_SOCKET_HEAL_FAILED not in w.ledger.cids


def test_build_flag_rejected_retries_once_and_warns_with_the_full_command(tmp_path, monkeypatch):
    w = World(tmp_path, compose_results=((1, CORPUS["podman_compose_rejects_build"]), (0, "")))
    from vco_lib import compose_env
    real = compose_env.manual_compose_command
    formatted = []
    def spy(*args, **kwargs):
        rendered = real(*args, **kwargs)
        formatted.append((rendered, dict(kwargs)))
        return rendered
    monkeypatch.setattr(compose_env, "manual_compose_command", spy)
    outcome, out = w.go()
    assert outcome == isu.OK
    assert "--build" not in w.compose_calls[1]
    assert "NOT rebuilt" in out
    assert _printed(w.compose_calls[0]) in out  # the full argv, WITH --build
    assert any("--build" in command and command in out and kwargs.get("cwd") == w.infra
               for command, kwargs in formatted)


def test_real_build_failure_is_surfaced_not_silently_retried(tmp_path):
    w = World(tmp_path, compose_results=((1, CORPUS["buildkit_failed_to_solve"]),))
    outcome, out = w.go()
    assert outcome == isu.FAIL and len(w.compose_calls) == 1
    assert "failed to solve" in out
    assert "does not accept `--build`" not in out


def test_update_with_services_answering_continues_and_keeps_first_stderr(tmp_path):
    w = World(tmp_path, compose_results=((1, CORPUS["field_2026_09_29_network_label"]),
                                         (1, "Error: something else\n")))
    w.plan.args = argparse.Namespace(update=True)
    w.plan.detected = {"weaviate_url": "http://w", "ollama_url": "http://o",
                       "code_embed_url": "http://c"}
    outcome, out = w.go()
    assert outcome == isu.CONTINUE
    row = [e for e in w.ledger.entries if e.condition_id == "services_compose_up_failed"][0]
    assert "incorrect label" in row.detected  # the FIRST stderr, not the retry's
    assert "After recovery, compose failed again" in out


def test_preflight_heals_a_vanished_socket_file(tmp_path):
    w = World(tmp_path, reachable=False)
    status = cp.SocketStatus(cp.SOCKET_UNIT_ACTIVE_FILE_MISSING,
                             "/run/user/1000/podman/podman.sock", "podman.socket")
    outcome, out = w.go(socket_status=lambda rt: status,
                        heal_podman=lambda: (w.started.append("p"), cp.HealResult(True, [], "ok"))[1])
    assert w.started == ["p"] and outcome == isu.OK
    assert "/run/user/1000/podman/podman.sock" in out
    assert "not running" not in out.lower()


def test_preflight_socket_heal_failure_is_ledgered(tmp_path):
    w = World(tmp_path, reachable=False)
    status = cp.SocketStatus(cp.SOCKET_UNIT_ACTIVE_FILE_MISSING, "/s", "podman.socket")
    w.go(socket_status=lambda rt: status)
    assert cr.CID_SOCKET_HEAL_FAILED in w.ledger.cids


def test_preflight_leaves_a_reachable_runtime_alone(tmp_path):
    w = World(tmp_path, reachable=True)
    w.go(socket_status=lambda rt: (_ for _ in ()).throw(AssertionError("no probe")))
    assert w.started == []


def test_timeout_fails(tmp_path):
    w = World(tmp_path)

    def boom(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)
    outcome, out = w.go(compose_run=boom)
    assert outcome == isu.FAIL and "timed out" in out


def test_compose_timeout_env():
    assert isu.compose_timeout_s({}) == 900
    assert isu.compose_timeout_s({"VCT_INSTALL_DOCKER_TIMEOUT": "30"}) == 60
    assert isu.compose_timeout_s({"VCT_INSTALL_DOCKER_TIMEOUT": "1800"}) == 1800
    assert isu.compose_timeout_s({"VCT_INSTALL_DOCKER_TIMEOUT": "x"}) == 900


# ── W1R-03 / W1R-09 / W1R-10 (v0.2.100 WP-12) ──────────────────────────────


def test_w1r03_socket_row_names_only_what_actually_ran(tmp_path):
    """The REAL HealResult reaches the ledger: a heal that refused on
    uncertainty ran nothing, so the row must not claim a restart."""
    w = World(tmp_path, reachable=False)
    status = cp.SocketStatus(cp.SOCKET_UNIT_ACTIVE_FILE_MISSING, "/s", "podman.socket")
    w.go(socket_status=lambda rt: status,
         heal_podman=lambda: cp.HealResult(False, [], "socket state unknown — no action",
                                           cr.CID_SOCKET_HEAL_FAILED))
    row = next(e for e in w.ledger.entries if e.condition_id == cr.CID_SOCKET_HEAL_FAILED)
    assert "no repair" in row.detected and "restart" not in row.detected


def test_w1r03_rerun_command_is_update_only_for_an_update(tmp_path):
    for update, want in ((False, "python install.py\n"), (True, "python install.py --update")):
        (tmp_path / str(update)).mkdir()
        w = World(tmp_path / str(update), reachable=False)
        w.plan.args = argparse.Namespace(update=update)
        w.go(socket_status=lambda rt: cp.SocketStatus(cp.SOCKET_UNIT_ACTIVE_FILE_MISSING, "/s",
                                                      "podman.socket"))
        row = next(e for e in w.ledger.entries if e.condition_id == cr.CID_SOCKET_HEAL_FAILED)
        assert want in row.command_to_apply + "\n", (update, row.command_to_apply)


def test_w1r09_unreachable_podman_shows_the_real_reason_not_ok(tmp_path):
    w = World(tmp_path, reachable=False)
    real = w.run

    def run(argv, **k):
        if argv[1:] == ["info"]:
            return _cp(argv, 125, "", "Error: database storage mismatch")
        return real(argv, **k)

    _, out = w.go(run=run, socket_status=lambda rt: cp.SocketStatus(cp.SOCKET_OK),
                  heal_podman=lambda: cp.HealResult(False, [], "nothing to heal"))
    assert "(ok)" not in out and "database storage mismatch" in out


def test_w1r10_manual_command_is_the_last_argv_after_a_build_drop(tmp_path, monkeypatch):
    w = World(tmp_path, compose_results=((1, CORPUS["cobra_unknown_build_flag"]),
                                         (1, "Error: something else entirely\n")))
    from vco_lib import compose_env
    real = compose_env.manual_compose_command
    formatted = []
    def spy(*args, **kwargs):
        rendered = real(*args, **kwargs)
        formatted.append((rendered, dict(kwargs)))
        return rendered
    monkeypatch.setattr(compose_env, "manual_compose_command", spy)
    outcome, out = w.go()
    assert outcome == isu.FAIL and "--build" not in w.compose_calls[-1]
    manual = out.split("Try starting manually:")[1].splitlines()[1].strip()
    assert "--build" not in manual and "compose" in manual
    assert formatted[-1][0] == manual
    assert formatted[-1][1].get("cwd") == w.infra


def test_manual_rebuild_recipe_names_the_infra_folder(tmp_path):
    from vco_lib.compose_env import manual_compose_command

    w = World(tmp_path, compose_results=((1, CORPUS["podman_compose_rejects_build"]), (0, "")))
    outcome, out = w.go()
    assert outcome == isu.OK and len(w.compose_calls) == 2
    expected = manual_compose_command(w.compose_calls[0], cwd=w.infra)
    assert f"    {expected}" in out.splitlines()


def test_manual_last_recipe_names_the_infra_folder(tmp_path):
    from vco_lib.compose_env import manual_compose_command

    w = World(tmp_path, compose_results=((1, CORPUS["cobra_unknown_build_flag"]),
                                         (1, "Error: something else entirely\n")))
    outcome, out = w.go()
    assert outcome == isu.FAIL and "--build" in w.compose_calls[0]
    assert "--build" not in w.compose_calls[-1]
    expected = manual_compose_command(w.compose_calls[-1], cwd=w.infra)
    manual_line = out.split("Try starting manually:")[1].splitlines()[1]
    assert manual_line == f"    {expected}"
