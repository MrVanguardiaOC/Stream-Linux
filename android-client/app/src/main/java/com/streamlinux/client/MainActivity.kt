package com.streamlinux.client

import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.animation.*
import androidx.compose.animation.core.*
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.*
import androidx.compose.material.icons.outlined.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.scale
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.streamlinux.client.R
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.streamlinux.client.network.LANDiscovery
import com.streamlinux.client.network.HostInfo
import com.streamlinux.client.network.ConnectionType
import com.streamlinux.client.settings.AppSettings
import com.streamlinux.client.ui.ConnectActivity
import com.streamlinux.client.ui.QRScanActivity
import com.streamlinux.client.ui.SettingsActivity
import com.streamlinux.client.ui.StreamActivity
import com.streamlinux.client.ui.theme.StreamLinuxTheme
import kotlinx.coroutines.launch

/**
 * Main activity - Modern host discovery and connection UI
 */
class MainActivity : ComponentActivity() {
    
    private lateinit var settings: AppSettings

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        
        settings = AppSettings.getInstance(this)

        setContent {
            // Get theme from settings
            val theme by settings.theme.collectAsStateWithLifecycle()
            
            StreamLinuxTheme(forcedTheme = theme) {
                Surface(
                    modifier = Modifier.fillMaxSize(),
                    color = MaterialTheme.colorScheme.background
                ) {
                    MainScreen(
                        onHostSelected = { host -> connectToHost(host) },
                        onScanQR = { startQRScan() },
                        onManualConnect = { startManualConnect() },
                        onSettings = { openSettings() }
                    )
                }
            }
        }
    }

    private fun connectToHost(host: HostInfo) {
        val intent = Intent(this, StreamActivity::class.java).apply {
            putExtra(StreamActivity.EXTRA_HOST_ADDRESS, host.address)
            putExtra(StreamActivity.EXTRA_HOST_PORT, host.port)
            putExtra(StreamActivity.EXTRA_HOST_NAME, host.name)
            putExtra(StreamActivity.EXTRA_HOST_TOKEN, host.token)
            putExtra(StreamActivity.EXTRA_HOST_STUN, host.stunServer)
        }
        startActivity(intent)
    }

    private fun startQRScan() {
        startActivity(Intent(this, QRScanActivity::class.java))
    }

    private fun startManualConnect() {
        startActivity(Intent(this, ConnectActivity::class.java))
    }

    private fun openSettings() {
        startActivity(Intent(this, SettingsActivity::class.java))
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun MainScreen(
    onHostSelected: (HostInfo) -> Unit,
    onScanQR: () -> Unit,
    onManualConnect: () -> Unit,
    onSettings: () -> Unit
) {
    var hosts by remember { mutableStateOf<List<HostInfo>>(emptyList()) }
    var isSearching by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    LaunchedEffect(Unit) {
        isSearching = true
        hosts = LANDiscovery.discover()
        isSearching = false
    }

    Box(modifier = Modifier.fillMaxSize()) {
        // Background gradient
        Box(
            modifier = Modifier
                .fillMaxSize()
                .background(
                    Brush.verticalGradient(
                        colors = listOf(
                            MaterialTheme.colorScheme.background,
                            MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.3f)
                        )
                    )
                )
        )

        Column(
            modifier = Modifier
                .fillMaxSize()
                .statusBarsPadding()
        ) {
            // Top App Bar
            ModernTopBar(
                onSettings = onSettings,
                onRefresh = {
                    scope.launch {
                        isSearching = true
                        hosts = LANDiscovery.discover()
                        isSearching = false
                    }
                },
                isSearching = isSearching
            )

            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(horizontal = 20.dp)
            ) {
                Spacer(modifier = Modifier.height(16.dp))

                // Header
                HeaderSection()

                Spacer(modifier = Modifier.height(24.dp))

                // Quick connect options
                ConnectionOptionsRow(
                    onScanQR = onScanQR,
                    onManualConnect = onManualConnect
                )

                Spacer(modifier = Modifier.height(24.dp))

                // Hosts list
                HostsSection(
                    hosts = hosts,
                    isSearching = isSearching,
                    onHostSelected = onHostSelected,
                    onRefresh = {
                        scope.launch {
                            isSearching = true
                            hosts = LANDiscovery.discover()
                            isSearching = false
                        }
                    }
                )
            }
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ModernTopBar(
    onSettings: () -> Unit,
    onRefresh: () -> Unit,
    isSearching: Boolean
) {
    TopAppBar(
        title = {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Box(
                    modifier = Modifier
                        .size(36.dp)
                        .clip(RoundedCornerShape(10.dp))
                        .background(MaterialTheme.colorScheme.primary),
                    contentAlignment = Alignment.Center
                ) {
                    Icon(
                        Icons.Filled.ScreenShare,
                        contentDescription = null,
                        tint = Color.White,
                        modifier = Modifier.size(20.dp)
                    )
                }
                Spacer(modifier = Modifier.width(10.dp))
                Column {
                    Text(
                        stringResource(R.string.app_name),
                        style = MaterialTheme.typography.titleLarge,
                        fontWeight = FontWeight.Bold
                    )
                    Text(
                        stringResource(R.string.screen_streaming),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            }
        },
        actions = {
            IconButton(onClick = onRefresh, enabled = !isSearching) {
                if (isSearching) {
                    CircularProgressIndicator(
                        modifier = Modifier.size(22.dp),
                        strokeWidth = 2.dp,
                        color = MaterialTheme.colorScheme.primary
                    )
                } else {
                    Icon(
                        Icons.Outlined.Refresh,
                        contentDescription = "Refresh",
                        tint = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            }
            IconButton(onClick = onSettings) {
                Icon(
                    Icons.Outlined.Settings,
                    contentDescription = "Settings",
                    tint = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
        },
        colors = TopAppBarDefaults.topAppBarColors(containerColor = Color.Transparent)
    )
}

@Composable
fun HeaderSection() {
    Column {
        // Animated LAN discovery badge
        Surface(
            shape = RoundedCornerShape(20.dp),
            color = MaterialTheme.colorScheme.secondaryContainer
        ) {
            Row(
                modifier = Modifier.padding(horizontal = 10.dp, vertical = 5.dp),
                horizontalArrangement = Arrangement.spacedBy(6.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                val pulse = rememberInfiniteTransition(label = "badge_pulse")
                val dotAlpha by pulse.animateFloat(
                    initialValue = 0.35f, targetValue = 1f,
                    animationSpec = infiniteRepeatable(tween(700), RepeatMode.Reverse),
                    label = "dot_a"
                )
                Box(
                    modifier = Modifier
                        .size(7.dp)
                        .alpha(dotAlpha)
                        .clip(CircleShape)
                        .background(MaterialTheme.colorScheme.secondary)
                )
                Text(
                    "LAN · Descubrimiento automático",
                    style = MaterialTheme.typography.labelSmall,
                    fontWeight = FontWeight.Medium,
                    color = MaterialTheme.colorScheme.onSecondaryContainer
                )
            }
        }
        Spacer(modifier = Modifier.height(10.dp))
        Text(
            text = stringResource(R.string.header_title),
            style = MaterialTheme.typography.headlineMedium,
            fontWeight = FontWeight.Bold
        )
        Spacer(modifier = Modifier.height(6.dp))
        Text(
            text = stringResource(R.string.header_subtitle),
            style = MaterialTheme.typography.bodyLarge,
            color = MaterialTheme.colorScheme.onSurfaceVariant
        )
    }
}

@Composable
fun ConnectionOptionsRow(onScanQR: () -> Unit, onManualConnect: () -> Unit) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.spacedBy(12.dp)
    ) {
        ConnectOptionTile(
            modifier = Modifier.weight(1f),
            icon = Icons.Outlined.QrCodeScanner,
            title = stringResource(R.string.scan_qr),
            subtitle = stringResource(R.string.scan_qr_desc),
            accentColor = MaterialTheme.colorScheme.primary,
            onClick = onScanQR
        )
        ConnectOptionTile(
            modifier = Modifier.weight(1f),
            icon = Icons.Outlined.Edit,
            title = stringResource(R.string.manual_connect),
            subtitle = stringResource(R.string.manual_connect_desc),
            accentColor = MaterialTheme.colorScheme.secondary,
            onClick = onManualConnect
        )
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ConnectOptionTile(
    modifier: Modifier = Modifier,
    icon: ImageVector,
    title: String,
    subtitle: String,
    accentColor: Color,
    onClick: () -> Unit
) {
    Card(
        onClick = onClick,
        modifier = modifier.height(110.dp),
        shape = RoundedCornerShape(18.dp),
        colors = CardDefaults.cardColors(
            containerColor = MaterialTheme.colorScheme.surface
        ),
        elevation = CardDefaults.cardElevation(defaultElevation = 0.dp),
        border = androidx.compose.foundation.BorderStroke(
            1.dp, MaterialTheme.colorScheme.outline.copy(alpha = 0.5f)
        )
    ) {
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(16.dp),
            verticalArrangement = Arrangement.SpaceBetween
        ) {
            Box(
                modifier = Modifier
                    .size(32.dp)
                    .clip(RoundedCornerShape(8.dp))
                    .background(accentColor.copy(alpha = 0.15f)),
                contentAlignment = Alignment.Center
            ) {
                Icon(
                    icon,
                    contentDescription = null,
                    tint = accentColor,
                    modifier = Modifier.size(18.dp)
                )
            }
            Column {
                Text(
                    title,
                    style = MaterialTheme.typography.titleSmall,
                    fontWeight = FontWeight.SemiBold,
                    color = MaterialTheme.colorScheme.onSurface
                )
                Text(
                    subtitle,
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
        }
    }
}

@Composable
fun HostsSection(
    hosts: List<HostInfo>,
    isSearching: Boolean,
    onHostSelected: (HostInfo) -> Unit,
    onRefresh: () -> Unit
) {
    Column(modifier = Modifier.fillMaxSize()) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically
        ) {
            Text(stringResource(R.string.title_available_hosts), style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
            if (hosts.isNotEmpty()) {
                Surface(shape = RoundedCornerShape(12.dp), color = MaterialTheme.colorScheme.primaryContainer) {
                    Text(
                        stringResource(R.string.hosts_found_short, hosts.size),
                        style = MaterialTheme.typography.labelMedium,
                        modifier = Modifier.padding(horizontal = 12.dp, vertical = 4.dp),
                        color = MaterialTheme.colorScheme.onPrimaryContainer
                    )
                }
            }
        }

        Spacer(modifier = Modifier.height(12.dp))

        AnimatedContent(
            targetState = when {
                isSearching -> "searching"
                hosts.isEmpty() -> "empty"
                else -> "list"
            },
            transitionSpec = { fadeIn(tween(300)) togetherWith fadeOut(tween(300)) },
            label = "hosts_content"
        ) { state ->
            when (state) {
                "searching" -> SearchingState()
                "empty" -> EmptyState(onRefresh = onRefresh)
                "list" -> HostsList(hosts = hosts, onHostSelected = onHostSelected)
            }
        }
    }
}

@Composable
fun SearchingState() {
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 48.dp),
        contentAlignment = Alignment.Center
    ) {
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(22.dp)
        ) {
            // Three staggered concentric ripple rings
            Box(
                contentAlignment = Alignment.Center,
                modifier = Modifier.size(132.dp)
            ) {
                val infiniteTransition = rememberInfiniteTransition(label = "ripple")
                // One phase value drives all three rings with a 1/3-period offset each
                val phase by infiniteTransition.animateFloat(
                    initialValue = 0f, targetValue = 1f,
                    animationSpec = infiniteRepeatable(
                        tween(1800, easing = LinearEasing), RepeatMode.Restart
                    ),
                    label = "phase"
                )
                val primaryColor = MaterialTheme.colorScheme.primary
                listOf(0f, 1f / 3f, 2f / 3f).forEach { offset ->
                    val frac = (phase + offset) % 1f
                    Box(
                        modifier = Modifier
                            .size(132.dp)
                            .scale(0.3f + frac * 1.1f)
                            .alpha((1f - frac) * 0.42f)
                            .clip(CircleShape)
                            .background(primaryColor)
                    )
                }
                // Center icon container
                Box(
                    modifier = Modifier
                        .size(66.dp)
                        .clip(CircleShape)
                        .background(primaryColor.copy(alpha = 0.14f)),
                    contentAlignment = Alignment.Center
                ) {
                    Icon(
                        Icons.Filled.Wifi,
                        contentDescription = null,
                        modifier = Modifier.size(32.dp),
                        tint = primaryColor
                    )
                }
            }
            Column(
                horizontalAlignment = Alignment.CenterHorizontally,
                verticalArrangement = Arrangement.spacedBy(4.dp)
            ) {
                Text(
                    stringResource(R.string.searching_hosts),
                    style = MaterialTheme.typography.titleMedium,
                    fontWeight = FontWeight.SemiBold
                )
                Text(
                    stringResource(R.string.searching_subtitle),
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    textAlign = TextAlign.Center
                )
            }
        }
    }
}

@Composable
fun EmptyState(onRefresh: () -> Unit) {
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 48.dp),
        contentAlignment = Alignment.Center
    ) {
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(16.dp)
        ) {
            Box(
                modifier = Modifier
                    .size(88.dp)
                    .clip(CircleShape)
                    .background(MaterialTheme.colorScheme.surfaceVariant),
                contentAlignment = Alignment.Center
            ) {
                Icon(
                    Icons.Outlined.DesktopAccessDisabled,
                    contentDescription = null,
                    modifier = Modifier.size(44.dp),
                    tint = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
            Column(horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(4.dp)) {
                Text(
                    stringResource(R.string.no_hosts_found),
                    style = MaterialTheme.typography.titleMedium,
                    fontWeight = FontWeight.SemiBold
                )
                Text(
                    stringResource(R.string.no_hosts_hint),
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    textAlign = TextAlign.Center
                )
            }
            FilledTonalButton(
                onClick = onRefresh,
                shape = RoundedCornerShape(12.dp)
            ) {
                Icon(Icons.Filled.Refresh, contentDescription = null, modifier = Modifier.size(18.dp))
                Spacer(modifier = Modifier.width(8.dp))
                Text(stringResource(R.string.action_retry))
            }
        }
    }
}

@Composable
fun HostsList(hosts: List<HostInfo>, onHostSelected: (HostInfo) -> Unit) {
    LazyColumn(
        verticalArrangement = Arrangement.spacedBy(12.dp),
        contentPadding = PaddingValues(bottom = 24.dp)
    ) {
        items(hosts, key = { "${it.address}:${it.port}" }) { host ->
            ModernHostCard(host = host, onClick = { onHostSelected(host) })
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ModernHostCard(host: HostInfo, onClick: () -> Unit) {
    val isUSB = host.connectionType == ConnectionType.USB || host.isUSB

    val accentColor = when {
        isUSB              -> Color(0xFFE5A50A)   // amber — USB
        host.isActive && !host.hasClients -> MaterialTheme.colorScheme.secondary  // green — available
        host.isActive && host.hasClients  -> MaterialTheme.colorScheme.primary    // blue — in use
        else               -> MaterialTheme.colorScheme.onSurfaceVariant          // muted
    }

    val statusText = when {
        isUSB -> stringResource(R.string.status_usb)
        host.isActive && !host.hasClients -> stringResource(R.string.status_streaming)
        host.isActive && host.hasClients  -> stringResource(R.string.status_in_use)
        else  -> stringResource(R.string.status_detected)
    }

    val infiniteTransition = rememberInfiniteTransition(label = "dot")
    val dotAlpha by infiniteTransition.animateFloat(
        initialValue = 0.55f, targetValue = 1f,
        animationSpec = infiniteRepeatable(tween(1200, easing = FastOutSlowInEasing), RepeatMode.Reverse),
        label = "alpha"
    )

    Card(
        onClick = onClick,
        modifier = Modifier.fillMaxWidth(),
        shape = RoundedCornerShape(18.dp),
        colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
        elevation = CardDefaults.cardElevation(defaultElevation = 0.dp),
        border = androidx.compose.foundation.BorderStroke(
            width = if (isUSB) 1.5.dp else 1.dp,
            color = if (isUSB) accentColor.copy(alpha = 0.50f)
                    else MaterialTheme.colorScheme.outline.copy(alpha = 0.4f)
        )
    ) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .padding(16.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(14.dp)
        ) {
            // Leading icon box
            Box(
                modifier = Modifier
                    .size(48.dp)
                    .clip(RoundedCornerShape(14.dp))
                    .background(accentColor.copy(alpha = 0.12f)),
                contentAlignment = Alignment.Center
            ) {
                Icon(
                    imageVector = when {
                        isUSB        -> Icons.Filled.Usb
                        host.isActive -> Icons.Filled.Cast
                        else          -> Icons.Filled.Computer
                    },
                    contentDescription = null,
                    modifier = Modifier.size(26.dp),
                    tint = accentColor
                )
            }

            // Info
            Column(modifier = Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(3.dp)) {
                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text(
                        host.name,
                        style = MaterialTheme.typography.titleSmall,
                        fontWeight = FontWeight.SemiBold,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                        modifier = Modifier.weight(1f, fill = false)
                    )
                    // Status chip
                    Surface(
                        shape = RoundedCornerShape(6.dp),
                        color = accentColor.copy(alpha = 0.12f)
                    ) {
                        Text(
                            statusText,
                            style = MaterialTheme.typography.labelSmall,
                            fontWeight = FontWeight.Bold,
                            color = accentColor,
                            modifier = Modifier.padding(horizontal = 7.dp, vertical = 3.dp)
                        )
                    }
                }
                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                    Icon(
                        imageVector = if (isUSB) Icons.Filled.Usb else Icons.Outlined.Lan,
                        contentDescription = null,
                        modifier = Modifier.size(12.dp),
                        tint = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                    Text(
                        text = if (isUSB) stringResource(R.string.usb_ultra_low_latency)
                               else "${host.address}:${host.port}",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
                // Extra USB quality row
                if (isUSB) {
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        Row(horizontalArrangement = Arrangement.spacedBy(2.dp), verticalAlignment = Alignment.Bottom) {
                            repeat(4) { i ->
                                Box(
                                    modifier = Modifier
                                        .width(3.dp)
                                        .height((6 + i * 3).dp)
                                        .clip(RoundedCornerShape(1.dp))
                                        .background(accentColor.copy(alpha = 0.8f))
                                )
                            }
                        }
                        Text(
                            stringResource(R.string.status_best_quality),
                            style = MaterialTheme.typography.labelSmall,
                            color = accentColor.copy(alpha = 0.75f)
                        )
                    }
                }
            }

            // Live dot + chevron
            Column(
                horizontalAlignment = Alignment.CenterHorizontally,
                verticalArrangement = Arrangement.spacedBy(6.dp)
            ) {
                if (isUSB || host.isActive) {
                    Box(
                        modifier = Modifier
                            .size(10.dp)
                            .clip(CircleShape)
                            .background(accentColor.copy(alpha = dotAlpha))
                    )
                } else {
                    Box(
                        modifier = Modifier
                            .size(10.dp)
                            .clip(CircleShape)
                            .background(MaterialTheme.colorScheme.onSurfaceVariant.copy(alpha = 0.35f))
                    )
                }
                Icon(
                    Icons.Filled.ChevronRight,
                    contentDescription = null,
                    tint = MaterialTheme.colorScheme.onSurfaceVariant,
                    modifier = Modifier.size(18.dp)
                )
            }
        }
    }
}
