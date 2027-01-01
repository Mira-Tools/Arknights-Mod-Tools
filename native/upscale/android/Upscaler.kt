package org.qaqrevival.amr.unity

import java.nio.ByteBuffer

/** Binding of libArkUpscale.so. Copy into AMR's unity module; the library is loaded on first use. */
class Upscaler private constructor(private var engine: Long) : AutoCloseable {
    fun interface Progress {
        /** Called from the engine's threads. False stops the job. */
        fun step(percent: Int): Boolean
    }

    val device: String get() = device(engine) ?: ""

    /** RGBA8 rows in direct buffers. Returns false when [progress] stopped it. */
    fun enlarge(
        input: ByteBuffer, output: ByteBuffer, width: Int, height: Int, scale: Int = 2,
        mode: Int = QUALITY, alpha: Int = STRAIGHT, regions: IntArray? = null, progress: Progress? = null,
    ): Boolean = when (enlarge(engine, input, output, width, height, scale, mode, alpha, regions, progress)) {
        0 -> true
        1 -> false
        else -> throw IllegalStateException(error())
    }

    override fun close() {
        destroy(engine)
        engine = 0
    }

    companion object {
        const val QUALITY = 0
        const val FAST = 1
        const val STRAIGHT = 0
        const val PREMULTIPLIED = 1
        const val IGNORE_ALPHA = 2

        init {
            System.loadLibrary("ArkUpscale")
        }

        /** [device] -1: the graphics device when it has a usable Vulkan driver, else the processor; -2: the processor. */
        fun open(models: String, cache: String?, device: Int = -1, memoryMb: Int = 0): Upscaler {
            val engine = create(models, cache, device, memoryMb)
            check(engine != 0L) { error() }
            return Upscaler(engine)
        }

        @JvmStatic private external fun create(models: String, cache: String?, device: Int, memory: Int): Long
        @JvmStatic private external fun destroy(engine: Long)
        @JvmStatic private external fun error(): String
        @JvmStatic private external fun device(engine: Long): String?

        @JvmStatic private external fun enlarge(
            engine: Long, input: ByteBuffer, output: ByteBuffer, width: Int, height: Int, scale: Int,
            mode: Int, alpha: Int, regions: IntArray?, progress: Progress?,
        ): Int
    }
}
