# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The scanner refuses a command that would print a stored secret (A-019).

Two tables, through the real entry point (``bash_security.check_command``):
commands that print a value are refused with a hint that names what to run
instead; the ordinary uses of the same tools pass. The second table is the
measurement of false positives: the shipped docs' and scripts' own commands
are scanned too.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "templates" / "scripts"))

import bash_security  # noqa: E402  # pyright: ignore[reportMissingImports]

R = ".claude/scripts/vct_secrets_resolve.sh"
R1 = r".\.claude\scripts\vct_secrets_resolve.ps1"
HUB = "http://127.0.0.1:7700/api/v1/projects/p1"
AUTH = '-H "Authorization: Bearer $(cat ~/.vct/hub.token.p1)"'
GET = "from vco_lib.agent_secrets import get"

PRINTS_BASH = [
    # the bare resolver, however it is started
    f"{R} . github_pat",
    f"bash {R} /p github_pat",
    f"cd /p && timeout 20 bash {R} . github_pat 2>/dev/null",
    f"{R} --shared-only . openai_api_key",
    f"{R} resolve-many . A B",
    '"/opt/v co/templates/scripts/vct_secrets_resolve.sh" "$PWD" github_pat',
    f"FOO=1 {R} . k; echo done",
    f"if {R} . k; then echo yes; fi",
    f"bash -c '{R} . github_pat'",
    f'bash -lc "cd /p && {R} . github_pat"',
    f"bash <<'EOF'\n{R} . github_pat\nEOF",
    # vct get
    "vct get --key github_pat",
    "vct get --key github_pat --trusted",
    "~/.vct-secrets/vct get --project p --key K --trusted",
    "bash tools/vct-secrets/vct get --key K --trusted",
    "vct exec --secret K=TOK -- env",
    "vct exec --secret K=T -- sh -c 'echo $T'",
    # through a filter that repeats it
    "vct get --key K --trusted | head -c 8",
    "vct get --key K --trusted|base64",
    "vct get --key K --trusted | tr -d '\\n' | sed 's/a/b/'",
    "vct get --key K --trusted | tee /tmp/x",
    "vct get --key K --trusted >&2",
    "vct get --key K --trusted > /dev/stderr",
    # through a variable or a substitution
    f"X=$({R} . k); echo $X",
    f'X="$({R} . k)" && printf "%s\\n" "${{X:0:6}}"',
    f"echo $({R} . k)",
    f"echo `{R} . k`",
    f"export X=$({R} . k)\nY=$X\necho \"value: $Y\"",
    f"cat <<EOF\nT=$({R} . k)\nEOF",
    f"cat <<< \"$({R} . k)\"",
    f"cat <({R} . k)",
    "vct get --key K --trusted | while read -r l; do echo \"$l\"; done",
    f"{{ {R} . k; }} | cat",
    f"( {R} . k )",
    # the file store
    "cat ~/.vct-secrets/shared/github_pat",
    "cat $HOME/.vct-secrets/shared/github_pat",
    'cat "${HOME}/.vct-secrets/projects/demo/K"',
    "cat /home/someone/.vct-secrets/shared/K | head -c 20",
    "head -c 10 ~/.vct-secrets/shared/K",
    "tail -n1 /Users/x/.vct-secrets/shared/K",
    "xxd ~/.vct-secrets/shared/K",
    "base64 -w0 ~/.vct-secrets/shared/K",
    "grep -r ghp_ ~/.vct-secrets",
    "grep . ~/.vct-secrets/shared/*",
    "awk 1 ~/.vct-secrets/shared/K",
    "sed -n 1p ~/.vct-secrets/shared/K",
    "cat < ~/.vct-secrets/shared/K",
    "tr -d '\\n' < ~/.vct-secrets/shared/K",
    'echo "$(<~/.vct-secrets/shared/K)"',
    "D=~/.vct-secrets/shared; cat $D/github_pat",
    "cd ~/.vct-secrets/shared && cat github_pat",
    'for f in ~/.vct-secrets/shared/*; do echo "$f"; cat "$f"; done',
    "find ~/.vct-secrets -type f -exec cat {} \\;",
    "ls ~/.vct-secrets/shared/* | xargs cat",
    "cat /c/Users/x/.vct-secrets/shared/K",
    "cat 'C:\\Users\\x\\.vct-secrets\\shared\\K'",
    "powershell -Command \"Get-Content ~/.vct-secrets/shared/K\"",
    # the hub's /env dump
    f"curl -s {AUTH} {HUB}/env",
    f"curl -s {AUTH} '{HUB}/env?key=github_pat'",
    f"curl -s {AUTH} {HUB}/env | jq .",
    f"curl -s {AUTH} {HUB}/env | jq -r '.github_pat'",
    f'U={HUB}/env; curl -s "$U"',
    f"wget -qO- {HUB}/env",
    f"http GET {HUB}/env",
    # git's credential protocol answers password=<token>
    "printf 'protocol=https\\nhost=github.com\\n\\n' | git credential fill",
    "git -c credential.helper=x credential fill <<< 'host=github.com'",
    "echo host=github.com | git credential-store get",
    "printf 'host=github.com\\n\\n' | ~/vco/tools/vct-secrets/git-credential-vct get",
    "printf 'host=github.com\\n\\n' | bash tools/vct-secrets/git-credential-vct get 2>/dev/null",
    "printf 'host=github.com\\n\\n' | git credential fill | grep password",
    "C=$(git credential fill < q); echo \"$C\"",
    # the NAMES of store files, handed to something that opens them
    "ls ~/.vct-secrets/shared | while read f; do cat \"$f\"; done",
    "find ~/.vct-secrets -type f | while IFS= read -r f; do head -c 9 \"$f\"; done",
    "for f in $(find ~/.vct-secrets -type f); do cat $f; done",
    "F=$(ls ~/.vct-secrets/shared/*); cat $F",
    "cat $(find ~/.vct-secrets -type f)",
    "mapfile -t F < <(find ~/.vct-secrets -type f); cat \"${F[@]}\"",
    "find ~/.vct-secrets -type f -exec sh -c 'cat \"$1\"' _ {} \\;",
    "find ~/.vct-secrets -type f -exec sh -c 'for f in \"$@\"; do cat \"$f\"; done' _ {} +",
    "find ~/.vct-secrets -type f -exec env cat {} +",
    "find ~/.vct-secrets -type f -print0 | xargs -0 -I{} sh -c 'cat {}'",
    "xargs cat < <(find ~/.vct-secrets -type f)",
    "cd ~/.vct-secrets/shared; for f in *; do cat \"$f\"; done",
    "cd ~/.vct-secrets/shared && ls | xargs cat",
    # python
    f"python -c '{GET}; print(get(\"github_pat\"))'",
    f"python3 -c \"{GET} as g; v = g('K', project='/p').strip(); print(f'v={{v}}')\"",
    f"python - <<'EOF'\n{GET}\nimport sys\nsys.stdout.write(get('K'))\nEOF",
    "python -c 'from vco_lib import agent_secrets as a, agent_secrets; print(agent_secrets.get(\"K\")[:4])'",
    "python -c 'import vco_lib.agent_secrets as s; print(s.get(\"K\"))'",
    "python -c 'import os; print(open(os.path.expanduser(\"~/.vct-secrets/shared/K\")).read())'",
]

