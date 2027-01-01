// org.qaqrevival.amr.unity.Upscaler (Upscaler.kt beside this file).
#include "../ark_upscale.h"

#include <jni.h>

#include <memory>

namespace {
JavaVM* machine = nullptr;

struct Text {
    JNIEnv* env; jstring value; const char* data;
    Text(JNIEnv* env, jstring value) : env(env), value(value), data(value ? env->GetStringUTFChars(value, nullptr) : nullptr) {}
    ~Text() { if (data) env->ReleaseStringUTFChars(value, data); }
};

struct Listener { jobject target; jmethodID method; };
// Tiles finish on the engine's own threads.
int step(void* user, int32_t done, int32_t) {
    const auto& listener = *static_cast<Listener*>(user);
    JNIEnv* env = nullptr;
    const bool attach = machine->GetEnv(reinterpret_cast<void**>(&env), JNI_VERSION_1_6) == JNI_EDETACHED;
    if (attach && machine->AttachCurrentThread(&env, nullptr) != JNI_OK) return 1;
    const bool go = env->CallBooleanMethod(listener.target, listener.method, done);
    const bool thrown = env->ExceptionCheck();
    if (thrown && attach) env->ExceptionClear(); // a thread of ours has nobody to pass it to: the job ends as cancelled
    if (attach) machine->DetachCurrentThread();
    return !go || thrown;
}
} // namespace

extern "C" {
JNIEXPORT jint JNI_OnLoad(JavaVM* vm, void*) { machine = vm; return JNI_VERSION_1_6; }

JNIEXPORT jlong JNICALL Java_org_qaqrevival_amr_unity_Upscaler_create(JNIEnv* env, jclass, jstring models, jstring cache, jint device, jint memory) {
    const Text folder(env, models), file(env, cache);
    const ark_config config{folder.data, file.data, device, 0, memory, 0};
    return reinterpret_cast<jlong>(ark_create(&config));
}

JNIEXPORT void JNICALL Java_org_qaqrevival_amr_unity_Upscaler_destroy(JNIEnv*, jclass, jlong engine) { ark_destroy(reinterpret_cast<ark_upscaler*>(engine)); }

JNIEXPORT jstring JNICALL Java_org_qaqrevival_amr_unity_Upscaler_error(JNIEnv* env, jclass) { return env->NewStringUTF(ark_error()); }

JNIEXPORT jstring JNICALL Java_org_qaqrevival_amr_unity_Upscaler_device(JNIEnv* env, jclass, jlong engine) {
    ark_info info;
    return ark_describe(reinterpret_cast<ark_upscaler*>(engine), &info) ? nullptr : env->NewStringUTF(info.device);
}

// input and output are direct buffers of RGBA8 rows; regions holds x, y, width, height of each.
JNIEXPORT jint JNICALL Java_org_qaqrevival_amr_unity_Upscaler_enlarge(JNIEnv* env, jclass, jlong engine, jobject input, jobject output, jint width, jint height, jint scale, jint mode, jint alpha, jintArray regions, jobject progress) {
    const auto* in = static_cast<const uint8_t*>(env->GetDirectBufferAddress(input));
    auto* out = static_cast<uint8_t*>(env->GetDirectBufferAddress(output));
    const jlong size = jlong(width) * height * 4;
    if (!in || !out || width < 1 || height < 1 || (scale != 2 && scale != 4) || env->GetDirectBufferCapacity(input) < size || env->GetDirectBufferCapacity(output) < size * scale * scale) return ARK_FAILED;
    const jsize count = regions ? env->GetArrayLength(regions) / 4 : 0;
    std::unique_ptr<ark_rect[]> rects(new ark_rect[count]);
    if (count) env->GetIntArrayRegion(regions, 0, count * 4, reinterpret_cast<jint*>(rects.get()));
    Listener listener{progress, progress ? env->GetMethodID(env->GetObjectClass(progress), "step", "(I)Z") : nullptr};
    if (progress && !listener.method) return ARK_FAILED;
    const ark_job job{in, out, width, height, 0, 0, scale, mode, alpha, count, rects.get(), progress ? step : nullptr, &listener};
    return ark_upscale(reinterpret_cast<ark_upscaler*>(engine), &job);
}
}
