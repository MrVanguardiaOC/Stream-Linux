package com.streamlinux.client.ui

import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothProfile
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.media.AudioAttributes
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.os.Build
import android.os.Bundle
import android.view.WindowManager
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.animation.*
import androidx.compose.animation.core.*
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.lifecycleScope
import com.streamlinux.client.R
import com.streamlinux.client.network.ConnectionState
import com.streamlinux.client.network.HostInfo
import com.streamlinux.client.network.WebRTCClient
import com.streamlinux.client.sensor.EcoModeManager
import com.streamlinux.client.sensor.GyroscopeManager
import com.streamlinux.client.settings.AppSettings
import com.streamlinux.client.ui.theme.StreamLinuxTheme
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import org.webrtc.RendererCommon
import org.webrtc.SurfaceViewRenderer

/**
 * Full-screen streaming activity with modern overlay controls
 */
class StreamActivity : ComponentActivity() {

    companion object {
        const val EXTRA_HOST_ADDRESS = "host_address"
        const val EXTRA_HOST_PORT = "host_port"
        const val EXTRA_HOST_NAME = "host_name"
        const val EXTRA_HOST_TOKEN = "host_token"
        const val EXTRA_HOST_STUN = "host_stun"
        const val EXTRA_SDP_OFFER = "sdp_offer"

        // Pre-computed set — avoids allocating a new list on every audio device callback
        private val AUDIO_OUTPUT_DEVICE_TYPES = setOf(
            AudioDeviceInfo.TYPE_BLUETOOTH_A2DP,
            AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
            AudioDeviceInfo.TYPE_BLE_HEADSET,
            AudioDeviceInfo.TYPE_BLE_SPEAKER,
            AudioDeviceInfo.TYPE_WIRED_HEADSET,
            AudioDeviceInfo.TYPE_WIRED_HEADPHONES,
            AudioDeviceInfo.TYPE_USB_HEADSET
        )
    }

    private lateinit var webRTCClient: WebRTCClient
    private lateinit var settings: AppSettings
    private lateinit var audioManager: AudioManager
    private lateinit var gyroManager: GyroscopeManager
    private lateinit var ecoManager: EcoModeManager
    private var surfaceViewRenderer: SurfaceViewRenderer? = null
    private var previousAudioMode: Int = AudioManager.MODE_NORMAL
    private var previousSpeakerphone: Boolean = false
    private var audioFocusRequest: AudioFocusRequest? = null
    private var hasAudioFocus: Boolean = false
    
    // Bluetooth audio routing
    private var audioDeviceCallback: AudioDeviceCallback? = null
    private var bluetoothReceiver: BroadcastReceiver? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        // Initialize settings
        settings = AppSettings.getInstance(this)
        
        // Initialize audio manager and auto-configure optimal audio output
        audioManager = getSystemService(Context.AUDIO_SERVICE) as AudioManager
        setupOptimalAudioOutput()

        // Enable edge-to-edge
        WindowCompat.setDecorFitsSystemWindows(window, false)

        // Apply settings: Keep screen on
        if (settings.keepScreenOn.value) {
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }

        // Get connection info from intent
        val address = intent.getStringExtra(EXTRA_HOST_ADDRESS) ?: run {
            Toast.makeText(this, getString(R.string.error_invalid_host), Toast.LENGTH_SHORT).show()
            finish()
            return
        }
        val port = intent.getIntExtra(EXTRA_HOST_PORT, 0)
        val name = intent.getStringExtra(EXTRA_HOST_NAME) ?: "Unknown"
        val token = intent.getStringExtra(EXTRA_HOST_TOKEN)
        val stun = intent.getStringExtra(EXTRA_HOST_STUN) ?: "stun:stun.l.google.com:19302"
        val sdpOffer = intent.getStringExtra(EXTRA_SDP_OFFER)

        val hostInfo = HostInfo(name, address, port, token = token, stunServer = stun)
        
        // Save last connection
        settings.lastHostIp = address
        settings.lastHostPort = port

        // Initialize WebRTC
        webRTCClient = WebRTCClient(this, lifecycleScope)

        // Initialize gyroscope and eco mode managers
        gyroManager = GyroscopeManager(this)
        ecoManager = EcoModeManager(this)
        ecoManager.start()

        // Wire gyro → DataChannel
        gyroManager.onDataMessage = { json ->
            webRTCClient.sendRawMessage(json)
        }
        // Activate gyro if setting is on
        if (settings.gyroEnabled.value) {
            gyroManager.enable()
        }

