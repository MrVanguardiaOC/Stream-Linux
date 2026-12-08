package com.streamlinux.client.sensor

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import android.util.Log
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

/**
 * EcoModeManager
 *
 * Monitors battery level and charging state, then recommends streaming
 * quality adjustments to reduce power consumption:
 *
 *   ≥ 80% battery (or charging)   → FULL       – no restrictions
 *   50–79%                         → BALANCED   – slight bitrate drop
 *   20–49%                         → ECO        – reduce FPS + bitrate
 *   < 20% (and not charging)       → CRITICAL   – minimum quality, dim hint
 *
 * Also reads the device CPU/battery temperature and exposes it for the
 * stats overlay.
 *
 * Usage:
 *   val eco = EcoModeManager(context)
 *   eco.start()   // registers BroadcastReceiver
 *   eco.stop()    // unregisters
 *
 *   eco.profile.collect { p -> applyQualityProfile(p) }
 */
class EcoModeManager(private val context: Context) {

    companion object {
        private const val TAG = "EcoModeManager"

        // Battery thresholds
        private const val THRESHOLD_FULL    = 80
        private const val THRESHOLD_ECO     = 50
        private const val THRESHOLD_CRITICAL = 20

        // Temperature paths (varies by device; try multiple)
        private val THERMAL_PATHS = listOf(
            "/sys/class/thermal/thermal_zone0/temp",
            "/sys/class/thermal/thermal_zone1/temp",
            "/sys/class/thermal/thermal_zone4/temp",
            "/sys/devices/virtual/thermal/thermal_zone0/temp",
        )
    }

    // ── Eco profiles ──────────────────────────────────────────────────────

    /**
     * Quality constraints recommended for the current battery state.
     * StreamActivity reads these and sends them to the host via DataChannel.
     */
    data class EcoProfile(
        val level: EcoLevel,
        val batteryPercent: Int,
        val isCharging: Boolean,
        val temperatureCelsius: Float,
        val maxBitrateKbps: Int,
        val maxFps: Int,
        val reduceBrightness: Boolean,
        val message: String
    )

    enum class EcoLevel { FULL, BALANCED, ECO, CRITICAL }

    // ── State ─────────────────────────────────────────────────────────────

    private val _profile = MutableStateFlow(defaultProfile())
    val profile: StateFlow<EcoProfile> = _profile.asStateFlow()

    val currentLevel: EcoLevel get() = _profile.value.level
    val batteryPercent: Int    get() = _profile.value.batteryPercent
    val isCharging: Boolean    get() = _profile.value.isCharging
    val temperature: Float     get() = _profile.value.temperatureCelsius

    private var isRegistered = false

    // ── BroadcastReceiver ─────────────────────────────────────────────────

