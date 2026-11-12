# Optional NVIDIA GPU runtime: versions and license notes

This environment is currently inactive. The user chose [CPU-only OpenVINO inference](CPU_OPTIMIZATION.md) after the GPU experiment. These notes retain the license inventory for the installed optional packages; they are not required by the active CPU environment.

The Windows GPU inference environment is separate from `vision/.venv`. It uses
ONNX Runtime's CUDA execution provider for the local `yolov8n.onnx` model.
PyTorch 2.7.1+cpu and torchvision 0.22.1+cpu remain CPU builds; CUDA-enabled
PyTorch is not required.
The CPU environment continues to run without NVIDIA CUDA or cuDNN Python
packages.

## Pinned runtime components

The exact dependency versions and wheel hashes below come from
[`vision-gpu/uv.lock`](../vision-gpu/uv.lock). These entries are the locked
Windows x86_64 wheels; sizes are compressed wheel sizes from that lock.

| Package | Locked version | Wheel size | SHA-256 |
| --- | --- | ---: | --- |
| `onnxruntime-gpu` | 1.22.0 | 214,923,964 bytes | `89cfd71e1ba17a4668e8770e344f22cde64bfd70b2ad3d03b8a390d4414b5995` |
| `nvidia-cublas-cu12` | 12.9.2.10 | 553,162,896 bytes | `623f43027d40d44ceadf0043f002bd25cf353e8f13ce90b9a87057019f560661` |
| `nvidia-cuda-nvrtc-cu12` | 12.9.86 | 76,408,187 bytes | `72972ebdcf504d69462d3bcd67e7b81edd25d0fb85a2c46d3ea3517666636349` |
| `nvidia-cuda-runtime-cu12` | 12.9.79 | 3,591,604 bytes | `8e018af8fa02363876860388bd10ccb89eb9ab8fb0aa749aaf58430a9f7c4891` |
| `nvidia-cudnn-cu12` | 9.27.0.42 | 743,068,852 bytes | `06e9b0026f3bad97d2b58666330fabec04fe1672f776661ecb0ce0029c27f142` |
| `nvidia-cufft-cu12` | 11.4.1.4 | 200,067,309 bytes | `8e5bfaac795e93f80611f807d42844e8e27e340e0cde270dcb6c65386d795b80` |
| `nvidia-curand-cu12` | 10.3.10.19 | 68,774,847 bytes | `e8129e6ac40dc123bd948e33d3e11b4aa617d87a583fa2f21b3210e90c743cde` |
| `nvidia-nvjitlink-cu12` | 12.9.86 | 35,584,936 bytes | `cc6fcec260ca843c10e34c936921a1c426b351753587fdd638e8cff7b16bb9db` |

The locked set above is 1,895,582,595 bytes (about 1.77 GiB) of wheel downloads.
This is a pinned environment snapshot, not a promise about future versions or
installer size. The NVIDIA display driver is installed separately on the host.

## License and use

- ONNX Runtime is MIT-licensed. The GPU wheel includes ONNX Runtime's CUDA
  execution provider; it does not make the NVIDIA CUDA or cuDNN libraries
  open-source.
- NVIDIA CUDA and cuDNN runtime libraries are proprietary NVIDIA software
  governed by their own license agreements. They are available at no charge;
  this project does not use a paid NVIDIA subscription or one-time license for
  this runtime configuration.
- NVIDIA's agreements allow specified development and application use, and
  permit distribution only for components and circumstances covered by their
  terms. They prohibit treating the NVIDIA SDK itself as subject to an open
  source license. The NVIDIA components therefore remain separate proprietary
  dependencies; they are not relicensed under AGPL-3.0 or the project license.
- The project's AGPL obligations for project code and model provenance remain
  in force independently. Including an optional proprietary runtime does not
  change those obligations, and the AGPL notice does not replace NVIDIA's
  terms.
- Do not redistribute the entire `vision-gpu` virtual environment as a single
  application bundle. Any later installer, image, or deployment bundle that
  includes NVIDIA binaries needs a component-by-component review against the
  exact NVIDIA license and redistribution terms then in force. This document
  records the present development environment; it does not grant redistribution
  rights.

## Compatibility and provenance

ONNX Runtime 1.22's CUDA execution provider is built for CUDA 12.8 and cuDNN 9;
the locked CUDA 12.9 runtime and cuDNN 9.27 libraries satisfy those major/minor
requirements. The ORT GPU package's `cuda` and `cudnn` extras resolve the
NVIDIA runtime wheels shown above. The worker must preload DLLs from the locked
environment before creating the ORT session and verify that the active
execution provider is `CUDAExecutionProvider`; merely listing an available
provider does not prove that inference used it.

Primary references:

- [ONNX Runtime CUDA Execution Provider](https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html)
- [ONNX Runtime installation and CUDA/cuDNN requirements](https://onnxruntime.ai/docs/install/)
- [ONNX Runtime GPU 1.22.0 release metadata and CUDA/cuDNN extras](https://pypi.org/pypi/onnxruntime-gpu/1.22.0/json)
- [NVIDIA CUDA Toolkit EULA](https://docs.nvidia.com/cuda/eula/index.html)
- [NVIDIA cuDNN license agreement and supplement](https://docs.nvidia.com/deeplearning/cudnn/backend/latest/reference/eula.html)
- [CUDA 12.8 release notes and minimum driver versions](https://docs.nvidia.com/cuda/archive/12.8.0/cuda-toolkit-release-notes/)

This is a technical license inventory, not legal advice. Recheck the component
licenses and redistribution provisions before shipping a bundle or deployment.