        setContent {
            StreamLinuxTheme {
                StreamScreen(
                    hostInfo = hostInfo,
                    sdpOffer = sdpOffer,
                    webRTCClient = webRTCClient,
                    settings = settings,
                    gyroManager = gyroManager,
                    ecoManager = ecoManager,
                    onSurfaceViewCreated = { renderer -> surfaceViewRenderer = renderer },
                    onDisconnect = { finish() },
                    onImmersiveMode = { immersive -> setImmersiveMode(immersive) }
                )
            }
        }
    }

    private fun setImmersiveMode(immersive: Boolean) {
        // Only apply if immersive mode is enabled in settings
        if (!settings.immersiveMode.value) return
        
        val windowInsetsController = WindowCompat.getInsetsController(window, window.decorView)
        windowInsetsController.systemBarsBehavior = 
            WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        
        if (immersive) {
            windowInsetsController.hide(WindowInsetsCompat.Type.systemBars())
        } else {
            windowInsetsController.show(WindowInsetsCompat.Type.systemBars())
        }
    }
    
    /**
     * Automatically configure optimal audio output:
     * - Request audio focus for media playback
     * - Detect Bluetooth A2DP, wired headset, or speaker
     * - Register callbacks for dynamic audio device changes (BT connect/disconnect)
     */
    private fun setupOptimalAudioOutput() {
        try {
            // Save previous state to restore later
            previousAudioMode = audioManager.mode
            previousSpeakerphone = audioManager.isSpeakerphoneOn
            
            // Request audio focus
            requestAudioFocus()
            
            // Detect and route to best available audio device
            routeAudioToOptimalDevice()
            
            // Register for dynamic audio device changes (Bluetooth connect/disconnect)
            registerAudioDeviceCallbacks()
            
            android.util.Log.d("StreamActivity", "Audio configured: mode=${audioManager.mode}, speaker=${audioManager.isSpeakerphoneOn}, focus=$hasAudioFocus")
        } catch (e: Exception) {
            android.util.Log.e("StreamActivity", "Failed to setup audio output", e)
        }
    }
    
    /**
     * Detect available audio output devices and route to the best one.
     * Priority: Bluetooth A2DP > Wired Headset > Speaker
     */
    private fun routeAudioToOptimalDevice() {
        try {
            val devices = audioManager.getDevices(AudioManager.GET_DEVICES_OUTPUTS)
            
            var hasBluetoothA2dp = false
            var hasWiredHeadset = false
            var bluetoothDevice: AudioDeviceInfo? = null
            
            for (device in devices) {
                when (device.type) {
                    AudioDeviceInfo.TYPE_BLUETOOTH_A2DP -> {
                        hasBluetoothA2dp = true
                        bluetoothDevice = device
                        android.util.Log.d("StreamActivity", "Found Bluetooth A2DP: ${device.productName}")
                    }
                    AudioDeviceInfo.TYPE_BLUETOOTH_SCO -> {
                        // SCO is for phone calls - we prefer A2DP but accept SCO
                        if (!hasBluetoothA2dp) {
                            bluetoothDevice = device
                            android.util.Log.d("StreamActivity", "Found Bluetooth SCO: ${device.productName}")
                        }
                    }
                    AudioDeviceInfo.TYPE_WIRED_HEADSET,
                    AudioDeviceInfo.TYPE_WIRED_HEADPHONES,
                    AudioDeviceInfo.TYPE_USB_HEADSET -> {
                        hasWiredHeadset = true
                        android.util.Log.d("StreamActivity", "Found wired headset: ${device.productName}")
                    }
                    AudioDeviceInfo.TYPE_BLE_HEADSET,
                    AudioDeviceInfo.TYPE_BLE_SPEAKER -> {
                        if (!hasBluetoothA2dp) {
                            hasBluetoothA2dp = true
                            bluetoothDevice = device
                            android.util.Log.d("StreamActivity", "Found BLE audio: ${device.productName}")
                        }
                    }
                }
            }
            
            when {
                hasBluetoothA2dp || bluetoothDevice != null -> {
                    // Route to Bluetooth
                    audioManager.mode = AudioManager.MODE_NORMAL
                    audioManager.isSpeakerphoneOn = false
                    
                    // On API 31+ we can explicitly set the communication device
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && bluetoothDevice != null) {
                        audioManager.setCommunicationDevice(bluetoothDevice)
                        android.util.Log.d("StreamActivity", "Set communication device to Bluetooth: ${bluetoothDevice.productName}")
                    }
                    
                    android.util.Log.d("StreamActivity", "Audio routed to Bluetooth")
                }
                hasWiredHeadset -> {
                    // Route to wired headset (happens automatically)
                    audioManager.mode = AudioManager.MODE_NORMAL
                    audioManager.isSpeakerphoneOn = false
                    
                    // Clear any explicit device routing on API 31+
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                        audioManager.clearCommunicationDevice()
                    }
                    
                    android.util.Log.d("StreamActivity", "Audio routed to wired headset")
                }
                else -> {
                    // No external audio - use speaker
                    audioManager.mode = AudioManager.MODE_NORMAL
                    audioManager.isSpeakerphoneOn = true
                    
                    // Clear any explicit device routing on API 31+
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                        audioManager.clearCommunicationDevice()
                    }
                    
                    // Ensure media volume is adequate
                    val maxVolume = audioManager.getStreamMaxVolume(AudioManager.STREAM_MUSIC)
                    val currentVolume = audioManager.getStreamVolume(AudioManager.STREAM_MUSIC)
                    if (currentVolume < maxVolume * 0.3) {
                        audioManager.setStreamVolume(
                            AudioManager.STREAM_MUSIC,
                            (maxVolume * 0.7).toInt(),
                            0
                        )
                        android.util.Log.d("StreamActivity", "Volume boosted to 70%")
                    }
                    
                    android.util.Log.d("StreamActivity", "Audio routed to speaker")
                }
            }
        } catch (e: Exception) {
            android.util.Log.e("StreamActivity", "Failed to route audio", e)
            // Fallback: just use speaker
            audioManager.mode = AudioManager.MODE_NORMAL
            audioManager.isSpeakerphoneOn = true
        }
    }
    
    /**
     * Register callbacks to detect when audio devices are connected/disconnected
     * (e.g., Bluetooth headphones connected after stream starts)
     */
    private fun registerAudioDeviceCallbacks() {
        // AudioDeviceCallback for dynamic device changes (API 23+)
        audioDeviceCallback = object : AudioDeviceCallback() {
            override fun onAudioDevicesAdded(addedDevices: Array<out AudioDeviceInfo>?) {
                addedDevices?.forEach { device ->
                    if (device.type in AUDIO_OUTPUT_DEVICE_TYPES && device.isSink) {
                        android.util.Log.d("StreamActivity", "Audio device connected: ${device.productName} (type=${device.type})")
                        routeAudioToOptimalDevice()
                    }
                }
            }

            override fun onAudioDevicesRemoved(removedDevices: Array<out AudioDeviceInfo>?) {
                removedDevices?.forEach { device ->
                    if (device.type in AUDIO_OUTPUT_DEVICE_TYPES) {
                        android.util.Log.d("StreamActivity", "Audio device disconnected: ${device.productName} (type=${device.type})")
                        routeAudioToOptimalDevice()
                    }
                }
            }
        }
        audioManager.registerAudioDeviceCallback(audioDeviceCallback, null)
        
        // Also register BroadcastReceiver for ACTION_AUDIO_BECOMING_NOISY
        // (triggered when headphones/BT disconnects - audio should go to speaker)
        bluetoothReceiver = object : BroadcastReceiver() {
            override fun onReceive(context: Context?, intent: Intent?) {
                when (intent?.action) {
                    AudioManager.ACTION_AUDIO_BECOMING_NOISY -> {
                        android.util.Log.d("StreamActivity", "Audio becoming noisy - device disconnected")
                        routeAudioToOptimalDevice()
                    }
                    BluetoothDevice.ACTION_ACL_CONNECTED -> {
                        android.util.Log.d("StreamActivity", "Bluetooth device ACL connected")
                        // Small delay to let A2DP profile connect
                        window.decorView.postDelayed({
                            routeAudioToOptimalDevice()
                        }, 1500)
                    }
                    BluetoothDevice.ACTION_ACL_DISCONNECTED -> {
                        android.util.Log.d("StreamActivity", "Bluetooth device ACL disconnected")
                        routeAudioToOptimalDevice()
                    }
                    BluetoothAdapter.ACTION_CONNECTION_STATE_CHANGED -> {
                        val state = intent.getIntExtra(BluetoothAdapter.EXTRA_CONNECTION_STATE, -1)
                        android.util.Log.d("StreamActivity", "Bluetooth connection state changed: $state")
                        if (state == BluetoothAdapter.STATE_CONNECTED) {
                            window.decorView.postDelayed({
                                routeAudioToOptimalDevice()
                            }, 1500)
                        } else if (state == BluetoothAdapter.STATE_DISCONNECTED) {
                            routeAudioToOptimalDevice()
                        }
                    }
                }
            }
        }
        
        val filter = IntentFilter().apply {
            addAction(AudioManager.ACTION_AUDIO_BECOMING_NOISY)
            addAction(BluetoothDevice.ACTION_ACL_CONNECTED)
            addAction(BluetoothDevice.ACTION_ACL_DISCONNECTED)
            addAction(BluetoothAdapter.ACTION_CONNECTION_STATE_CHANGED)
        }
        
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(bluetoothReceiver, filter, Context.RECEIVER_EXPORTED)
        } else {
            registerReceiver(bluetoothReceiver, filter)
        }
        
        android.util.Log.d("StreamActivity", "Audio device callbacks registered")
    }
    
    /**
     * Unregister audio device callbacks
     */
    private fun unregisterAudioDeviceCallbacks() {
        try {
            audioDeviceCallback?.let {
                audioManager.unregisterAudioDeviceCallback(it)
            }
            audioDeviceCallback = null
            
            bluetoothReceiver?.let {
                unregisterReceiver(it)
            }
            bluetoothReceiver = null
            
            // Clear communication device on API 31+
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                audioManager.clearCommunicationDevice()
            }
            
            android.util.Log.d("StreamActivity", "Audio device callbacks unregistered")
        } catch (e: Exception) {
            android.util.Log.e("StreamActivity", "Failed to unregister audio callbacks", e)
        }
    }
    
    /**
     * Request audio focus from the system.
     * This is essential for:
     * - Audio to play properly while other apps are in background
     * - Audio to be captured during screen recording
     * - Proper ducking/pausing of other audio sources
     */
    private fun requestAudioFocus() {
        if (hasAudioFocus) return
        
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                // Android 8.0+ uses AudioFocusRequest
                val audioAttributes = AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_MOVIE)
                    .build()
                
                audioFocusRequest = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
                    .setAudioAttributes(audioAttributes)
                    .setAcceptsDelayedFocusGain(true)
                    .setWillPauseWhenDucked(false)
                    .setOnAudioFocusChangeListener { focusChange ->
                        handleAudioFocusChange(focusChange)
                    }
                    .build()
                
                val result = audioManager.requestAudioFocus(audioFocusRequest!!)
                hasAudioFocus = (result == AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
                android.util.Log.d("StreamActivity", "Audio focus request (O+): granted=$hasAudioFocus")
            } else {
                // Legacy audio focus request
                @Suppress("DEPRECATION")
                val result = audioManager.requestAudioFocus(
                    { focusChange -> handleAudioFocusChange(focusChange) },
                    AudioManager.STREAM_MUSIC,
                    AudioManager.AUDIOFOCUS_GAIN
                )
                hasAudioFocus = (result == AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
                android.util.Log.d("StreamActivity", "Audio focus request (legacy): granted=$hasAudioFocus")
            }
        } catch (e: Exception) {
            android.util.Log.e("StreamActivity", "Failed to request audio focus", e)
        }
    }
    
    /**
     * Handle audio focus changes from other apps
     */
    private fun handleAudioFocusChange(focusChange: Int) {
        when (focusChange) {
            AudioManager.AUDIOFOCUS_GAIN -> {
                hasAudioFocus = true
                android.util.Log.d("StreamActivity", "Audio focus gained")
            }
            AudioManager.AUDIOFOCUS_LOSS -> {
                hasAudioFocus = false
                android.util.Log.d("StreamActivity", "Audio focus lost permanently")
            }
            AudioManager.AUDIOFOCUS_LOSS_TRANSIENT -> {
                // Temporary loss (e.g., phone call) - we can continue playing at lower volume
                android.util.Log.d("StreamActivity", "Audio focus lost temporarily")
            }
            AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK -> {
                // Can duck - continue playing at lower volume
                android.util.Log.d("StreamActivity", "Audio focus: should duck")
            }
        }
    }
    
    /**
     * Release audio focus
     */
    private fun releaseAudioFocus() {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                audioFocusRequest?.let {
                    audioManager.abandonAudioFocusRequest(it)
                }
            } else {
                @Suppress("DEPRECATION")
                audioManager.abandonAudioFocus(null)
            }
            hasAudioFocus = false
            android.util.Log.d("StreamActivity", "Audio focus released")
        } catch (e: Exception) {
            android.util.Log.e("StreamActivity", "Failed to release audio focus", e)
        }
    }
    
    /**
     * Restore previous audio configuration
     */
    private fun restoreAudioSettings() {
        try {
            // Unregister audio device callbacks
            unregisterAudioDeviceCallbacks()
            // Release audio focus
            releaseAudioFocus()
            // Restore previous audio mode
            audioManager.mode = previousAudioMode
            audioManager.isSpeakerphoneOn = previousSpeakerphone
            android.util.Log.d("StreamActivity", "Audio settings restored")
        } catch (e: Exception) {
            android.util.Log.e("StreamActivity", "Failed to restore audio settings", e)
        }
    }

    override fun onResume() {
        super.onResume()
        webRTCClient.resume()
        // Re-detect the best audio output without re-registering callbacks or
        // overwriting the saved previous state captured at onCreate.
        routeAudioToOptimalDevice()
    }

    override fun onPause() {
        super.onPause()
        webRTCClient.pause()
        // Don't release audio focus on pause - user may be multitasking
    }

    override fun onDestroy() {
        super.onDestroy()
        gyroManager.disable()
        ecoManager.stop()
        // Restore audio settings and release focus before destroying
        restoreAudioSettings()
        surfaceViewRenderer?.release()
        webRTCClient.release()
    }
}

