/* ArkUpscale: AI super resolution of RGBA8 pictures, on Vulkan or the CPU. Plain C, for ctypes, P/Invoke, Rust and JNI. */
#ifndef ARK_UPSCALE_H
#define ARK_UPSCALE_H
#include <stddef.h>
#include <stdint.h>

#ifdef _WIN32
#define ARK_API __declspec(dllexport)
#else
#define ARK_API __attribute__((visibility("default")))
#endif
#ifdef __cplusplus
extern "C" {
#endif

typedef struct ark_upscaler ark_upscaler;

enum { ARK_DEVICE_AUTO = -1, ARK_DEVICE_CPU = -2 };          /* or the index of a Vulkan device */
enum { ARK_QUALITY = 0, ARK_FAST = 1 };
enum { ARK_STRAIGHT = 0, ARK_PREMULTIPLIED = 1, ARK_IGNORE_ALPHA = 2 }; /* IGNORE: alpha is copied, colour treated as opaque */
enum { ARK_OK = 0, ARK_FAILED = -1, ARK_CANCELLED = 1 };

typedef struct {
    const char* models;     /* UTF-8 folder with the .param and .bin files */
    const char* cache;      /* UTF-8 file for compiled shaders, or NULL. Without it every start compiles and checks them. */
    int32_t device;
    int32_t threads;        /* CPU threads, 0: chosen */
    int32_t memory_mb;      /* most working memory for tiles, 0: chosen from what the device has left */
    int32_t reserved;
} ark_config;

typedef struct { int32_t x, y, width, height; } ark_rect;

/* Return non-zero to stop. Called from one thread at a time, not always the calling one. */
typedef int (*ark_progress)(void* user, int32_t done, int32_t total);

typedef struct {
    const uint8_t* input;   /* top row first or last, it does not matter; RGBA */
    uint8_t* output;        /* width * scale by height * scale */
    int32_t width, height;
    int32_t input_stride, output_stride; /* bytes from a row to the next, 0: tight, negative: the pointer is the last row */
    int32_t scale;          /* 2 or 4 */
    int32_t mode;           /* ARK_QUALITY or ARK_FAST */
    int32_t alpha;
    int32_t region_count;   /* parts of an atlas page: each is enlarged without seeing its neighbours */
    const ark_rect* regions;
    ark_progress progress;
    void* user;
} ark_job;

typedef struct {
    char device[256];
    int32_t vulkan;         /* 0: on the CPU, for want of a device or because its driver computes wrongly */
    int32_t fp16;
    int32_t tile[2];        /* side of a tile's centre in input texels: quality, fast */
    int32_t budget_mb;      /* what the driver lets this process use, 0 on the CPU */
    int32_t threads;
} ark_info;

/* NULL on failure: ark_error() says why. Any number of threads may use one upscaler; their tiles take turns. */
ARK_API ark_upscaler* ark_create(const ark_config* config);
ARK_API void ark_destroy(ark_upscaler* upscaler); /* before the process ends: the driver does not survive its own unloading */
ARK_API int ark_upscale(ark_upscaler* upscaler, const ark_job* job);
ARK_API int ark_describe(ark_upscaler* upscaler, ark_info* info);
/* BC7 blocks of an RGBA8 picture with sides divisible by 4: width * height bytes. Needs a Vulkan device. stride: see above. */
ARK_API int ark_encode_bc7(ark_upscaler* upscaler, const uint8_t* input, int32_t width, int32_t height, int32_t stride, uint8_t* output);
/* The last failure of the calling thread. */
ARK_API const char* ark_error(void);

#ifdef __cplusplus
}
#endif
#endif
