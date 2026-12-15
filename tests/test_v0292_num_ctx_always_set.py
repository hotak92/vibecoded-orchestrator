"""Every embedding request keeps its window; none silently truncates (v0.2.92 R40/R45).

History: an UNSET Ollama ``num_ctx`` meant Ollama's 2048 default, and a longer
input was truncated to it while the request still returned **HTTP 200** with a
real-looking vector. There is no assertion to write against the symptom — a
truncated embedding is indistinguishable from a healthy one once it exists — so
the guard lived at the REQUEST SITE: every ``/api/embed*`` POST had to set
``num_ctx`` and ``truncate: false``.

v0.2.111 (llama.cpp P1): the embedding path speaks the local model server's
``/v1/embeddings``. The window is the server preset's (registry ``context``,
pinned equal to ``chunking.MODEL_TOKEN_LIMITS`` by
tests/test_v02111_local_model_server.py) and llama-server REFUSES an over-long
input — it has no truncate mode. The ratchet therefore moves with the wire:

* NO outbound POST to an Ollama ``/api/embed*`` endpoint may remain on the
  embedding path (the Ollama health probe in ``vco_lib.local_models_ops`` is P6's
  and uses its own ``post_json`` transport, not an embed call);
* every ``/v1/embeddings`` POST builds its body through the ONE builder
  (``embed_request_body`` / ``embeddings_request_body``), whose output is
  executed below so the exemption can never name a function that stopped
  doing the job.

The scanner is the same AST walk as before (round-6 corrections kept: the URL
may be any positional argument; VCO's own code-embed service — an
Ollama-COMPATIBLE receiver with its own window — is out of scope; route
DECLARATIONS are receivers, not callers).
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

SEARCH_ROOTS = ("vco_lib", "claude_mcp_servers", "templates")

#: URL-expression markers of the local model server's embeddings endpoint.
_V1_MARKERS = ("/v1/embeddings", "embeddings_url", "EMBEDDINGS_PATH")
#: Body-expression markers of the ONE builder.
_BUILDER_MARKERS = ("embed_request_body", "embeddings_request_body")


def _post_sites(url_markers: tuple[str, ...]) -> list[tuple[Path, int, str]]:
    """Every OUTBOUND ``*.post(...)`` / ``bounded_post(...)`` whose URL
    argument (any position) contains one of ``url_markers``."""
    sites: list[tuple[Path, int, str]] = []
    for root in SEARCH_ROOTS:
        for py in sorted((REPO_ROOT / root).rglob("*.py")):
            if "/.venv/" in str(py) or "site-packages" in str(py):
                continue
            try:
                tree = ast.parse(py.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:
                continue
            decorators = set()
            for n in ast.walk(tree):
                for dec in getattr(n, "decorator_list", []):
                    for sub in ast.walk(dec):
                        decorators.add(id(sub))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or id(node) in decorators:
                    continue
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else (
                    fn.id if isinstance(fn, ast.Name) else "")
                if not name.endswith("post"):
                    continue
                url = next(
                    (u for u in (ast.unparse(a) for a in node.args)
                     if any(m in u for m in url_markers)),
                    None,
                )
                if url is None:
                    continue
                if "CODE_EMBED" in url.upper():
                    # VCO's own code-embedding service: Ollama-compatible
                    # dialect, its own backend, its own window.
                    continue
                if "openai" in url.lower():
                    # OpenAI's hosted /v1/embeddings — a remote provider with
                    # its own adapter, not the local model server.
                    continue
                sites.append((py, node.lineno, ast.unparse(node)))
    return sites


class EmbedRequestSiteRatchetTests(unittest.TestCase):
    def test_no_ollama_embed_post_is_left_on_the_embedding_path(self) -> None:
        offenders = [
            f"{path.relative_to(REPO_ROOT)}:{line}"
            for path, line, _ in _post_sites(("/api/embed",))
        ]
        self.assertEqual(
            offenders, [],
            "an Ollama /api/embed* POST is back on the embedding path — VCO's "
            "local embeddings are served by llama-server (/v1/embeddings) since "
            "v0.2.111; route the call through vco_lib.local_model_server:\n  "
            + "\n  ".join(offenders),
        )

    def test_every_v1_embeddings_post_uses_the_one_builder(self) -> None:
        offenders = [
            f"{path.relative_to(REPO_ROOT)}:{line}"
            for path, line, call in _post_sites(_V1_MARKERS)
            if not any(m in call for m in _BUILDER_MARKERS)
        ]
        self.assertEqual(
            offenders, [],
            "a /v1/embeddings request builds its own body — build it through "
            "vco_lib.local_models_embed_body.embed_request_body (the ONE home):\n  "
            + "\n  ".join(offenders),
        )

    def test_builder_output_is_the_v1_shape_with_the_served_name(self) -> None:
        """BEHAVIOURAL backing for the builder exemption above."""
        from vco_lib.embedding_providers.local_models import embed_request_body
        from vco_lib.local_model_server.registry import served_name

        body = embed_request_body("qwen3-embedding:0.6b", prompt="x")
        self.assertEqual(body, {"model": served_name("qwen3-embedding:0.6b"), "input": "x"})
        batch = embed_request_body("qwen3-embedding:0.6b", input=["x"])
        self.assertEqual(batch["input"], ["x"])
        for stale in ("options", "truncate", "prompt"):
            self.assertNotIn(stale, body)

    def test_the_scanner_actually_finds_sites(self) -> None:
        """Anti-vacuity: a scan that finds nothing would pass the tests above."""
        self.assertGreaterEqual(
            len(_post_sites(_V1_MARKERS)), 3,
            "the scanner found almost no /v1/embeddings sites — it is probably "
            "broken, and a broken scanner makes the guard above vacuously green",
        )

    def test_the_scanner_covers_the_canonical_backend(self) -> None:
        """Anti-vacuity, sharpened (round-6 MAJOR-R6-2): name the site that
        carries the traffic — the local model server backend every adapter
        embed flows through — and require it by NAME."""
        backend_sites = [
            (path, line) for path, line, _ in _post_sites(_V1_MARKERS)
            if path.name == "llamacpp.py" and "local_model_server" in str(path)
        ]
        self.assertGreaterEqual(
            len(backend_sites), 1,
            "the canonical llama-server backend's embeddings POST must be in "
            "scope; if it is not, this whole gate is decorative for the path "
            "that carries the traffic",
        )


if __name__ == "__main__":
    unittest.main()