PRINTS_PS = [
    f"{R1} . github_pat",
    f"& '{R1}' $PWD github_pat",
    '& "C:\\v co\\templates\\scripts\\vct_secrets_resolve.ps1" . github_pat',
    f"powershell.exe -NoProfile -File {R1} . github_pat",
    f"$x = & {R1} . k; Write-Host $x",
    f"$x = & {R1} . k; $x",
    f"$x = & {R1} . k\n\"value $x\"",
    f"Write-Output (& {R1} . k)",
    f"({R1} . k).Trim()",
    f"if ($true) {{ {R1} . k }}",
    f"{R1} . k | ForEach-Object {{ $_ }}",
    f"{R1} . k | Out-String",
    r"Get-Content ~\.vct-secrets\shared\github_pat",
    r"Get-Content -Raw -Path $HOME\.vct-secrets\shared\github_pat",
    r"gc $env:USERPROFILE\.vct-secrets\shared\github_pat",
    r'type "C:\Users\x\.vct-secrets\projects\p\K"',
    r"Select-String -Path ~\.vct-secrets\shared\K -Pattern .",
    r"[IO.File]::ReadAllText('C:\Users\x\.vct-secrets\shared\K')",
    r'cmd /c "type %USERPROFILE%\.vct-secrets\shared\K"',
    r"cmd /c type %USERPROFILE%\.vct-secrets\shared\K",
    r"Get-ChildItem ~\.vct-secrets\shared | Get-Content",
    r"gci ~\.vct-secrets\shared -Recurse | gc",
    r"gci ~\.vct-secrets\shared | Where-Object Name -like 'git*' | Get-Content -Raw",
    r"gci ~\.vct-secrets\shared | Select-String .",
    r"foreach ($f in gci ~\.vct-secrets\shared) { Get-Content $f }",
    r"foreach ($f in (Get-ChildItem ~\.vct-secrets\shared)) { gc $f.FullName }",
    r"gc (gci ~\.vct-secrets\shared)",
    r"(gci ~\.vct-secrets\shared) | gc",
    r"gci ~\.vct-secrets\shared | % { Get-Content $_.FullName }",
    r"$files = gci ~\.vct-secrets\shared; gc $files",
    r"$files = gci ~\.vct-secrets\shared; $files | gc",
    "'host=github.com' | git credential fill",
    f"Invoke-RestMethod -Headers $h {HUB}/env",
    f"irm {HUB}/env?key=github_pat | ConvertTo-Json",
    "bash tools/vct-secrets/vct get --key K --trusted",
]

