package com.streamlinux.client.network

import android.content.Context
import android.util.Log
import com.streamlinux.client.settings.AppSettings
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import org.json.JSONObject
import android.media.AudioAttributes
import android.os.Build
import org.webrtc.*
import org.webrtc.audio.JavaAudioDeviceModule

/**
 * Connection state
 */
enum class ConnectionState {
    DISCONNECTED,
    CONNECTING,
    SIGNALING,
    CONNECTED,
    RECONNECTING,
    FAILED
}

/**
 * Stream statistics
 */
data class StreamStats(
    val rttMs: Double = 0.0,
    val bitrate: Double = 0.0,
    val fps: Double = 0.0,
    val resolution: String = "",
    val packetLoss: Double = 0.0
)

/**
 * WebRTC client for receiving stream from Linux host
 * Now with proper signaling support and settings integration
 */
class WebRTCClient(
    private val context: Context,
    private val scope: CoroutineScope
) {
    companion object {
        private const val TAG = "WebRTCClient"
    }
    
    // App settings
    private val settings = AppSettings.getInstance(context)

    // State
    private val _connectionState = MutableStateFlow(ConnectionState.DISCONNECTED)
    val connectionState: StateFlow<ConnectionState> = _connectionState

    private val _stats = MutableStateFlow(StreamStats())
    val stats: StateFlow<StreamStats> = _stats

    // Signaling client
    private var signalingClient: SignalingClient? = null

    // Stats delta tracking for incoming video bitrate
    private var prevBytesReceived: Long = 0L
    private var prevStatsTimestampMs: Long = 0L

    // WebRTC components
    private var peerConnectionFactory: PeerConnectionFactory? = null
    private var peerConnection: PeerConnection? = null
    private var eglBase: EglBase? = null
    private var videoSink: VideoSink? = null

    // Control channel
    private var dataChannel: DataChannel? = null

    // Connection info
    private var currentHost: HostInfo? = null
    private var pendingIceCandidates = mutableListOf<IceCandidate>()

    // Reconnection
    private var reconnectJob: Job? = null
    private var reconnectAttempts = 0
    private var statsJob: Job? = null

    // Callbacks
    var onVideoTrack: ((VideoTrack) -> Unit)? = null
    var onAudioTrack: ((AudioTrack) -> Unit)? = null
    var onControlMessage: ((String) -> Unit)? = null
    var onStatsUpdate: ((StreamStats) -> Unit)? = null

    init {
        initializeWebRTC()
    }

    private fun initializeWebRTC() {
        try {
            eglBase = EglBase.create()

            val options = PeerConnectionFactory.InitializationOptions.builder(context)
                .setEnableInternalTracer(settings.verboseLogging.value)
                .createInitializationOptions()
            PeerConnectionFactory.initialize(options)

            // Use hardware decoders based on settings
            val encoderFactory = DefaultVideoEncoderFactory(
                eglBase?.eglBaseContext,
                true,
                settings.preferH265.value // Enable H.265 if preferred
            )
            val decoderFactory = DefaultVideoDecoderFactory(eglBase?.eglBaseContext)

            // Configure audio device module for stereo media output
            // CRITICAL: Use USAGE_MEDIA so audio routes through A2DP (Bluetooth music)
            // instead of SCO (Bluetooth phone call) which is WebRTC's default
            val audioAttributes = AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_MEDIA)
                .setContentType(AudioAttributes.CONTENT_TYPE_MOVIE)
                .build()
            
            val audioDeviceModuleBuilder = JavaAudioDeviceModule.builder(context)
                .setUseStereoOutput(true)  // Enable stereo output
                .setUseStereoInput(false)   // We're not sending audio
                .setAudioRecordErrorCallback(null)
                .setAudioTrackErrorCallback(null)
                .setAudioAttributes(audioAttributes)
            
            val audioDeviceModule = audioDeviceModuleBuilder.createAudioDeviceModule()

            peerConnectionFactory = PeerConnectionFactory.builder()
                .setVideoEncoderFactory(encoderFactory)
                .setVideoDecoderFactory(decoderFactory)
                .setAudioDeviceModule(audioDeviceModule)
                .createPeerConnectionFactory()
            
            if (settings.verboseLogging.value) {
                Log.d(TAG, "WebRTC initialized with H.265=${settings.preferH265.value}, Stereo audio=true")
            }
        } catch (e: Exception) {
            Log.e(TAG, "Failed to initialize WebRTC", e)
        }
    }

    /**
     * Connect to host via signaling server
     */
    fun connect(host: HostInfo, offer: String? = null) {
        currentHost = host
        _connectionState.value = ConnectionState.CONNECTING
        
        if (settings.verboseLogging.value) {
            Log.d(TAG, "Connecting to host: ${host.address}:${host.port}")
            Log.d(TAG, "Settings: lowLatency=${settings.lowLatencyMode.value}, buffer=${settings.getBufferSizeMs()}ms")
        }

        // If we have a direct offer (from QR code), use it directly
        if (offer != null) {
            scope.launch(Dispatchers.IO) {
                try {
                    createPeerConnection(host)
                    setRemoteDescription(offer)
                } catch (e: Exception) {
                    Log.e(TAG, "Direct connection failed", e)
                    _connectionState.value = ConnectionState.FAILED
                }
            }
            return
        }

        // Otherwise, use signaling
        _connectionState.value = ConnectionState.SIGNALING
        
        signalingClient = SignalingClient(scope).apply {
            onConnected = {
                Log.d(TAG, "Signaling connected, waiting for host...")
                // Don't create peer connection yet - wait for offer from host
            }
            
            onRegistered = { peerId ->
                Log.d(TAG, "Registered as peer: $peerId, waiting for host...")
            }
            
            onHostJoined = { peerId, name ->
                Log.d(TAG, "Host joined: $name ($peerId)")
            }
            
            onHostLeft = {
                Log.d(TAG, "Host disconnected")
                _connectionState.value = ConnectionState.SIGNALING
            }
            
            onOffer = { sdp, fromPeerId ->
                Log.d(TAG, "Received offer from host: $fromPeerId")
                scope.launch(Dispatchers.IO) {
                    createPeerConnection(currentHost!!)
                    setRemoteDescription(sdp, fromPeerId)
                }
            }
            
            onAnswer = { sdp, fromPeerId ->
                Log.d(TAG, "Received answer from: $fromPeerId")
                scope.launch(Dispatchers.IO) {
                    val sessionDescription = SessionDescription(SessionDescription.Type.ANSWER, sdp)
                    peerConnection?.setRemoteDescription(createSdpObserver("Set remote answer"), sessionDescription)
                }
            }
            
            onIceCandidate = { candidate, sdpMid, sdpMLineIndex, fromPeerId ->
                Log.d(TAG, "Received ICE candidate from: $fromPeerId")
                val iceCandidate = IceCandidate(sdpMid, sdpMLineIndex, candidate)
                
                if (peerConnection?.remoteDescription != null) {
                    peerConnection?.addIceCandidate(iceCandidate)
                } else {
                    pendingIceCandidates.add(iceCandidate)
                }
            }
            
            onError = { error ->
                Log.e(TAG, "Signaling error: $error")
                // onDisconnected will fire right after (from SignalingClient.onFailure)
                // and handle state + reconnect logic — no need to set FAILED here
            }
            
            onDisconnected = {
                Log.d(TAG, "Signaling disconnected")
                when (_connectionState.value) {
                    ConnectionState.CONNECTED -> {
                        // Was streaming — try to reconnect signaling so host can reach us again
                        _connectionState.value = ConnectionState.RECONNECTING
                        reconnectJob?.cancel()
                        reconnectJob = scope.launch {
                            delay(2000)
                            Log.d(TAG, "Reconnecting signaling after unexpected drop …")
                            reconnectSignaling()
                        }
                    }
                    ConnectionState.SIGNALING -> {
                        // Still waiting for host - keep state, try reconnecting
                        Log.d(TAG, "Signaling closed while waiting for host — reconnecting")
                        reconnectJob?.cancel()
                        reconnectJob = scope.launch {
                            delay(3000)
                            reconnectSignaling()
                        }
                    }
                    else -> {
                        _connectionState.value = ConnectionState.DISCONNECTED
                    }
                }
            }
        }
        
        signalingClient?.connect(host)
    }

    private fun createPeerConnection(host: HostInfo) {
        // Use host's STUN server from QR code; always add a public fallback for resilience
        val iceServers = mutableListOf(
            PeerConnection.IceServer.builder(host.stunServer).createIceServer()
        )
        if (host.stunServer != "stun:stun.l.google.com:19302") {
            iceServers.add(PeerConnection.IceServer.builder("stun:stun.l.google.com:19302").createIceServer())
        }

        val config = PeerConnection.RTCConfiguration(iceServers).apply {
            sdpSemantics = PeerConnection.SdpSemantics.UNIFIED_PLAN
            continualGatheringPolicy = PeerConnection.ContinualGatheringPolicy.GATHER_CONTINUALLY
            bundlePolicy = PeerConnection.BundlePolicy.MAXBUNDLE
            rtcpMuxPolicy = PeerConnection.RtcpMuxPolicy.REQUIRE
            iceTransportsType = PeerConnection.IceTransportsType.ALL
            
            // Apply low latency mode settings
            if (settings.lowLatencyMode.value) {
                // Prioritize low latency over quality
                iceCandidatePoolSize = 1
                // Disable TCP candidates: UDP is faster and already tries RELAY if UDP fails
                tcpCandidatePolicy = PeerConnection.TcpCandidatePolicy.DISABLED
            } else {
                iceCandidatePoolSize = 5
            }
        }

        peerConnection = peerConnectionFactory?.createPeerConnection(config, object : PeerConnection.Observer {
            override fun onSignalingChange(state: PeerConnection.SignalingState?) {
                Log.d(TAG, "Signaling state: $state")
            }

            override fun onIceConnectionChange(state: PeerConnection.IceConnectionState?) {
                Log.d(TAG, "ICE connection state: $state")
                when (state) {
                    PeerConnection.IceConnectionState.CONNECTED,
                    PeerConnection.IceConnectionState.COMPLETED -> {
                        _connectionState.value = ConnectionState.CONNECTED
                        reconnectAttempts = 0
                        reconnectJob?.cancel()
                        reconnectJob = null
                        startStatsCollection()
                    }
                    PeerConnection.IceConnectionState.DISCONNECTED -> {
                        _connectionState.value = ConnectionState.RECONNECTING
                        // ICE may self-heal; if still RECONNECTING after 4 s, force a
                        // re-connection through the signaling server
                        reconnectJob?.cancel()
                        reconnectJob = scope.launch {
                            delay(4000)
                            if (_connectionState.value == ConnectionState.RECONNECTING) {
                                Log.w(TAG, "ICE still RECONNECTING after 4 s — rebuilding connection")
                                reconnectSignaling()
                            }
                        }
                    }
                    PeerConnection.IceConnectionState.FAILED -> {
                        Log.w(TAG, "ICE FAILED — rebuilding connection immediately")
                        _connectionState.value = ConnectionState.RECONNECTING
                        reconnectJob?.cancel()
                        reconnectJob = scope.launch {
                            delay(1000)
                            reconnectSignaling()
                        }
                    }
                    PeerConnection.IceConnectionState.CLOSED -> {
                        _connectionState.value = ConnectionState.DISCONNECTED
                    }
                    else -> {}
                }
            }

            override fun onIceConnectionReceivingChange(receiving: Boolean) {
                Log.d(TAG, "ICE receiving: $receiving")
            }

            override fun onIceGatheringChange(state: PeerConnection.IceGatheringState?) {
                Log.d(TAG, "ICE gathering state: $state")
            }

            override fun onIceCandidate(candidate: IceCandidate?) {
                candidate?.let {
                    Log.d(TAG, "Local ICE candidate: ${it.sdp}")
                    signalingClient?.sendIceCandidate(it.sdp, it.sdpMid ?: "0", it.sdpMLineIndex)
                }
            }

            override fun onIceCandidatesRemoved(candidates: Array<out IceCandidate>?) {
                Log.d(TAG, "ICE candidates removed")
            }

            override fun onAddStream(stream: MediaStream?) {
                // BUG-2 FIX: onAddStream is the old Plan-B API and fires in addition to
                // onAddTrack when using UNIFIED_PLAN — ignore it to avoid initialising
                // the renderer twice (which causes a black screen / flicker).
                Log.d(TAG, "onAddStream (deprecated, ignored in UNIFIED_PLAN): ${stream?.id}")
            }

            override fun onRemoveStream(stream: MediaStream?) {
                Log.d(TAG, "Stream removed")
            }

            override fun onDataChannel(channel: DataChannel?) {
                Log.d(TAG, "Data channel received: ${channel?.label()}")
                dataChannel = channel
                setupDataChannel()
            }

            override fun onRenegotiationNeeded() {
                Log.d(TAG, "Renegotiation needed")
            }

            override fun onAddTrack(receiver: RtpReceiver?, streams: Array<out MediaStream>?) {
                val track = receiver?.track()
                Log.d(TAG, "Track added: ${track?.kind()}")
                
                when (track) {
                    is VideoTrack -> {
                        scope.launch(Dispatchers.Main) {
                            onVideoTrack?.invoke(track)
                        }
                    }
                    is AudioTrack -> {
                        scope.launch(Dispatchers.Main) {
                            onAudioTrack?.invoke(track)
                        }
                    }
                }
            }
        })
        
        // Add receive-only transceivers for video and audio
        peerConnection?.addTransceiver(
            MediaStreamTrack.MediaType.MEDIA_TYPE_VIDEO,
            RtpTransceiver.RtpTransceiverInit(RtpTransceiver.RtpTransceiverDirection.RECV_ONLY)
        )
        peerConnection?.addTransceiver(
            MediaStreamTrack.MediaType.MEDIA_TYPE_AUDIO,
            RtpTransceiver.RtpTransceiverInit(RtpTransceiver.RtpTransceiverDirection.RECV_ONLY)
        )

        // BUG-3 FIX: Do NOT create a DataChannel here. Android is always the answerer;
        // creating a DataChannel as an answerer forces an immediate re-negotiation that
        // races with the in-progress SDP exchange and can break the connection.
        // The host creates the channel; we receive it via onDataChannel() below.

        Log.d(TAG, "PeerConnection created")
    }

    private fun setupDataChannel() {
        dataChannel?.registerObserver(object : DataChannel.Observer {
            override fun onBufferedAmountChange(amount: Long) {}

            override fun onStateChange() {
                Log.d(TAG, "Data channel state: ${dataChannel?.state()}")
            }

            override fun onMessage(buffer: DataChannel.Buffer?) {
                buffer?.let {
                    val data = ByteArray(it.data.remaining())
                    it.data.get(data)
                    val message = String(data)
                    Log.d(TAG, "Control message: $message")
                    scope.launch(Dispatchers.Main) {
                        onControlMessage?.invoke(message)
                    }
                }
            }
        })
    }

    private fun setRemoteDescription(sdp: String, fromPeerId: String? = null) {
        val sessionDescription = SessionDescription(SessionDescription.Type.OFFER, sdp)
        
        peerConnection?.setRemoteDescription(object : SdpObserver {
            override fun onCreateSuccess(p0: SessionDescription?) {}
            
            override fun onSetSuccess() {
                Log.d(TAG, "Remote description set successfully")
                
                // Add pending ICE candidates
                pendingIceCandidates.forEach { candidate ->
                    peerConnection?.addIceCandidate(candidate)
                }
                pendingIceCandidates.clear()
                
                createAnswer(fromPeerId)
            }
            
            override fun onCreateFailure(error: String?) {
                Log.e(TAG, "Create failure: $error")
                _connectionState.value = ConnectionState.FAILED
            }
            
            override fun onSetFailure(error: String?) {
                Log.e(TAG, "Set remote description failure: $error")
                _connectionState.value = ConnectionState.FAILED
            }
        }, sessionDescription)
    }

    private fun createAnswer(toPeerId: String? = null) {
        val constraints = MediaConstraints().apply {
            mandatory.add(MediaConstraints.KeyValuePair("OfferToReceiveVideo", "true"))
            mandatory.add(MediaConstraints.KeyValuePair("OfferToReceiveAudio", "true"))
        }
        
        peerConnection?.createAnswer(object : SdpObserver {
            override fun onCreateSuccess(sdp: SessionDescription?) {
                Log.d(TAG, "Answer created successfully")
                sdp?.let { setLocalDescription(it, toPeerId) }
            }
            
            override fun onSetSuccess() {}
            
            override fun onCreateFailure(error: String?) {
                Log.e(TAG, "Create answer failed: $error")
                _connectionState.value = ConnectionState.FAILED
            }
            
            override fun onSetFailure(error: String?) {}
        }, constraints)
    }

    private fun setLocalDescription(sdp: SessionDescription, toPeerId: String? = null) {
        peerConnection?.setLocalDescription(object : SdpObserver {
            override fun onCreateSuccess(p0: SessionDescription?) {}
            
            override fun onSetSuccess() {
                Log.d(TAG, "Local description set successfully")
                signalingClient?.sendAnswer(sdp.description, toPeerId)
            }
            
            override fun onCreateFailure(error: String?) {}
            
            override fun onSetFailure(error: String?) {
                Log.e(TAG, "Set local description failed: $error")
            }
        }, sdp)
    }
    
    private fun createSdpObserver(operation: String): SdpObserver {
        return object : SdpObserver {
            override fun onCreateSuccess(p0: SessionDescription?) {
                Log.d(TAG, "$operation: create success")
            }
            override fun onSetSuccess() {
                Log.d(TAG, "$operation: set success")
            }
            override fun onCreateFailure(error: String?) {
                Log.e(TAG, "$operation: create failure - $error")
            }
            override fun onSetFailure(error: String?) {
                Log.e(TAG, "$operation: set failure - $error")
            }
        }
    }

    private fun startStatsCollection() {
        // Cancel any previous stats loop before starting a new one (prevents duplicate
        // coroutines when ICE quickly cycles DISCONNECTED → CONNECTED on a network blip)
        statsJob?.cancel()
        // Reset delta state each time we start collecting
        prevBytesReceived = 0L
        prevStatsTimestampMs = 0L

        statsJob = scope.launch(Dispatchers.IO) {
            while (_connectionState.value == ConnectionState.CONNECTED) {
                peerConnection?.getStats { report ->
                    var bitrate = 0.0
                    var fps = 0.0
                    var rtt = 0.0
                    var resolution = ""
                    var packetLoss = 0.0

                    report.statsMap.values.forEach { stats ->
                        when (stats.type) {
                            "inbound-rtp" -> {
                                if (stats.members["kind"] == "video") {
                                    fps = (stats.members["framesPerSecond"] as? Double) ?: 0.0
                                    val width = stats.members["frameWidth"] as? Long ?: 0
                                    val height = stats.members["frameHeight"] as? Long ?: 0
                                    if (width > 0 && height > 0) {
                                        resolution = "${width}x${height}"
                                    }
                                    // Compute actual incoming video bitrate via bytesReceived delta
                                    val bytesReceived = (stats.members["bytesReceived"] as? Long) ?: 0L
                                    val nowMs = System.currentTimeMillis()
                                    if (prevBytesReceived > 0L && prevStatsTimestampMs > 0L) {
                                        val deltaBytes = bytesReceived - prevBytesReceived
                                        val deltaSec = (nowMs - prevStatsTimestampMs) / 1000.0
                                        if (deltaSec > 0.0 && deltaBytes >= 0) {
                                            bitrate = (deltaBytes * 8.0) / (deltaSec * 1_000_000.0) // Mbps
                                        }
                                    }
                                    prevBytesReceived = bytesReceived
                                    prevStatsTimestampMs = nowMs
                                }
                                val packetsLost = (stats.members["packetsLost"] as? Long) ?: 0
                                val packetsReceived = (stats.members["packetsReceived"] as? Long) ?: 1
                                if (packetsReceived > 0) {
                                    packetLoss = (packetsLost.toDouble() / packetsReceived) * 100
                                }
                            }
                            "candidate-pair" -> {
                                if (stats.members["state"] == "succeeded") {
                                    rtt = (stats.members["currentRoundTripTime"] as? Double)?.times(1000) ?: 0.0
                                }
                            }
                        }
                    }

                    val newStats = StreamStats(rtt, bitrate, fps, resolution, packetLoss)
                    _stats.value = newStats
                    scope.launch(Dispatchers.Main) {
                        onStatsUpdate?.invoke(newStats)
                    }
                }

                kotlinx.coroutines.delay(1000)
            }
        }
    }

    fun addIceCandidate(candidate: String, sdpMid: String, sdpMLineIndex: Int) {
        val iceCandidate = IceCandidate(sdpMid, sdpMLineIndex, candidate)
        if (peerConnection?.remoteDescription != null) {
            peerConnection?.addIceCandidate(iceCandidate)
        } else {
            pendingIceCandidates.add(iceCandidate)
        }
    }

    fun sendControlMessage(type: String, payload: JSONObject? = null) {
        val message = JSONObject().apply {
            put("type", type)
            put("timestamp", System.currentTimeMillis())
            payload?.let { put("payload", it) }
        }

        val buffer = DataChannel.Buffer(
            java.nio.ByteBuffer.wrap(message.toString().toByteArray()),
            false
        )
        dataChannel?.send(buffer)
    }

    /**
     * Send a raw JSON string over the control DataChannel.
     * Used for high-frequency data like gyroscope orientation.
     */
    fun sendRawMessage(json: String) {
        val dc = dataChannel ?: return
        if (dc.state() != DataChannel.State.OPEN) return
        val buf = DataChannel.Buffer(
            java.nio.ByteBuffer.wrap(json.toByteArray(Charsets.UTF_8)),
            false
        )
        dc.send(buf)
    }

    fun pause() = sendControlMessage("pause")
    fun resume() = sendControlMessage("resume")
    fun requestKeyframe() = sendControlMessage("request_keyframe")

    fun setQuality(preset: String) {
        sendControlMessage("set_quality", JSONObject().put("preset", preset))
    }

    fun setBitrate(bitrate: Int) {
        sendControlMessage("set_bitrate", JSONObject().put("bitrate", bitrate))
    }
    
    fun setAudioEnabled(enabled: Boolean) {
        sendControlMessage(if (enabled) "audio_enable" else "audio_disable")
    }

    fun getEglBase(): EglBase? = eglBase

    /**
     * Rebuild the signaling + peer connection after an unexpected drop.
     * Keeps the PeerConnectionFactory alive (expensive to recreate).
     */
    private fun reconnectSignaling() {
        val host = currentHost ?: run {
            Log.w(TAG, "reconnectSignaling: no currentHost, giving up")
            _connectionState.value = ConnectionState.FAILED
            return
        }

        val maxAttempts = 5
        if (reconnectAttempts >= maxAttempts) {
            Log.e(TAG, "Max reconnect attempts ($maxAttempts) reached")
            _connectionState.value = ConnectionState.FAILED
            reconnectAttempts = 0
            return
        }
        reconnectAttempts++

        val backoffMs = minOf(2000L * reconnectAttempts, 30_000L)
        Log.d(TAG, "reconnectSignaling: attempt $reconnectAttempts, backoff ${backoffMs}ms")

        // Tear down the existing peer connection (but keep factory + eglBase)
        signalingClient?.disconnect()
        signalingClient = null
        peerConnection?.close()
        peerConnection = null
        dataChannel = null
        pendingIceCandidates.clear()

        reconnectJob = scope.launch {
            delay(backoffMs)
            Log.d(TAG, "Reconnecting to ${host.address}:${host.port} …")
            _connectionState.value = ConnectionState.SIGNALING
            connect(host)
        }
    }

    fun disconnect() {
        reconnectJob?.cancel()
        reconnectJob = null
        reconnectAttempts = 0
        statsJob?.cancel()
        statsJob = null
        signalingClient?.disconnect()
        signalingClient = null
        
        dataChannel?.close()
        dataChannel = null

        peerConnection?.close()
        peerConnection = null

        _connectionState.value = ConnectionState.DISCONNECTED
    }

    fun release() {
        disconnect()

        peerConnectionFactory?.dispose()
        peerConnectionFactory = null

        eglBase?.release()
        eglBase = null
    }
}