@Composable
fun StreamScreen(
    hostInfo: HostInfo,
    sdpOffer: String?,
    webRTCClient: WebRTCClient,
    settings: AppSettings,
    gyroManager: GyroscopeManager,
    ecoManager: EcoModeManager,
    onSurfaceViewCreated: (SurfaceViewRenderer) -> Unit,
    onDisconnect: () -> Unit,
    onImmersiveMode: (Boolean) -> Unit
) {
    val context = LocalContext.current
    var controlsVisible by remember { mutableStateOf(true) }
    var showDisconnectDialog by remember { mutableStateOf(false) }
    var audioEnabled by remember { mutableStateOf(true) }
    
    // Get settings as state
    val showStats by settings.showStats.collectAsStateWithLifecycle()
    val autoReconnect by settings.autoReconnect.collectAsStateWithLifecycle()
    val immersiveMode by settings.immersiveMode.collectAsStateWithLifecycle()
    val gyroEnabled by settings.gyroEnabled.collectAsStateWithLifecycle()
    val ecoModeEnabled by settings.ecoModeEnabled.collectAsStateWithLifecycle()

    // Gyroscope and eco mode state
    val gyroIsActive by gyroManager.isEnabled.collectAsStateWithLifecycle()
    val ecoProfile by ecoManager.profile.collectAsStateWithLifecycle()
    
    // Connection state
    var connectionState by remember { mutableStateOf(ConnectionState.CONNECTING) }
    
    // Stream stats - collect from WebRTC client
    val webrtcStats by webRTCClient.stats.collectAsStateWithLifecycle()
    val streamStats = remember(webrtcStats, ecoProfile) {
        StreamStats(
            resolution = webrtcStats.resolution.ifEmpty { "Connecting..." },
            fps = if (webrtcStats.fps > 0) "${webrtcStats.fps.toInt()} fps" else "--",
            bitrate = if (webrtcStats.bitrate > 0) String.format("%.1f Mbps", webrtcStats.bitrate) else "--",
            latency = if (webrtcStats.rttMs > 0) "${webrtcStats.rttMs.toInt()} ms" else "--",
            packetsLost = if (webrtcStats.packetLoss > 0) String.format("%.1f%%", webrtcStats.packetLoss) else "0%",
            battery = "${ecoProfile.batteryPercent}%${if (ecoProfile.isCharging) " ⚡" else ""}",
            temperature = if (ecoProfile.temperatureCelsius > 0) String.format("%.1f°C", ecoProfile.temperatureCelsius) else "--"
        )
    }
    
    // Audio track reference for muting
    var currentAudioTrack by remember { mutableStateOf<org.webrtc.AudioTrack?>(null) }
    
    // Reference to the surface renderer
    var surfaceRenderer by remember { mutableStateOf<SurfaceViewRenderer?>(null) }
    
    // Auto-hide controls after delay
    LaunchedEffect(controlsVisible) {
        if (controlsVisible && immersiveMode) {
            delay(5000)
            controlsVisible = false
            onImmersiveMode(true)
        }
    }
    
    // Observe connection state
    LaunchedEffect(webRTCClient) {
        var wasConnected = false  // Track if we were ever successfully connected
        
        webRTCClient.connectionState.collect { state ->
            connectionState = state
            when (state) {
                ConnectionState.CONNECTED -> {
                    // Connected successfully - mark as having been connected
                    wasConnected = true
                    android.util.Log.d("StreamScreen", "Successfully connected!")
                }
                ConnectionState.FAILED -> {
                    // Only show toast and reconnect if we never successfully connected
                    if (!wasConnected) {
                        Toast.makeText(context, "No se pudo conectar al host. ¿El streaming está iniciado en Linux?", Toast.LENGTH_LONG).show()
                        // Auto-reconnect if enabled
                        if (autoReconnect) {
                            delay(3000)
                            webRTCClient.connect(hostInfo, sdpOffer)
                        }
                    } else {
                        // We were connected before - connection dropped
                        android.util.Log.d("StreamScreen", "Connection failed after being connected")
                    }
                }
                ConnectionState.DISCONNECTED -> {
                    // Only auto-reconnect if we were previously connected and auto-reconnect is enabled
                    if (wasConnected && autoReconnect) {
                        android.util.Log.d("StreamScreen", "Disconnected - waiting before reconnect...")
                        delay(5000)  // Wait longer before reconnecting
                        wasConnected = false  // Reset for new connection attempt
                        webRTCClient.connect(hostInfo, sdpOffer)
                    }
                }
                ConnectionState.SIGNALING -> {
                    // Waiting for host offer — transient state, no toast needed
                }
                else -> {}
            }
        }
    }
    
    // Connect to host
    LaunchedEffect(Unit) {
        webRTCClient.onVideoTrack = { videoTrack ->
            // Video track received - attach to renderer
            android.util.Log.d("StreamScreen", "Video track received! Attaching to renderer...")
            surfaceRenderer?.let { renderer ->
                videoTrack.addSink(renderer)
                android.util.Log.d("StreamScreen", "Video track attached to renderer!")
            } ?: android.util.Log.e("StreamScreen", "Renderer is null, cannot attach video track!")
        }
        webRTCClient.onAudioTrack = { audioTrack ->
            android.util.Log.d("StreamScreen", "Audio track received! Enabling stereo playback...")
            // Store reference for muting control
            currentAudioTrack = audioTrack
            // Enable audio track and set volume to max for stereo
            audioTrack.setEnabled(audioEnabled)
            audioTrack.setVolume(1.0) // Full volume on both channels (stereo)
            android.util.Log.d("StreamScreen", "Audio track enabled: ${audioTrack.enabled()}, volume set to 1.0")
        }
        webRTCClient.onStatsUpdate = { stats ->
            // Stats are automatically collected via StateFlow
            android.util.Log.d("StreamScreen", "Stats update: ${stats.resolution} @ ${stats.fps}fps")
        }
        webRTCClient.connect(hostInfo, sdpOffer)
    }
    
    // Handle audio toggle
    LaunchedEffect(audioEnabled) {
        currentAudioTrack?.let { track ->
            track.setEnabled(audioEnabled)
            android.util.Log.d("StreamScreen", "Audio ${if (audioEnabled) "enabled" else "muted"}")
        }
    }

    // Toggle gyroscope sensor based on setting
    LaunchedEffect(gyroEnabled) {
        if (gyroEnabled) gyroManager.enable() else gyroManager.disable()
    }

    // Eco mode: adapt bitrate/quality when battery profile changes
    LaunchedEffect(ecoProfile) {
        if (ecoModeEnabled) {
            webRTCClient.setBitrate(ecoProfile.maxBitrateKbps)
            android.util.Log.d("StreamScreen",
                "Eco mode [${ecoProfile.level}] → bitrate ${ecoProfile.maxBitrateKbps}kbps, " +
                "battery=${ecoProfile.batteryPercent}%, temp=${ecoProfile.temperatureCelsius}°C")
        }
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(Color.Black)
            .pointerInput(Unit) {
                detectTapGestures(
                    onTap = {
                        controlsVisible = !controlsVisible
                        onImmersiveMode(!controlsVisible)
                    }
                )
            }
    ) {
        // Video Surface
        AndroidView(
            factory = { ctx ->
                SurfaceViewRenderer(ctx).apply {
                    init(webRTCClient.getEglBase()?.eglBaseContext, null)
                    setScalingType(RendererCommon.ScalingType.SCALE_ASPECT_FIT)
                    setEnableHardwareScaler(true)
                    surfaceRenderer = this  // Save reference for video track
                    onSurfaceViewCreated(this)
                    android.util.Log.d("StreamScreen", "SurfaceViewRenderer created and initialized")
                }
            },
            modifier = Modifier.fillMaxSize()
        )
        
        // Connection loading overlay
        AnimatedVisibility(
            visible = connectionState == ConnectionState.CONNECTING,
            enter = fadeIn(),
            exit = fadeOut()
        ) {
            ConnectionLoadingOverlay(hostName = hostInfo.name)
        }

        // Reconnecting overlay (transparent, shown on top of last video frame)
        AnimatedVisibility(
            visible = connectionState == ConnectionState.RECONNECTING,
            enter = fadeIn(tween(300)),
            exit = fadeOut(tween(500))
        ) {
            ReconnectingOverlay()
        }
        
        // Controls Overlay
        AnimatedVisibility(
            visible = controlsVisible && connectionState == ConnectionState.CONNECTED,
            enter = fadeIn() + slideInVertically(),
            exit = fadeOut() + slideOutVertically()
        ) {
            StreamControlsOverlay(
                hostInfo = hostInfo,
                streamStats = streamStats,
                showStats = showStats,
                audioEnabled = audioEnabled,
                gyroActive = gyroIsActive,
                ecoActive = ecoModeEnabled,
                onToggleStats = { settings.setShowStats(!showStats) },
                onToggleAudio = { audioEnabled = !audioEnabled },
                onToggleGyro = {
                    if (gyroIsActive) gyroManager.disable() else gyroManager.enable()
                },
                onToggleEco = { settings.setEcoModeEnabled(!ecoModeEnabled) },
                onDisconnect = { showDisconnectDialog = true }
            )
        }
        
        // Disconnect confirmation dialog
        if (showDisconnectDialog) {
            DisconnectDialog(
                onConfirm = {
                    showDisconnectDialog = false
                    onDisconnect()
                },
                onDismiss = { showDisconnectDialog = false }
            )
        }
    }
}

