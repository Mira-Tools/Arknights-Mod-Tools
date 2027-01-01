# ArkUpscale

Enlarges textures two or four times with a neural network, on any Vulkan device or on the processor. One C++ source for
Windows x64 and Android arm64, with a C interface (`ark_upscale.h`).

## Networks

| | Quality | Fast |
| --- | --- | --- |
| Files | `models/swin_unet_v3_art_noise0_2x.*` | `models/artcnn_c4f32_2x.*` |
| Network | waifu2x `swin_unet_v3` art, 2x, noise level 0 | ArtCNN C4F32, one channel at a time |
| From | [nagadomi/nunif](https://github.com/nagadomi/nunif), release `0.0.0`, `waifu2x_pretrained_models_swin_unet_v3_art_20260816.zip`, `noise0_scale2x.pth` | [Artoriuz/ArtCNN](https://github.com/Artoriuz/ArtCNN), release `v1.6.2`, `ArtCNN_C4F32.onnx` |
| SHA-256 of the source file | `b8ce7bf2cf978794544a42a6732c58507dd77487b8ecdfcf040e3489cd0987a3` | `b1a1130469a0538d4484fc3d6ca39854ef3906a3a01df8799997b6ed0408f6ea` |
| Licence | MIT, `models/swin_unet_v3_art-LICENSE.txt` | MIT, `models/artcnn-LICENSE.txt` |
| Parameters, size as fp16 | 3.6 million, 7.1 MB | 48 thousand, 94 KB |

`convert.py` writes the files in `models/` from the published ones. Weights are only reordered and rounded to fp16.

Inference is [ncnn](https://github.com/Tencent/ncnn) (BSD 3-Clause), the submodule `vendor/ncnn` at release 20261020. It has
`update = none`: a newer one is taken by hand, after `tests/test_upscale.py` and a look at the numbers on a graphics device.

## Windows

`node tools/upscale.cjs` fetches ncnn if needed and builds `dist/upscale`: `ArkUpscale.exe` (the server the workers use, see
`server.cpp` and `python/upscaler.py`), `ArkUpscale.dll` and the models. It needs the Visual C++ tools, CMake and Ninja, no
Vulkan SDK. An unchanged tree takes a tenth of a second.

## Android

    cmake -S native/upscale -B <build> -G Ninja -DCMAKE_BUILD_TYPE=Release \
      -DCMAKE_TOOLCHAIN_FILE=<ndk>/build/cmake/android.toolchain.cmake \
      -DANDROID_ABI=arm64-v8a -DANDROID_PLATFORM=android-31 -DANDROID_STL=c++_static
    cmake --build <build>

gives `libArkUpscale.so`, which needs nothing but libc, libm and libdl, with segments aligned for 16 KB pages.
`android/Upscaler.kt` is its Kotlin side. Ship the four model files as assets and copy them to a folder once: the library
reads files.