ENV_SEARCH = [
    ("bash", "env | grep 'TOKEN'"),
    ("bash", 'env | grep -i "api_key"'),
    ("bash", "printenv | grep -E '(SECRET|PASS)'"),
    ("bash", "env|sort|grep 'TOKEN'"),
    ("bash", "export -p | grep 'TOKEN'"),
    ("bash", "env | awk '/TOKEN/'"),
    ("bash", "set | grep 'CREDENTIAL'"),
    ("powershell", "Get-ChildItem env: | Where-Object Name -match 'TOKEN'"),
    ("powershell", "gci env: | ? { $_.Name -like '*KEY*' }"),
    ("powershell", "dir env: | Select-String \"SECRET\""),
    ("powershell", "ls env:\\ | sls 'TOKEN'"),
    ("powershell", "[Environment]::GetEnvironmentVariables() | Out-String | sls 'PASS'"),
    ("powershell", "cmd /c set | findstr 'TOKEN'"),
]

ALLOWED_BASH = [
    # capture
    f'T=$({R} "$PWD" github_pat)',
    f"export VERCEL_TOKEN=$({R} . vercel_token) && ./node_modules/.bin/vercel deploy --prod --yes",
    f"X=$({R} . k 2>/dev/null) || echo missing",
    f'X=$({R} . k); [ -n "$X" ] && echo "set, ${{#X}} chars"',
    f'X=$({R} . k); echo "${{X:+present}}"',
    f'X=$({R} . k); if [ -z "$X" ]; then echo empty; fi; unset X; echo $X2',
    "T=$(vct get --key K --trusted); test -n \"$T\"; echo $?",
    "GH_TOKEN=$(vct get --key github_pat --trusted) gh api user",
    "T=$(cat ~/.vct-secrets/shared/github_pat); curl -s -o /dev/null -w '%{http_code}' -H \"x: $T\" https://api.example.com",
    "X=$(vct get --key K --trusted | tr -d '\\n')",
    "X=$(bash -c 'vct get --key K --trusted')",
    # a pipe into a program that does not echo
    f"{R} . github_pat | gh auth login --with-token",
    f"{R} . k | wc -c",
    f"{R} . k | tr -d '\\n' | sha256sum",
    f"{R} . k > /dev/null && echo resolves",
    f"{R} . k >/dev/null 2>&1; echo $?",
    f"{R} . k &> /dev/null",
    "vct get --key K --trusted | grep -q ghp_ && echo classic",
    "printf %s \"$(vct get --key K --trusted)\" | podman login -u me --password-stdin ghcr.io",
    "gh auth login --with-token <<< \"$(vct get --key K --trusted)\"",
    f"{R} resolve-many . A B | cut -d= -f1",
    f"{R} resolve-many . A B | sed 's/=.*/=<set>/'",
    # the name-level verbs
    "vct list", "vct list --project p", "vct can-read --key K && echo yes",
    "vct resolve --key K", "vct doctor", "vct get --help", "vct version",
    f"{R} resolve-project /p", f"{R} --help", f"bash -n {R}",
    "vct exec --project p --secret K=GH -- gh api user",
    "vct exec --secret K=TOK -- sh -c 'curl -s -o /dev/null -u x: https://example.com'",
    "printf %s \"$NEW\" | vct set --shared --key K",
    "python -c 'from vco_lib.agent_secrets import exec_with_secrets as x; x([\"gh\",\"api\",\"user\"], secrets={\"K\": \"GH_TOKEN\"})'",
    f"python -c '{GET}; print(bool(get(\"K\")))'",
    f"python -c '{GET}; v = get(\"K\"); print(len(v)); print(\"ok\" if v else \"no\")'",
    "python -c 'from vco_lib.agent_secrets import is_present; print(is_present(\"K\"))'",
    "python -m vco_lib.agent_secrets github_pat",
    # the store, without its values
    "ls -la ~/.vct-secrets/shared", "ls ~/.vct-secrets/shared | sort",
    "stat -c %a ~/.vct-secrets/shared/K", "test -f ~/.vct-secrets/shared/K && echo there",
    "chmod 600 ~/.vct-secrets/shared/K", "wc -c ~/.vct-secrets/shared/K",
    "find ~/.vct-secrets -type f", "find ~/.vct-secrets -name '*.md' -newer x | head",
    "grep -rl ghp_ ~/.vct-secrets", "echo ~/.vct-secrets/shared/K",
    "cat ~/.vct-secrets/shared/_README.md", "tail -5 ~/.vct-secrets/audit.log",
    "head -40 ~/.vct-secrets/vct", "cat ~/.vct-secrets/lib/secret_shape.sh",
    "cd ~/.vct-secrets && ls", "cd ~/.vct-secrets/shared; cd /p; cat README.md",
    # the hub, by name
    f"curl -s {AUTH} '{HUB}/env/presence?key=K'",
    f"curl -s {AUTH} {HUB}/config", f"curl -s {HUB}/environments",
    f"curl -s {AUTH} {HUB}/env | jq 'keys'", f"curl -s {AUTH} {HUB}/env | jq -r 'keys[]'",
    f"curl -s -o /dev/null -w '%{{http_code}}' {AUTH} {HUB}/env",
    f"curl -so /dev/null {HUB}/env", f"curl -I {HUB}/env",
    # git's credential protocol, not shown
    "printf 'host=github.com\\n\\n' | git credential fill | grep -v '^password='",
    "printf 'host=github.com\\n\\n' | git credential fill | sed 's/password=.*/password=<set>/'",
    "printf 'host=github.com\\n\\n' | git credential fill | grep -c password",
    "C=$(printf 'host=github.com\\n\\n' | git credential fill); test -n \"$C\" && echo found",
    "git credential fill < q | git credential approve", "git credential reject < q",
    "printf 'host=github.com\\n\\n' | tools/vct-secrets/git-credential-vct get > /dev/null",
    "tools/vct-secrets/git-credential-vct store < q", "git fetch origin; git push",
    "git config --get credential.helper", "bash -n tools/vct-secrets/git-credential-vct",
    "git commit -m 'git credential fill prints the token'", "git log --grep credential",
    # names of store files, not opened
    "ls ~/.vct-secrets/shared | while read f; do echo \"$f\"; done",
    "for k in $(ls ~/.vct-secrets/shared); do vct can-read --key \"$k\" && echo \"$k\"; done",
    "for k in $(ls ~/.vct-secrets/shared); do grep -rn \"$k\" docs; done",
    "ls ~/.vct-secrets/shared | cat", "N=$(ls ~/.vct-secrets/shared | wc -l); echo $N",
    "find ~/.vct-secrets -type f -exec chmod 600 {} +",
    "find ~/.vct-secrets -type f -exec stat -c '%a %n' {} \\;",
    "find ~/.vct-secrets -type f | xargs ls -l", "cat <(ls ~/.vct-secrets/shared)",
    "find . -name '*.md' -not -path '*/.vct-secrets/*' | xargs cat",
    "for f in docs/*.md; do cat \"$f\"; done; ls ~/.vct-secrets/shared",
    # git's helper and the resolver's own files as text
    "printf 'protocol=https\\nhost=github.com\\n\\n' | git credential fill >/dev/null",
    "git config --global credential.https://github.com.helper \"!'/v/tools/vct-secrets/git-credential-vct'\"",
    "git push origin HEAD",
    f"cat {R}", f"grep -n 'resolve-many' {R}", "sed -n 1,40p tools/vct-secrets/vct",
    "git diff -- templates/scripts/vct_secrets_resolve.sh", f"shellcheck {R}",
    "grep -rn 'vct get' docs/", "grep -rn '.vct-secrets/shared/github_pat' docs templates",
    "grep -oE '~/.vct-secrets/shared/x' log.txt",
    "rg -n \"~/.vct-secrets/shared\" .", "git grep -n 'projects/{id}/env' | head",
    "bash tools/vct-secrets/tests/test_vct.sh", "pytest -q tests/test_agent_secrets.py",
    # prose
    "git commit -m 'docs: never run vct get --key K, or cat ~/.vct-secrets/shared/K'",
    "git commit -m \"env | grep 'TOKEN' is refused\"",
    f"cat > notes.md <<'EOF'\nRun {R} . k and then cat ~/.vct-secrets/shared/K\nEOF",
    f"cat >> notes.md <<EOF\nthe {R} . k command\nEOF",
    f"echo 'run {R} . github_pat to read it'",
    "gh pr create --title x --body \"$(cat <<'EOF'\nvct get prints; env | grep 'TOKEN' too\nEOF\n)\"",
    # environment, without a secret search
    "env | grep PATH", "env | sort | head", "set -euo pipefail; cat a | grep 'TOKEN'",
    "export A=1; cat f | grep 'KEY'", "env FOO=1 cat f | grep 'TOKEN'",
    "printenv HOME | grep 'KEY'",
    "env | grep -i 'VCT_' | grep -iv \"token\\|key\" | head",
    "env | grep -E 'GITHUB|TOKEN' | sed 's/=.*/=<set>/'", "env | grep -c 'TOKEN'",
    "cat ~/.vct-secrets/my-wrapper.sh",
    f"python -c '{GET}; import json; k = get(\"K\"); d = json.loads(\"{{}}\"); print(d.get(\"a\"), d[\"b\"].get(\"c\"))'",
    "case $1 in a) echo x;; b|c) vct list;; esac", "for i in 1 2 3; do echo $i; done | cat",
    "echo $((1 << 3)); echo ${X:-~/.vct-secrets}",
]