@Composable
fun ConnectionLoadingOverlay(hostName: String) {
    val infiniteTransition = rememberInfiniteTransition(label = "loading")
    val alpha by infiniteTransition.animateFloat(
        initialValue = 0.3f,
        targetValue = 1f,
        animationSpec = infiniteRepeatable(
            animation = tween(1000),
            repeatMode = RepeatMode.Reverse
        ),
        label = "pulse"
    )
    
    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(Color.Black.copy(alpha = 0.85f)),
        contentAlignment = Alignment.Center
    ) {
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(24.dp)
        ) {
            // Animated connection icon
            Box(
                modifier = Modifier
                    .size(100.dp)
                    .clip(CircleShape)
                    .background(
                        Brush.linearGradient(
                            colors = listOf(
                                Color(0xFF6C63FF).copy(alpha = alpha),
                                Color(0xFF00D9FF).copy(alpha = alpha)
                            )
                        )
                    ),
                contentAlignment = Alignment.Center
            ) {
                Icon(
                    Icons.Default.Cast,
                    contentDescription = null,
                    tint = Color.White,
                    modifier = Modifier.size(48.dp)
                )
            }
            
            Text(
                text = stringResource(R.string.connecting),
                style = MaterialTheme.typography.headlineSmall,
                fontWeight = FontWeight.Bold,
                color = Color.White
            )
            
            Text(
                text = hostName,
                style = MaterialTheme.typography.bodyLarge,
                color = Color.White.copy(alpha = 0.7f)
            )
            
            CircularProgressIndicator(
                modifier = Modifier.size(32.dp),
                color = Color(0xFF6C63FF),
                strokeWidth = 3.dp
            )
        }
    }
}

