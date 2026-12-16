# llama-server `--api-key-file` probe (b13043, v0.2.111 NETX)

What the pinned local model server does when it is started with an API key
file — the evidence behind `vco_lib/local_model_server/api_key.py` (which
routes need the key) and the fake server's gate
(`tests/common/fake_llama_server.py`).

* Image: `ghcr.io/ggml-org/llama.cpp@sha256:6bbf1bd33f7f5e12bbeb6d6f08c1df30367bb03727521bc222e286ee083eb5e3`
  (the b13043 `server-cuda` build every VCO overlay pins; run on the CPU here).
* Run on 2026-12-16 on the maintainer's Linux machine (rootless podman 4.9.3),
  one throwaway container (`--rm --name netx-probe-1`, published on
  `127.0.0.1:18991` only), router mode with `probe.ini` and the
  `Qwen3.5-0.8B-Q4_K_M.gguf` model mounted read-only.
* `probe.sh` — the exact script. It needs `probe.key` beside it (a throwaway,
  owner-only: `python -c "import secrets; print(secrets.token_urlsafe(32))" > probe.key; chmod 600 probe.key`)
  and `NETX_PROBE_MODELS_DIR` naming a folder holding that model. The key
  reaches curl through owner-only header files, never argv.
* `probe-output.txt` — its output (status, then the first 160 bytes of the
  body; embedding vectors elided).

Findings:

1. Without the key every route answers `401 {"error": {"message": "Invalid
   API Key", "type": "authentication_error", "code": 401}}` — `/v1/embeddings`,
   `/v1/chat/completions`, `/models`, `/v1/models`, `/props`, `/slots`,
   `/models/load`, `/models/unload`; a wrong key the same.
2. `/health` and `/v1/health` stay public (200) — the liveness the native
   supervisor and the compose healthcheck read needs no key.
3. With `Authorization: Bearer <key>` the same routes answer 200
   (`/models`, `/models/load`, `/v1/embeddings` with `pooling = mean`,
   `/models/unload`).
4. The key file may end in a newline (`ensure_key` writes `<key>\n`); lines
   starting with `#` are comments (`--help`), and a VCO key never starts
   with one.
