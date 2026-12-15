# v0.2.111 PN-4 — real llama-server output (b13043 CUDA image)

Captured on a Linux + NVIDIA RTX 4080 SUPER host with podman, image
`ghcr.io/ggml-org/llama.cpp@sha256:6bbf1bd33f7f5e12bbeb6d6f08c1df30367bb03727521bc222e286ee083eb5e3`
(the pinned `server-cuda` image). Read by `tests/test_v02111_gpu_verify.py`.

| file | command |
|---|---|
| `list_devices_cuda.txt` | `podman run --rm --device nvidia.com/gpu=all --entrypoint /app/llama-server <image> --list-devices` (stdout) |
| `list_devices_none.txt` | the same without `--device` (stdout) |
| `models_default.json`, `router_log_default.txt` | router mode (`--models-preset`, one preset `qwen-tiny`: Qwen3.5-0.8B Q4_K_M, `n-gpu-layers = 99`), after `POST /models/load` and one chat request: `GET /models` and `podman logs` |
| `models_verbosity4.json`, `router_log_verbosity4.txt` | the same with `verbosity = 4` in the preset |

At the default verbosity (3) the child prints no `offloaded N/M layers to GPU`
line; at verbosity 4 it prints `load_tensors: offloaded 25/25 layers to GPU`.