@Composable
fun ReconnectingOverlay() {
    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(Color.Black.copy(alpha = 0.55f)),
        contentAlignment = Alignment.Center
    ) {
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(16.dp)
        ) {
            CircularProgressIndicator(
                modifier = Modifier.size(48.dp),
                color = Color(0xFF4B8CFF),
                strokeWidth = 4.dp
            )
            Text(
                text = "Reconectando…",
                style = MaterialTheme.typography.titleMedium,
                fontWeight = FontWeight.SemiBold,
                color = Color.White
            )
        }
    }
}

@Composable
fun StreamControlsOverlay(
    hostInfo: HostInfo,
    streamStats: StreamStats,
    showStats: Boolean,
    audioEnabled: Boolean,
    gyroActive: Boolean = false,
    ecoActive: Boolean = false,
    onToggleStats: () -> Unit,
    onToggleAudio: () -> Unit,
    onToggleGyro: () -> Unit = {},
    onToggleEco: () -> Unit = {},
    onDisconnect: () -> Unit
) {
    Box(modifier = Modifier.fillMaxSize()) {
        // Top bar with gradient
        Box(
            modifier = Modifier
                .fillMaxWidth()
                .align(Alignment.TopCenter)
                .background(
                    Brush.verticalGradient(
                        colors = listOf(
                            Color.Black.copy(alpha = 0.7f),
                            Color.Transparent
                        )
                    )
                )
                .statusBarsPadding()
                .padding(16.dp)
        ) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically
            ) {
                // Host info
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(12.dp)
                ) {
                    Box(
                        modifier = Modifier
                            .size(40.dp)
                            .clip(CircleShape)
                            .background(
                                Brush.linearGradient(
                                    colors = listOf(Color(0xFF6C63FF), Color(0xFF00D9FF))
                                )
                            ),
                        contentAlignment = Alignment.Center
                    ) {
                        Icon(
                            Icons.Default.Computer,
                            contentDescription = null,
                            tint = Color.White,
                            modifier = Modifier.size(20.dp)
                        )
                    }
                    
                    Column {
                        Text(
                            text = hostInfo.name,
                            style = MaterialTheme.typography.titleMedium,
                            fontWeight = FontWeight.Bold,
                            color = Color.White
                        )
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(4.dp)
                        ) {
                            Box(
                                modifier = Modifier
                                    .size(8.dp)
                                    .clip(CircleShape)
                                    .background(Color(0xFF4ADE80))
                            )
                            Text(
                                text = stringResource(R.string.connected),
                                style = MaterialTheme.typography.bodySmall,
                                color = Color(0xFF4ADE80)
                            )
                        }
                    }
                }
                
            }
        }
        
        // Stats panel (when visible)
        AnimatedVisibility(
            visible = showStats,
            enter = fadeIn() + expandVertically(),
            exit = fadeOut() + shrinkVertically(),
            modifier = Modifier
                .align(Alignment.TopEnd)
                .padding(top = 100.dp, end = 16.dp)
        ) {
            StatsPanel(stats = streamStats)
        }
        
        // Bottom controls with gradient
        Box(
            modifier = Modifier
                .fillMaxWidth()
                .align(Alignment.BottomCenter)
                .background(
                    Brush.verticalGradient(
                        colors = listOf(
                            Color.Transparent,
                            Color.Black.copy(alpha = 0.7f)
                        )
                    )
                )
                .navigationBarsPadding()
                .padding(24.dp)
        ) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceEvenly,
                verticalAlignment = Alignment.CenterVertically
            ) {
                // Audio toggle
                ControlButton(
                    icon = if (audioEnabled) Icons.Default.VolumeUp else Icons.Default.VolumeOff,
                    label = if (audioEnabled) 
                        stringResource(R.string.audio_on) 
                    else 
                        stringResource(R.string.audio_off),
                    isActive = audioEnabled,
                    onClick = onToggleAudio
                )

                // Gyroscope head-look toggle
                ControlButton(
                    icon = Icons.Default.ScreenRotation,
                    label = if (gyroActive) "Gyro ON" else "Gyro OFF",
                    isActive = gyroActive,
                    onClick = onToggleGyro
                )

                // Disconnect button (center)
                Box(
                    modifier = Modifier
                        .size(64.dp)
                        .clip(CircleShape)
                        .background(Color(0xFFEF4444))
                        .clickable(
                            indication = null,
                            interactionSource = remember { MutableInteractionSource() }
                        ) { onDisconnect() },
                    contentAlignment = Alignment.Center
                ) {
                    Icon(
                        Icons.Default.CallEnd,
                        contentDescription = stringResource(R.string.disconnect),
                        tint = Color.White,
                        modifier = Modifier.size(28.dp)
                    )
                }

                // Eco mode toggle
                ControlButton(
                    icon = Icons.Default.Eco,
                    label = if (ecoActive) "Eco ON" else "Eco OFF",
                    isActive = ecoActive,
                    onClick = onToggleEco
                )

                // Stats toggle
                ControlButton(
                    icon = Icons.Default.Speed,
                    label = stringResource(R.string.stream_stats),
                    isActive = showStats,
                    onClick = onToggleStats
                )
            }
        }
    }
}

