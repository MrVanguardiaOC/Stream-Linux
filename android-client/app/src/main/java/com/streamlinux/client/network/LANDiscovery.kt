package com.streamlinux.client.network

import android.content.Context
import android.util.Log
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Socket
import java.net.URL
import org.json.JSONObject

/**
 * Connection type for host
 */
enum class ConnectionType {
    USB,    // Connected via USB (ADB port forwarding) - fastest, most stable
    WIFI,   // Connected via WiFi LAN - good for wireless
    UNKNOWN // Connection type not determined
}

/**
 * Host information discovered via LAN, USB, or QR code
 */
data class HostInfo(
    val name: String,
    val address: String,
    val port: Int,
    val fingerprint: String = "",
    val isActive: Boolean = false,      // True if host is actively streaming
    val hasClients: Boolean = false,    // True if host already has connected clients
    val connectionType: ConnectionType = ConnectionType.UNKNOWN,  // USB or WiFi
    val isUSB: Boolean = false,         // Quick check for USB connection
    val token: String? = null,          // Optional auth token from QR code
    val stunServer: String = "stun:stun.l.google.com:19302"  // STUN server from QR
) {
    /**
     * Get display name with connection type indicator
     */
    fun getDisplayName(): String {
        return when (connectionType) {
            ConnectionType.USB -> "⚡ $name (USB)"
            ConnectionType.WIFI -> "📶 $name"
            ConnectionType.UNKNOWN -> name
        }
    }
    
    /**
     * Get connection quality description
     */
    fun getConnectionQuality(): String {
        return when (connectionType) {
            ConnectionType.USB -> "USB • Ultra-low latency"
            ConnectionType.WIFI -> "WiFi • ${address}"
            ConnectionType.UNKNOWN -> address
        }
    }
}

/**
 * LAN and USB discovery for finding stream-linux hosts
 */
object LANDiscovery {
    private const val TAG = "LANDiscovery"
    private const val DISCOVERY_PORT = 54321
    private const val MULTICAST_ADDRESS = "239.255.42.42"
    private const val DISCOVERY_TIMEOUT_MS = 3000L
    private const val DISCOVERY_MESSAGE = "STREAMLINUX_DISCOVER"
    private const val HTTP_TIMEOUT_MS = 2000
    private const val SCAN_TIMEOUT_MS = 800   // shorter timeout for subnet sweep
    private const val USB_CHECK_TIMEOUT_MS = 500
    
    // USB connection uses localhost with ADB port forwarding
    private const val USB_ADDRESS = "127.0.0.1"

