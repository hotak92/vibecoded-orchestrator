# Third-party software bundled by vibecoded-orchestrator

The orchestrator (this repo) is licensed **AGPL-3.0-or-later** (see `LICENSE`). It bundles and/or installs the following third-party software. None of these dependencies' licenses restrict our ability to redistribute them alongside the AGPL source.

For the launcher binary's compiled-in Rust crates, see `launcher/dist/THIRD_PARTY_LICENSES.txt` (regenerated at release time via `cargo about generate`). This file covers the npm packages and Python packages that the orchestrator's MCP servers + launcher webview bundle.

## Other MCP servers

### Playwright MCP — `@playwright/mcp` (pinned, fetched by npx)

- **License:** Apache-2.0
- **Install path:** `npx -y @playwright/mcp@<pin> --browser chromium` — exact version + npm shasum pinned in `vco_lib/bundled_mcp_versions.toml` `[npx.playwright_mcp]`
- **Bundled by browser fetch:** the Chromium revision the pinned package's playwright-core requests, downloaded at install/update through that package's own installer
- **Upstream:** <https://github.com/microsoft/playwright-mcp>

## Embedding / inference

### Ollama (Python package only)

- **What:** the `ollama` Python package, a declared dependency of `vco_lib` (`pyproject.toml`). VCO does not ship, pull or start the Ollama server: since v0.2.111 its local model server is llama.cpp's `llama-server` (next section).
- **License:** MIT
- **Upstream:** <https://github.com/ollama/ollama>

### Local model server (llama.cpp) — native runtime on Windows and macOS

- **What:** the `llama-server` builds of llama.cpp release `b13043` (the same build as the pinned container images), downloaded by `install.py` step [2c] from the upstream GitHub release at install/update time and checked against the SHA-256 pins in `vco_lib/local_model_server/native_assets.toml` before anything is extracted or run. VCO does not mirror or re-host any of these files. Linux runs the container image instead.
- **llama.cpp (every build):** MIT — <https://github.com/ggml-org/llama.cpp/blob/b13043/LICENSE>
- **NVIDIA CUDA runtime** (Windows NVIDIA only — the `cudart-llama-bin-win-cuda-12.4-x64.zip` bundle, downloaded after an interactive yes): proprietary, redistributable under the NVIDIA CUDA Toolkit End User License Agreement, Attachment A — <https://docs.nvidia.com/cuda/eula/index.html>
- **AMD HIP libraries** (Windows AMD only — inside `llama-b13043-bin-win-rocm-10.0-x64.zip`, downloaded after an interactive yes): `amdhip64_7.dll`, `amd_comgr.dll`, `rocm_kpack.dll` and the other AMD-built DLLs of that archive are governed by the AMD HIP SDK terms (AMD HIP SDK Installer License Agreement) — <https://www.amd.com/en/developer/resources/rocm-hub/eula/licenses.html>. `rocm_kpack.dll` has no separately published licence and is treated as governed by those terms. The archive's `libomp.dll` is LLVM OpenMP (Apache-2.0 WITH LLVM-exception; its `LICENSE-LLVM-OpenMP` ships in the archive).
- **Upstream:** <https://github.com/ggml-org/llama.cpp/releases/tag/b13043>

### Weaviate (vector DB)

- **License:** BSD-3-Clause
- **Runtime:** containerised via podman/docker compose
- **Upstream:** <https://github.com/weaviate/weaviate>

### CodeSage-Large-v2 (code embeddings)

- **License:** Apache 2.0
- **Loaded by:** `claude_mcp_servers/code_embed_service` (FastAPI shim around sentence-transformers)
- **Upstream:** <https://huggingface.co/codesage/codesage-large-v2>

### RL reranker container (`claude_mcp_servers/rl_reranker`)

- **Built locally** from this repository (no third-party model weights: the trained checkpoints in `claude_mcp_servers/rl_reranker/weights/` are produced by this project).
- **Python packages installed into the image** (`claude_mcp_servers/rl_reranker/requirements.txt`): PyTorch (BSD-3-Clause), NumPy (BSD-3-Clause), aiohttp (Apache 2.0). The ROCm variant adds triton-rocm (MIT) and torch's runtime dependencies filelock (Unlicense), networkx (BSD-3-Clause), Jinja2 (BSD-3-Clause), SymPy (BSD-3-Clause), fsspec (BSD-3-Clause), typing-extensions (PSF-2.0), setuptools (MIT).
- **Base image:** `python:3.12-slim` (Python: PSF-2.0; Debian packages under their own licences).

## License compatibility note

The orchestrator is AGPL-3.0; all bundled third-party software is under permissive (MIT, Apache 2.0, BSD) or LGPL licenses. The NVIDIA CUDA runtime and AMD HIP libraries of the native local model server (above) are proprietary and are NOT bundled: the user's install downloads them from the upstream llama.cpp release, after an interactive yes, under their vendors' terms. AGPL is compatible with redistribution of MIT/Apache/BSD-licensed dependencies under their own license terms. Vendored copies retain their original LICENSE files verbatim; modifying any vendor directory triggers the vendoring discipline in its `VENDORED.md` file. (The mermaid/excalidraw diagrams stack this file documented through v0.2.101 was removed in v0.2.102; removing the code removes the attribution obligation.)

If you're packaging vibecoded-orchestrator for redistribution, this file plus the per-dependency LICENSE files inside each vendor directory satisfies the MIT/Apache attribution requirements. The AGPL terms apply to the orchestrator code itself.