ALLOWED_PS = [
    f"$env:VERCEL_TOKEN = (& {R1} . vercel_token); .\\node_modules\\.bin\\vercel deploy --prod --yes",
    f"$t = & {R1} $PWD github_pat; if ($t) {{ 'set' }}",
    f"$t = & {R1} . k; $t.Length",
    f"$t = & {R1} . k; if (-not $t) {{ Write-Host 'missing' }}",
    f"$null = & {R1} . k",
    f"& {R1} . k | Out-Null",
    f"& {R1} . k > $null",
    f"& {R1} . github_pat | gh auth login --with-token",
    f"({R1} . k).Length",
    f"{R1} resolve-project C:\\p",
    f"Get-Content {R1}",
    r"Get-ChildItem ~\.vct-secrets\shared", r"Test-Path ~\.vct-secrets\shared\K",
    r"Get-Content ~\.vct-secrets\shared\_README.md",
    r"$env:T = Get-Content ~\.vct-secrets\shared\K",
    r"gci ~\.vct-secrets\shared | Select-Object Name, Length",
    r"gci ~\.vct-secrets\shared | % { $_.Name }", r"(gci ~\.vct-secrets\shared).Count",
    r"foreach ($f in gci ~\.vct-secrets\shared) { Write-Host $f.Name }",
    r"gci docs | Get-Content", r"foreach ($f in gci docs) { gc $f }", r"gc (gci docs\*.md)",
    r"Select-String -Path docs\*.md -Pattern 'vct get'",
    f"$r = Invoke-RestMethod {HUB}/config; $r",
    f"Invoke-RestMethod '{HUB}/env/presence?key=K'",
    "git commit -m \"gci env: | sls 'TOKEN' is refused\"",
    "Get-ChildItem env: | Sort-Object Name", "gci env:PATH",
    "Get-ChildItem . | Where-Object Name -match 'KEY'",
]


