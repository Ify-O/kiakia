"""scripts/start.sh gets checked, shell-quoted settings instead of running .env (review ARC-14)."""

import shlex
import subprocess

from kiakia import cli


def test_values_come_back_quoted_so_the_shell_never_runs_them(monkeypatch, capsys, tmp_path):
    marker = tmp_path / "ran"
    nasty = f"pa$(touch {marker})ss`id`'\""
    for name, value in {
        "POSTGRES_USER": "kiakia",
        "POSTGRES_PASSWORD": nasty,
        "POSTGRES_DB": "kiakia",
        "TRIAGE_AGENT": "rules",
        "EMAIL_ADDRESS": "",
        "EMAIL_APP_PASSWORD": "",
        "KIAKIA_DEMO": "0",
    }.items():
        monkeypatch.setenv(name, value)
    assert cli.main(["start-env"]) == 0
    out = capsys.readouterr().out
    assert f"POSTGRES_PASSWORD={shlex.quote(nasty)}" in out
    # Run the output in a real shell, as start.sh does: that is exactly what this test checks.
    script = out + '\nprintf %s "$POSTGRES_PASSWORD"'
    echoed = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", script], capture_output=True, text=True, check=True
    ).stdout
    assert echoed == nasty and not marker.exists()
    assert "KIAKIA_AGENT='free rule-based agent, offline'" in out