    /**
     * Discover hosts on the local network AND via USB
     * USB connections are prioritized as they're faster and more stable
     */
    suspend fun discover(): List<HostInfo> = coroutineScope {
        val allHosts = mutableMapOf<String, HostInfo>()  // Key by address to avoid duplicates
        
        // Run all discovery methods in parallel
        val usbDeferred = async { discoverViaUSB() }
        val udpDeferred = async { discoverViaUDP() }
        val httpDeferred = async { discoverActiveHosts() }
        
        try {
            // USB discovery first (highest priority)
            val usbHost = usbDeferred.await()
            if (usbHost != null) {
                // USB connection found - add with special key to keep it separate
                allHosts["USB:${USB_ADDRESS}"] = usbHost
                Log.d(TAG, "✓ USB host found: ${usbHost.name}")
            }
            
            // Collect results from network methods
            val udpHosts = udpDeferred.await()
            val httpHosts = httpDeferred.await()
            
            // Add UDP discovered hosts
            for (host in udpHosts) {
                allHosts[host.address] = host.copy(connectionType = ConnectionType.WIFI)
            }
            
            // Merge/update with HTTP discovered hosts (they have isActive=true)
            for (host in httpHosts) {
                val existingHost = allHosts[host.address]
                if (existingHost != null) {
                    // Update existing host with active status
                    allHosts[host.address] = existingHost.copy(
                        isActive = host.isActive,
                        hasClients = host.hasClients,
                        name = if (host.name.isNotEmpty()) host.name else existingHost.name
                    )
                } else {
                    allHosts[host.address] = host.copy(connectionType = ConnectionType.WIFI)
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "Discovery error", e)
        }
        
        // Return sorted: USB first, then active hosts, then by name
        allHosts.values.sortedWith(
            compareByDescending<HostInfo> { it.connectionType == ConnectionType.USB }
                .thenByDescending { it.isActive }
                .thenBy { it.name.lowercase() }
        )
    }
    
    /**
     * Check for USB connection via ADB port forwarding
     * This checks if localhost:54321 is available (ADB forward from host)
     */
    private suspend fun discoverViaUSB(): HostInfo? = withContext(Dispatchers.IO) {
        try {
            // Try to connect to localhost - if ADB forwarding is set up, this will work
            val socket = Socket()
            socket.connect(InetSocketAddress(USB_ADDRESS, DISCOVERY_PORT), USB_CHECK_TIMEOUT_MS)
            socket.close()
            
            // Connection successful - USB forwarding is active
            Log.d(TAG, "USB connection detected on localhost:$DISCOVERY_PORT")
            
            // Try to get host info from the server
            data class HostEntry(val name: String, val isActive: Boolean)
            val hostEntry: HostEntry = try {
                val url = URL("http://$USB_ADDRESS:$DISCOVERY_PORT/hosts")
                val connection = url.openConnection() as HttpURLConnection
                connection.connectTimeout = USB_CHECK_TIMEOUT_MS
                connection.readTimeout = USB_CHECK_TIMEOUT_MS
                
                if (connection.responseCode == HttpURLConnection.HTTP_OK) {
                    val response = connection.inputStream.bufferedReader().readText()
                    val json = JSONObject(response)
                    val hostsArray = json.optJSONArray("hosts")
                    if (hostsArray != null && hostsArray.length() > 0) {
                        val first = hostsArray.getJSONObject(0)
                        HostEntry(
                            name = first.optString("name", "Linux Host (USB)"),
                            isActive = true
                        )
                    } else {
                        // Signaling server running but no Python host registered yet
                        return@withContext null
                    }
                } else {
                    return@withContext null
                }
            } catch (e: Exception) {
                // Cannot reach HTTP endpoint — TCP connected but HTTP failed; use minimal info
                HostEntry(name = "Linux Host (USB)", isActive = true)
            }
            
            return@withContext HostInfo(
                name = hostEntry.name,
                address = USB_ADDRESS,
                port = DISCOVERY_PORT,
                isActive = hostEntry.isActive,
                connectionType = ConnectionType.USB,
                isUSB = true
            )
        } catch (e: Exception) {
            // No USB connection available
            Log.d(TAG, "No USB connection: ${e.message}")
            return@withContext null
        }
    }

    /**
     * Discover hosts via UDP broadcast.
     * The server responds with JSON: {"type":"STREAMLINUX_HOST","name":"...","port":54321}
     */
    private suspend fun discoverViaUDP(): List<HostInfo> = withContext(Dispatchers.IO) {
        val hosts = mutableListOf<HostInfo>()

        try {
            withTimeout(DISCOVERY_TIMEOUT_MS) {
                val socket = DatagramSocket()
                socket.broadcast = true
                socket.soTimeout = DISCOVERY_TIMEOUT_MS.toInt()

                val message = DISCOVERY_MESSAGE.toByteArray()
                val broadcastAddress = InetAddress.getByName("255.255.255.255")
                val packet = DatagramPacket(message, message.size, broadcastAddress, DISCOVERY_PORT)
                socket.send(packet)
                Log.d(TAG, "UDP broadcast sent to 255.255.255.255:$DISCOVERY_PORT")

                val buffer = ByteArray(1024)
                val receivePacket = DatagramPacket(buffer, buffer.size)

                try {
                    while (true) {
                        socket.receive(receivePacket)
                        val senderIp = receivePacket.address.hostAddress ?: continue
                        val response = String(receivePacket.data, 0, receivePacket.length)
                        Log.d(TAG, "UDP response from $senderIp: ${response.take(200)}")

                        try {
                            // Try JSON response (new server with UDP responder)
                            val json = JSONObject(response)
                            val msgType = json.optString("type", "")
                            if (msgType == "STREAMLINUX_HOST" || json.has("port")) {
                                val port = json.optInt("port", DISCOVERY_PORT)
                                val name = json.optString("name", "StreamLinux Host")
                                // has_host=false means signaling server running but no Python host registered
                                val hasHost = json.optBoolean("has_host", true)
                                if (!hasHost) {
                                    Log.d(TAG, "UDP: server at $senderIp has no registered host, skipping")
                                } else if (!hosts.any { it.address == senderIp }) {
                                    hosts.add(HostInfo(
                                        name = name,
                                        address = senderIp,
                                        port = port,
                                        isActive = true,
                                        connectionType = ConnectionType.WIFI
                                    ))
                                    Log.d(TAG, "✓ UDP discovered: $name @ $senderIp:$port")
                                }
                            } else {
                                // Legacy text format or unknown JSON
                                val parsed = parseHostInfo(response, senderIp)
                                if (parsed != null && !hosts.any { it.address == senderIp }) {
                                    hosts.add(parsed.copy(connectionType = ConnectionType.WIFI))
                                }
                            }
                        } catch (e: Exception) {
                            // Plain text response or parse error
                            if (!hosts.any { it.address == senderIp }) {
                                hosts.add(HostInfo(
                                    name = "StreamLinux Host",
                                    address = senderIp,
                                    port = DISCOVERY_PORT,
                                    isActive = true,
                                    connectionType = ConnectionType.WIFI
                                ))
                            }
                        }
                    }
                } catch (e: Exception) {
                    // Timeout or socket closed — normal end of receive loop
                }

                socket.close()
            }
        } catch (e: Exception) {
            Log.d(TAG, "UDP discovery finished: ${e.message}")
        }

        hosts
    }

    /**
     * Query signaling server for active hosts via HTTP.
     * Uses the open /discover endpoint (no token required) for automatic discovery.
     */
    private suspend fun discoverActiveHosts(): List<HostInfo> = withContext(Dispatchers.IO) {
        val hosts = mutableListOf<HostInfo>()

        // Build the full .1–.254 range for the detected subnet(s)
        val localAddresses = getFullSubnetRange()

        // Probe all addresses in parallel; limit to 40 concurrent to avoid hammering
        val batchSize = 40
        localAddresses.chunked(batchSize).forEach { batch ->
            val jobs = batch.map { address ->
                async {
                    try {
                        // Open endpoint — no token needed; short timeout for fast scanning
                        queryHostsFromServer("http://$address/discover", SCAN_TIMEOUT_MS)
                    } catch (e: Exception) {
                        emptyList()
                    }
                }
            }
            val results = jobs.awaitAll()
            for (result in results) {
                hosts.addAll(result)
            }
        }

        hosts.distinctBy { it.address }
    }

    /**
     * Query a specific signaling server for active hosts
     */
    private fun queryHostsFromServer(serverUrl: String, timeoutMs: Int = HTTP_TIMEOUT_MS): List<HostInfo> {
        val hosts = mutableListOf<HostInfo>()
        
        try {
            val url = URL(serverUrl)
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "GET"
            connection.connectTimeout = timeoutMs
            connection.readTimeout = timeoutMs
            
            if (connection.responseCode == HttpURLConnection.HTTP_OK) {
                val response = connection.inputStream.bufferedReader().readText()
                val json = JSONObject(response)
                val hostsArray = json.optJSONArray("hosts")
                
                if (hostsArray != null) {
                    for (i in 0 until hostsArray.length()) {
                        val hostJson = hostsArray.getJSONObject(i)
                        // Extract the server address from the URL
                        val serverAddress = url.host
                        
                        hosts.add(HostInfo(
                            name = hostJson.optString("name", "StreamLinux Host"),
                            address = serverAddress,
                            port = url.port.takeIf { it > 0 } ?: DISCOVERY_PORT,
                            isActive = true,  // Being in the hosts list means Python is registered
                            hasClients = hostJson.optBoolean("has_clients", false)
                        ))
                    }
                }
            }
            connection.disconnect()
        } catch (e: Exception) {
            // Server not available
        }
        
        return hosts
    }

    /**
     * Build the full .1–.254 range for every subnet the device is on.
     * Returns strings like "192.168.1.138:54321".
     */
    private fun getFullSubnetRange(): List<String> {
        val addresses = mutableListOf<String>()
        try {
            val interfaces = java.net.NetworkInterface.getNetworkInterfaces()
            while (interfaces.hasMoreElements()) {
                val iface = interfaces.nextElement()
                if (iface.isLoopback || !iface.isUp) continue

                for (addr in iface.inetAddresses) {
                    if (addr is java.net.Inet4Address && !addr.isLoopbackAddress) {
                        val hostAddress = addr.hostAddress ?: continue
                        val parts = hostAddress.split('.')
                        if (parts.size != 4) continue
                        val prefix = "${parts[0]}.${parts[1]}.${parts[2]}"
                        // Full .1–.254 sweep
                        for (i in 1..254) {
                            val candidate = "$prefix.$i:$DISCOVERY_PORT"
                            if (!addresses.contains(candidate)) {
                                addresses.add(candidate)
                            }
                        }
                        Log.d(TAG, "Scanning subnet $prefix.0/24 (${addresses.size} total candidates)")
                    }
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "getFullSubnetRange error: ${e.message}")
        }

        if (addresses.isEmpty()) {
            // Fallback: common ranges
            for (prefix in listOf("192.168.1", "192.168.0", "10.0.0")) {
                for (i in 1..254) addresses.add("$prefix.$i:$DISCOVERY_PORT")
            }
        }
        return addresses
    }

    /**
     * @deprecated Use getFullSubnetRange() instead
     */
    private fun getLocalNetworkRange(): List<String> = getFullSubnetRange()

    /**
     * Query hosts from a known server address
     */
    suspend fun discoverFromServer(serverAddress: String, serverPort: Int): List<HostInfo> = 
        withContext(Dispatchers.IO) {
            queryHostsFromServer("http://$serverAddress:$serverPort/hosts")
        }

    /**
     * Send a Wake-on-LAN magic packet for [mac] via the signaling server at
     * [serverAddress]:[serverPort]/wol.  
     * Call this when the last-known host is not found during discover() and
     * AppSettings.lastHostMac is set.
     *
     * @return true if the server accepted the request (HTTP 200/204).
     */
    suspend fun sendWakeOnLAN(
        serverAddress: String,
        serverPort: Int,
        mac: String,
        broadcast: String = "255.255.255.255",
        times: Int = 3
    ): Boolean = withContext(Dispatchers.IO) {
        try {
            val url = URL("http://$serverAddress:$serverPort/wol")
            val body = JSONObject().apply {
                put("mac", mac)
                put("broadcast", broadcast)
                put("port", 9)
                put("times", times)
            }.toString().toByteArray(Charsets.UTF_8)

            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "POST"
            connection.doOutput = true
            connection.setRequestProperty("Content-Type", "application/json")
            connection.setRequestProperty("Content-Length", body.size.toString())
            connection.connectTimeout = HTTP_TIMEOUT_MS
            connection.readTimeout = HTTP_TIMEOUT_MS
            connection.outputStream.use { it.write(body) }

            val code = connection.responseCode
            connection.disconnect()
            Log.d(TAG, "WoL request for $mac → HTTP $code")
            code in 200..204
        } catch (e: Exception) {
            Log.e(TAG, "WoL request failed for $mac: ${e.message}")
            false
        }
    }

    /**
     * Parse host info from discovery response or QR code
     */
    fun parseHostInfo(json: String, defaultAddress: String = ""): HostInfo? {
        return try {
            val obj = JSONObject(json)
            
            // Extract token properly - optString returns "" for null, not null
            val tokenValue = if (obj.has("token") && !obj.isNull("token")) {
                obj.getString("token").takeIf { it.isNotEmpty() }
            } else {
                null
            }
            
            // Also try 'host' field for address (some QR formats use 'host')
            val address = obj.optString("address", "").ifEmpty {
                obj.optString("host", defaultAddress)
            }
            
            Log.e(TAG, "PARSED QR - address: $address, port: ${obj.optInt("port")}, token: ${tokenValue?.take(8) ?: "NULL"}...")
            
            HostInfo(
                name = obj.optString("name", "Unknown"),
                address = address,
                port = obj.optInt("port", 0),
                fingerprint = obj.optString("fingerprint", ""),
                isActive = obj.optBoolean("active", false),
                hasClients = obj.optBoolean("has_clients", false),
                token = tokenValue,
                stunServer = obj.optString("stun_server", "stun:stun.l.google.com:19302")
            )
        } catch (e: Exception) {
            Log.e(TAG, "Error parsing host info: ${e.message}", e)
            null
        }
    }
}