    private val batteryReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            if (intent.action == Intent.ACTION_BATTERY_CHANGED) {
                updateFromBatteryIntent(intent)
            }
        }
    }

    // ── Lifecycle ─────────────────────────────────────────────────────────

    fun start() {
        if (isRegistered) return
        val filter = IntentFilter(Intent.ACTION_BATTERY_CHANGED)
        // Use sticky broadcast to get current battery state immediately
        val intent = context.registerReceiver(batteryReceiver, filter)
        intent?.let { updateFromBatteryIntent(it) }
        isRegistered = true
        Log.d(TAG, "EcoModeManager started")
    }

    fun stop() {
        if (!isRegistered) return
        try {
            context.unregisterReceiver(batteryReceiver)
        } catch (_: Exception) {}
        isRegistered = false
        Log.d(TAG, "EcoModeManager stopped")
    }

    // ── Battery update ────────────────────────────────────────────────────

    private fun updateFromBatteryIntent(intent: Intent) {
        val rawLevel  = intent.getIntExtra(BatteryManager.EXTRA_LEVEL, -1)
        val scale     = intent.getIntExtra(BatteryManager.EXTRA_SCALE, 100)
        val statusVal = intent.getIntExtra(BatteryManager.EXTRA_STATUS, -1)
        // Temperature is in tenths of degree Celsius
        val tempTenth = intent.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, 0)

        val percent    = if (scale > 0) (rawLevel * 100 / scale) else rawLevel
        val isCharging = statusVal == BatteryManager.BATTERY_STATUS_CHARGING ||
                         statusVal == BatteryManager.BATTERY_STATUS_FULL

        // Try to get more accurate CPU temp from thermal zones
        val cpuTemp = readThermalTemp() ?: (tempTenth / 10f)

        val profile = buildProfile(percent, isCharging, cpuTemp)
        if (profile.level != _profile.value.level ||
            percent != _profile.value.batteryPercent) {
            _profile.value = profile
            Log.d(TAG, "Eco profile → ${profile.level} " +
                  "(${percent}%, charging=$isCharging, temp=${cpuTemp}°C)")
        }
    }

    private fun buildProfile(
        percent: Int,
        isCharging: Boolean,
        temp: Float
    ): EcoProfile {
        // If charging, always use FULL regardless of battery level
        if (isCharging) {
            return EcoProfile(
                level = EcoLevel.FULL,
                batteryPercent = percent,
                isCharging = true,
                temperatureCelsius = temp,
                maxBitrateKbps = 0,      // 0 = unlimited
                maxFps = 60,
                reduceBrightness = false,
                message = "Cargando – máxima calidad"
            )
        }

        return when {
            percent >= THRESHOLD_FULL -> EcoProfile(
                level = EcoLevel.FULL,
                batteryPercent = percent,
                isCharging = false,
                temperatureCelsius = temp,
                maxBitrateKbps = 0,
                maxFps = 60,
                reduceBrightness = false,
                message = "Modo rendimiento"
            )
            percent >= THRESHOLD_ECO -> EcoProfile(
                level = EcoLevel.BALANCED,
                batteryPercent = percent,
                isCharging = false,
                temperatureCelsius = temp,
                maxBitrateKbps = 10_000,
                maxFps = 60,
                reduceBrightness = false,
                message = "Modo balanceado (${percent}%)"
            )
            percent >= THRESHOLD_CRITICAL -> EcoProfile(
                level = EcoLevel.ECO,
                batteryPercent = percent,
                isCharging = false,
                temperatureCelsius = temp,
                maxBitrateKbps = 5_000,
                maxFps = 30,
                reduceBrightness = false,
                message = "⚡ Modo ahorro energía (${percent}%)"
            )
            else -> EcoProfile(
                level = EcoLevel.CRITICAL,
                batteryPercent = percent,
                isCharging = false,
                temperatureCelsius = temp,
                maxBitrateKbps = 2_000,
                maxFps = 24,
                reduceBrightness = true,
                message = "🔋 Batería crítica (${percent}%) – calidad mínima"
            )
        }
    }

    /** Read temperature from /sys/class/thermal. Returns null on failure. */
    private fun readThermalTemp(): Float? {
        for (path in THERMAL_PATHS) {
            try {
                val raw = java.io.File(path).readText().trim().toIntOrNull()
                if (raw != null && raw > 0) {
                    // Values > 1000 are in milli-Celsius
                    return if (raw > 1000) raw / 1000f else raw.toFloat()
                }
            } catch (_: Exception) {}
        }
        return null
    }

    /** Serialise current profile to a JSON string for sending via DataChannel. */
    fun toControlMessage(): String {
        val p = _profile.value
        return org.json.JSONObject().apply {
            put("type",      "eco_profile")
            put("level",     p.level.name)
            put("battery",   p.batteryPercent)
            put("charging",  p.isCharging)
            put("temp_c",    p.temperatureCelsius)
            put("max_kbps",  p.maxBitrateKbps)
            put("max_fps",   p.maxFps)
        }.toString()
    }

    // ── Helpers ───────────────────────────────────────────────────────────

    private fun defaultProfile() = EcoProfile(
        level = EcoLevel.FULL,
        batteryPercent = 100,
        isCharging = false,
        temperatureCelsius = 0f,
        maxBitrateKbps = 0,
        maxFps = 60,
        reduceBrightness = false,
        message = ""
    )
}
