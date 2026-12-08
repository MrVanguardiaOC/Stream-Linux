package com.streamlinux.client.sensor

import android.content.Context
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.util.Log
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import org.json.JSONObject
import kotlin.math.abs

/**
 * GyroscopeManager
 *
 * Captures device orientation using the ROTATION_VECTOR sensor (fused
 * gyroscope + accelerometer) and converts it to Euler angles (pitch, yaw,
 * roll) expressed in radians. The resulting JSON is sent to the Linux host
 * via the WebRTC DataChannel for head-look / VR camera control.
 *
 * Sensor coordinate system (device held in landscape, camera away):
 *   pitch : tilt up/down  (rotate around X axis)
 *   yaw   : turn left/right (rotate around Y axis)
 *   roll  : tilt left/right sideways (rotate around Z axis)
 *
 * Only deltas above the deadzone are reported, and rate-limiting ensures
 * messages are not sent faster than [maxRateHz] times per second.
 */
class GyroscopeManager(private val context: Context) : SensorEventListener {

    companion object {
        private const val TAG = "GyroscopeManager"

        /** Minimum angular change (radians) to consider a real movement. */
        private const val DEADZONE_RAD = 0.008f

        /** Maximum sensor polling rate in Hz. Values sent to host are throttled. */
        private const val MAX_RATE_HZ = 60

        /** Low-pass filter coefficient (0 = heavy smooth, 1 = no smooth). */
        private const val LP_ALPHA = 0.35f
    }

    // ── State ─────────────────────────────────────────────────────────────

    data class Orientation(
        val pitch: Float = 0f,
        val yaw:   Float = 0f,
        val roll:  Float = 0f
    )

    private val _orientation = MutableStateFlow(Orientation())
    val orientation: StateFlow<Orientation> = _orientation.asStateFlow()

    private val _isEnabled = MutableStateFlow(false)
    val isEnabled: StateFlow<Boolean> = _isEnabled.asStateFlow()

    // ── Internal ──────────────────────────────────────────────────────────

    private val sensorManager = context.getSystemService(Context.SENSOR_SERVICE) as SensorManager
    private val rotationSensor: Sensor? =
        sensorManager.getDefaultSensor(Sensor.TYPE_ROTATION_VECTOR)

    // Reusable rotation matrix / Euler buffers (avoid allocation per event)
    private val rotationMatrix = FloatArray(16)
    private val remappedMatrix = FloatArray(16)
    private val orientationValues = FloatArray(3)

    // Low-pass filter state
    private var lpPitch = 0f
    private var lpYaw   = 0f
    private var lpRoll  = 0f
    private var firstSample = true

    // Rate limiting
    private var lastSendNanos = 0L
    private val minIntervalNanos = (1_000_000_000L / MAX_RATE_HZ)

    // Previous values for delta calculation
    private var prevPitch = 0f
    private var prevYaw   = 0f

    /** Callback: called with the JSON message to send over DataChannel. */
    var onDataMessage: ((String) -> Unit)? = null

    // ── Public API ────────────────────────────────────────────────────────

    /** Returns true if a rotation vector sensor is available on this device. */
    val isAvailable: Boolean
        get() = rotationSensor != null

    /**
     * Start listening to the rotation vector sensor.
     * [samplingUs] = sensor sampling period in microseconds (default ≈ 16ms = 60Hz).
     */
    fun enable(samplingUs: Int = SensorManager.SENSOR_DELAY_GAME) {
        if (!isAvailable) {
            Log.w(TAG, "No rotation vector sensor found on this device")
            return
        }
        if (_isEnabled.value) return

        firstSample = true
        sensorManager.registerListener(this, rotationSensor!!, samplingUs)
        _isEnabled.value = true
        Log.d(TAG, "Gyroscope enabled (samplingUs=$samplingUs)")
    }

    /** Stop listening to the sensor. */
    fun disable() {
        if (!_isEnabled.value) return
        sensorManager.unregisterListener(this)
        _isEnabled.value = false
        firstSample = true
        Log.d(TAG, "Gyroscope disabled")
    }

    // ── SensorEventListener ───────────────────────────────────────────────

    override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) { /* no-op */ }

    override fun onSensorChanged(event: SensorEvent) {
        if (event.sensor.type != Sensor.TYPE_ROTATION_VECTOR) return

        // Convert quaternion → rotation matrix
        SensorManager.getRotationMatrixFromVector(rotationMatrix, event.values)

        // Remap coordinate system for landscape mode:
        //   X → AXIS_X (stays horizontal)
        //   Y → AXIS_Z (forward = Y becomes the Z depth axis)
        SensorManager.remapCoordinateSystem(
            rotationMatrix,
            SensorManager.AXIS_X,
            SensorManager.AXIS_Z,
            remappedMatrix
        )

        SensorManager.getOrientation(remappedMatrix, orientationValues)

        // orientationValues: [azimuth/yaw, pitch, roll]
        val rawYaw   = orientationValues[0]
        val rawPitch = orientationValues[1]
        val rawRoll  = orientationValues[2]

        if (firstSample) {
            lpYaw   = rawYaw
            lpPitch = rawPitch
            lpRoll  = rawRoll
            prevYaw   = rawYaw
            prevPitch = rawPitch
            firstSample = false
            return
        }

        // Low-pass filter
        lpYaw   = LP_ALPHA * rawYaw   + (1f - LP_ALPHA) * lpYaw
        lpPitch = LP_ALPHA * rawPitch + (1f - LP_ALPHA) * lpPitch
        lpRoll  = LP_ALPHA * rawRoll  + (1f - LP_ALPHA) * lpRoll

        _orientation.value = Orientation(lpPitch, lpYaw, lpRoll)

        // Rate limit + deadzone check before sending
        val now = System.nanoTime()
        if ((now - lastSendNanos) < minIntervalNanos) return

        val dYaw   = lpYaw   - prevYaw
        val dPitch = lpPitch - prevPitch

        if (abs(dYaw) < DEADZONE_RAD && abs(dPitch) < DEADZONE_RAD) return

        prevYaw   = lpYaw
        prevPitch = lpPitch
        lastSendNanos = now

        // Build and dispatch JSON message
        val msg = buildGyroMessage(lpPitch, lpYaw, lpRoll, dPitch, dYaw)
        onDataMessage?.invoke(msg)
    }

    // ── Private ───────────────────────────────────────────────────────────

    private fun buildGyroMessage(
        pitch: Float, yaw: Float, roll: Float,
        dPitch: Float, dYaw: Float
    ): String {
        return JSONObject().apply {
            put("type",  "gyro")
            put("pitch", pitch.toDouble())
            put("yaw",   yaw.toDouble())
            put("roll",  roll.toDouble())
            put("dp",    dPitch.toDouble())   // delta pitch
            put("dy",    dYaw.toDouble())     // delta yaw
            put("ts",    System.currentTimeMillis())
        }.toString()
    }
}