@Composable
fun ControlButton(
    icon: ImageVector,
    label: String? = null,
    isActive: Boolean = true,
    onClick: () -> Unit
) {
    Column(
        horizontalAlignment = Alignment.CenterHorizontally,
        verticalArrangement = Arrangement.spacedBy(4.dp)
    ) {
        Box(
            modifier = Modifier
                .size(48.dp)
                .clip(CircleShape)
                .background(
                    if (isActive) Color.White.copy(alpha = 0.2f) 
                    else Color.White.copy(alpha = 0.1f)
                )
                .clickable(
                    indication = null,
                    interactionSource = remember { MutableInteractionSource() }
                ) { onClick() },
            contentAlignment = Alignment.Center
        ) {
            Icon(
                icon,
                contentDescription = label,
                tint = if (isActive) Color.White else Color.White.copy(alpha = 0.5f),
                modifier = Modifier.size(24.dp)
            )
        }
        label?.let {
            Text(
                text = it,
                style = MaterialTheme.typography.labelSmall,
                color = Color.White.copy(alpha = 0.7f)
            )
        }
    }
}

@Composable
fun StatsPanel(stats: StreamStats) {
    Card(
        modifier = Modifier.width(200.dp),
        shape = RoundedCornerShape(16.dp),
        colors = CardDefaults.cardColors(
            containerColor = Color.Black.copy(alpha = 0.8f)
        )
    ) {
        Column(
            modifier = Modifier.padding(16.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp)
        ) {
            Text(
                text = stringResource(R.string.stream_stats),
                style = MaterialTheme.typography.titleSmall,
                fontWeight = FontWeight.Bold,
                color = Color.White
            )
            
            StatItem(
                label = stringResource(R.string.resolution),
                value = stats.resolution
            )
            StatItem(
                label = stringResource(R.string.fps),
                value = stats.fps
            )
            StatItem(
                label = stringResource(R.string.bitrate),
                value = stats.bitrate
            )
            StatItem(
                label = stringResource(R.string.latency),
                value = stats.latency
            )
            StatItem(
                label = stringResource(R.string.packets_lost),
                value = stats.packetsLost
            )
            StatItem(
                label = "Batería",
                value = stats.battery
            )
            StatItem(
                label = "Temperatura",
                value = stats.temperature
            )
        }
    }
}

