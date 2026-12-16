# v0.2.111 PN-4 — real llama-server output (b13043 CUDA image)

Captured on a Linux + NVIDIA RTX 4080 SUPER host with podman, image
`ghcr.io/ggml-org/llama.cpp@sha256:6bbf1bd33f7f5e12bbeb6d6f08c1df30367bb03727521bc222e286ee083eb5e3`
(the pinned `server-cuda` image). Read by `tests/test_v02111_gpu_verify.py`.

| file | command |
|---|---|
| `list_devices_cuda.txt` | `podman run --rm --device nvidia.com/gpu=all --entrypoint /app/llama-server <image> --list-devices` (stdout) |
| `list_devices_none.txt` | the same without `--device` (stdout) |
| `test_load_cuda.txt` | the L2 test load (`vco_lib.gpu_verify.test_load_args`): `podman exec <container> timeout 8 /app/llama-server -m /models/Qwen3.5-0.8B-Q4_K_M.gguf --n-gpu-layers 99 --verbosity 4 --fit off -c 256 -np 1 --no-warmup --no-webui --host 127.0.0.1 --port 0` in a throwaway container of the image run with `--device nvidia.com/gpu=all` (stdout + stderr) |
| `test_load_ngl0.txt` | the same with `--n-gpu-layers 0` (a real `offloaded 0/25 layers to GPU` line) |
| `test_load_no_device.txt` | the same `--n-gpu-layers 99` load in a container run WITHOUT `--device`: b13043 warns `no usable GPU found, --gpu-layers option will be ignored` and prints no offload line at all |

At the default verbosity (3) llama-server prints no `offloaded N/M layers to
GPU` line; at verbosity 4 it prints `load_tensors: offloaded 25/25 layers to
GPU`. That is why L2 is a separate test load at verbosity 4 (owner ruling
2026-12-16) and never reads the running server's log.