@pytest.mark.parametrize("cmd", PRINTS_BASH)
def test_bash_that_prints_a_value_is_refused(cmd):
    safe, reason = bash_security.check_command(cmd)
    assert not safe
    assert "secret_value_to_stdout" in reason or "secret_var_expansion" in reason, reason
    assert "exec_with_secrets" in reason and "vct exec" in reason


@pytest.mark.parametrize("cmd", PRINTS_PS)
def test_powershell_that_prints_a_value_is_refused(cmd):
    safe, reason = bash_security.check_command(cmd, shell="powershell")
    assert not safe and "secret_value_to_stdout" in reason, (cmd, reason)


@pytest.mark.parametrize("shell,cmd", ENV_SEARCH)
def test_a_quoted_environment_search_is_refused(shell, cmd):
    safe, reason = bash_security.check_command(cmd, shell=shell)
    assert not safe and "env_grep_secrets" in reason, (cmd, reason)


@pytest.mark.parametrize("cmd", ALLOWED_BASH)
def test_ordinary_bash_passes(cmd):
    assert bash_security.check_command(cmd) == (True, "")


@pytest.mark.parametrize("cmd", ALLOWED_PS)
def test_ordinary_powershell_passes(cmd):
    assert bash_security.check_command(cmd, shell="powershell") == (True, "")


