"""v0.2.113: the installers' own help names the model runtime VCO ships
(llama.cpp's server), not Ollama, which it stopped running in v0.2.111."""
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("name", ["install.ps1", "install.sh", "first-install.sh",
                                  "first-install.bat", "first-install.command"])
def test_installer_text_does_not_say_ollama(name: str) -> None:
    text = (REPO / name).read_text(encoding="utf-8", errors="replace")
    assert "ollama" not in text.lower()