@Composable
fun StatItem(label: String, value: String) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.SpaceBetween
    ) {
        Text(
            text = label,
            style = MaterialTheme.typography.bodySmall,
            color = Color.White.copy(alpha = 0.6f)
        )
        Text(
            text = value,
            style = MaterialTheme.typography.bodySmall,
            fontWeight = FontWeight.Medium,
            color = Color.White
        )
    }
}

@Composable
fun DisconnectDialog(
    onConfirm: () -> Unit,
    onDismiss: () -> Unit
) {
    AlertDialog(
        onDismissRequest = onDismiss,
        icon = {
            Icon(
                Icons.Default.Warning,
                contentDescription = null,
                tint = Color(0xFFEF4444)
            )
        },
        title = {
            Text(
                text = stringResource(R.string.disconnect_title),
                fontWeight = FontWeight.Bold
            )
        },
        text = {
            Text(text = stringResource(R.string.disconnect_message))
        },
        confirmButton = {
            Button(
                onClick = onConfirm,
                colors = ButtonDefaults.buttonColors(
                    containerColor = Color(0xFFEF4444)
                )
            ) {
                Text(stringResource(R.string.disconnect))
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) {
                Text(stringResource(R.string.cancel))
            }
        },
        containerColor = MaterialTheme.colorScheme.surface,
        shape = RoundedCornerShape(20.dp)
    )
}

// Data class for stream statistics display
data class StreamStats(
    val resolution: String = "Connecting...",
    val fps: String = "--",
    val bitrate: String = "--",
    val latency: String = "--",
    val packetsLost: String = "0%",
    val battery: String = "--",
    val temperature: String = "--"
)