def test_every_command_the_hint_names_passes():
    """The hint is shipped text an agent copies."""
    hint = bash_security._REMEDIATION_HINT
    commands = re.findall(r"^    (\S.*)$", hint, re.MULTILINE)
    assert len(commands) >= 3
    for cmd in commands:
        cmd = cmd.replace("<project_folder>", "/p").replace("<KEY>", "K")
        assert bash_security.check_command(cmd) == (True, ""), cmd


def _shell_blocks():
    for path in [*REPO_ROOT.glob("docs/**/*.md"), *REPO_ROOT.glob("templates/**/*.md"),
                 *REPO_ROOT.glob("templates/*.template"), *REPO_ROOT.glob("*.md"),
                 *REPO_ROOT.glob("tools/vct-secrets/*.md")]:
        if path.name == "CHANGELOG.md":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"```(?:bash|sh|shell|console)\n(.*?)```", text, re.DOTALL):
            yield path.relative_to(REPO_ROOT).as_posix(), m.group(1)


def test_the_shipped_docs_commands_pass():
    """No command block in the shipped docs would be refused as printing a
    secret: what VCO tells an agent to run must be runnable."""
    from vco_lib import secret_read_guard

    blocks = list(_shell_blocks())
    assert len(blocks) > 100
    refused = [(where, secret_read_guard.scan(block)) for where, block in blocks]
    assert [r for r in refused if r[1]] == []


def test_the_shipped_shell_scripts_pass():
    """The repo's own scripts as one command each (an agent pasting or
    `bash -c`-ing one): capture-and-use is what they do."""
    from vco_lib import secret_read_guard

    names = subprocess.run(["git", "ls-files", "*.sh"], cwd=REPO_ROOT, capture_output=True,
                           text=True, check=True).stdout.split()
    refused = {}
    for name in names:
        if "/tests/" in name or name.startswith("tests/"):
            continue
        text = (REPO_ROOT / name).read_text(encoding="utf-8", errors="replace")
        hit = secret_read_guard.scan(text)
        if hit:
            refused[name] = hit
    assert refused == {}


def test_a_long_command_is_judged_quickly():
    """The hook gives the scanner 2 s."""
    from vco_lib import secret_read_guard

    for cmd in (
        "cat > f <<'EOF'\n" + "vct get --key K $(x) `y`\n" * 20000 + "EOF",
        "vct get --key K | " + "cat | " * 20000 + "wc -c",
        "X=$(vct list); " + "echo \"${X} $(date)\"; " * 15000,
        "vct get " + "$(" * 5000,
        "vct get --key K | " + "( " * 40000,
        "vct list; " + "{ " * 40000,
        "vct list; " + "f() (" * 20000,
    ):
        start = time.monotonic()
        secret_read_guard.scan(cmd)
        assert time.monotonic() - start < 2.0, cmd[:40]


@pytest.mark.parametrize("cmd", [
    "vct get --key K >f; " + "X=1 " * 100000,
    "vct get --key K >f; " + "<<A $(a) " * 100000,
    "vct list ~" + "/.vct-secrets" * 100000,
    "vct get --key K >f; X=" + "$X" * 20000 + "; cat " + "$X" * 20000,
], ids=["assignments", "here-docs", "one word", "a variable of itself"])
def test_the_guards_cost_grows_with_the_length_not_its_square(cmd):
    """The scanner runs before every command. CPU time, so a busy machine does
    not count: 10 s to minutes each when it was quadratic, about 2 s now."""
    from vco_lib import secret_read_guard

    start = time.process_time()
    secret_read_guard.scan(cmd)
    assert time.process_time() - start < 8.0


@pytest.mark.parametrize("tok", ["bash -c ", "bash -l ", "ssh -p ", "python -c "])
def test_a_long_run_of_options_is_not_read_again_at_every_word(tok):
    start = time.process_time()
    bash_security.check_command(tok * 24000)
    assert time.process_time() - start < 8.0


def test_a_payload_behind_many_options_is_still_scanned():
    options = " -x" * 40 + " -c 'echo hi'"
    assert bash_security._extract_interp_payloads("bash" + options) == (["echo hi"], [])
    assert bash_security._extract_interp_payloads("su" + options) == (["echo hi"], [])
    assert bash_security._extract_interp_payloads("python3" + options) == ([], ["echo hi"])


def test_a_chain_of_commands_that_run_commands_is_refused_not_followed():
    from vco_lib import secret_read_guard

    assert bash_security.check_command("vct exec -- " * 5 + "true")[0]
    with pytest.raises(RecursionError, match="commands inside commands"):
        secret_read_guard.scan("vct exec -- " * 40 + "true")
    assert not bash_security.check_command("vct exec -- " * 40 + "vct get --key K")[0]


def test_a_variable_still_names_the_file_it_holds_beside_a_huge_one():
    big = "B=" + "x" * 9000 + "; "
    assert not bash_security.check_command(big + "D=~/.vct-secrets/shared; cat $D/k")[0]


def test_a_redirect_before_a_powershell_call_operator_is_judged():
    from vco_lib import secret_read_guard

    assert secret_read_guard.scan("vct get --key K >f; >x & y", "powershell") is None


@pytest.mark.parametrize("cmd", ["env | grep TOKEN", "env | grep 'TO'KEN", 'env | grep TO"KE"N',
                                 "env | grep TO\\KEN"])
def test_a_quoted_secret_name_is_still_a_search(cmd):
    assert not bash_security.check_command(cmd)[0]


def test_a_deeply_nested_powershell_command_is_judged():
    for opener in ("(", "{"):
        cmd = f"{R1} . k; " + opener * 40000
        assert not bash_security.check_command(cmd, shell="powershell")[0]


def test_a_parser_crash_refuses_a_secret_read_and_nothing_else(monkeypatch):
    from vco_lib import secret_read_guard

    def crash(*_a, **_k):
        raise RecursionError

    monkeypatch.setattr(secret_read_guard, "scan", crash)
    safe, reason = bash_security.check_command("X=$(vct get --key K)")
    assert not safe and "could not be parsed" in reason
    assert bash_security.check_command("ls -la")[0]


def test_a_broken_install_refuses_the_read_and_says_so(monkeypatch):
    monkeypatch.setitem(sys.modules, "vco_lib.secret_read_guard", None)
    safe, reason = bash_security.check_command("vct get --key K")
    assert not safe and "broken VCO install" in reason
    assert bash_security.check_command("ls -la")[0]
