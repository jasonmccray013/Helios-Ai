package com.heliosai.connect.ui

import android.Manifest
import android.content.Intent
import android.net.Uri
import android.os.Build
import androidx.camera.core.CameraSelector
import androidx.camera.core.ImageAnalysis
import androidx.camera.core.Preview
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.camera.view.PreviewView
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.content.ContextCompat
import com.heliosai.connect.HeliosAiConnectForegroundService
import com.heliosai.connect.core.AgentStateStore
import com.heliosai.connect.core.ConnectionState
import com.heliosai.connect.core.DeviceCredential
import com.heliosai.connect.core.GatewayEndpoint
import com.heliosai.connect.core.PairingOffer
import com.heliosai.connect.network.HeliosAiGatewayDiscovery
import com.heliosai.connect.pairing.PairingPayloadParser
import com.heliosai.connect.pairing.PairingStorage
import com.google.mlkit.vision.barcode.BarcodeScannerOptions
import com.google.mlkit.vision.barcode.BarcodeScanning
import com.google.mlkit.vision.barcode.common.Barcode
import com.google.mlkit.vision.common.InputImage
import kotlinx.coroutines.launch
import java.util.concurrent.Executors

import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import androidx.navigation.compose.rememberNavController
import androidx.compose.ui.draw.clip
import kotlinx.coroutines.delay
import androidx.compose.animation.*
import androidx.compose.animation.core.*
import androidx.compose.material3.Icon
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Circle
import androidx.compose.material.icons.filled.Send
import com.heliosai.connect.ui.theme.HeliosStateColors



@Composable
fun HolographicBackground() {
    AndroidView(
        factory = { ctx ->
            WebView(ctx).apply {
                settings.javaScriptEnabled = true
                settings.allowFileAccess = true
                settings.allowContentAccess = true
                settings.domStorageEnabled = true
                webViewClient = WebViewClient()
                setBackgroundColor(android.graphics.Color.TRANSPARENT)
                loadUrl("file:///android_asset/web_background/index.html")
            }
        },
        modifier = Modifier.fillMaxSize()
    )
}

@Composable
fun HeliosAiConnectApp(
    onRequestCameraPermission: () -> Unit,
    onRequestNotificationPermission: () -> Unit,
    onStartService: () -> Unit,
) {
    val context = LocalContext.current
    val lifecycleOwner = LocalLifecycleOwner.current
    val discovery = remember { HeliosAiGatewayDiscovery(context) }
    val storage = remember { PairingStorage(context) }
    val connectionState by AgentStateStore.connectionState.collectAsState()
    val gateway by AgentStateStore.gateway.collectAsState()
    val credential by AgentStateStore.credential.collectAsState()
    val pairingOffer by AgentStateStore.pairingOffer.collectAsState()
    val status by AgentStateStore.statusText.collectAsState()
    val lastError by AgentStateStore.lastError.collectAsState()
    val logs by AgentStateStore.logs.collectAsState()

    var showManual by rememberSaveable { mutableStateOf(false) }
    var manualHost by rememberSaveable { mutableStateOf("") }
    var manualPort by rememberSaveable { mutableStateOf("8765") }
    var manualCode by rememberSaveable { mutableStateOf("") }
    var scanError by rememberSaveable { mutableStateOf<String?>(null) }
    var discovering by rememberSaveable { mutableStateOf(false) }
    var discoveryMessage by rememberSaveable { mutableStateOf<String?>(null) }

    DisposableEffect(Unit) {
        onDispose { discovery.stop() }
    }

    // Permission results arrive via MainActivity launchers; re-check on every
    // ON_RESUME so granting in the system dialog updates this UI. A plain
    // remember{} here froze the initial values and made Allow/Continue look dead.
    var permissionTick by remember { mutableStateOf(0) }
    DisposableEffect(lifecycleOwner) {
        val observer = androidx.lifecycle.LifecycleEventObserver { _, event ->
            if (event == androidx.lifecycle.Lifecycle.Event.ON_RESUME) permissionTick++
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }
    val cameraGranted = remember(permissionTick) { ContextCompat.checkSelfPermission(context, Manifest.permission.CAMERA) == android.content.pm.PackageManager.PERMISSION_GRANTED }
    val notificationsGranted = remember(permissionTick) { Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU || ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) == android.content.pm.PackageManager.PERMISSION_GRANTED }
    
    val setupMissing = listOfNotNull(
        if (!cameraGranted) "Camera" else null,
        if (!notificationsGranted) "Notifications" else null,
    )

    val navController = rememberNavController()

    // Determine start destination
    val startDest = when {
        setupMissing.isNotEmpty() -> "permissions"
        credential != null -> "home"
        else -> "welcome"
    }

    LaunchedEffect(credential) {
        if (credential != null && navController.currentDestination?.route != "home" && navController.currentDestination?.route != "connected_anim") {
            navController.navigate("connected_anim") {
                popUpTo(0)
            }
        }
    }

    Box(modifier = Modifier.fillMaxSize()) {
        // Render 3D Background
        HolographicBackground()

        // UI Overlay
        NavHost(
            navController = navController, 
            startDestination = startDest,
            modifier = Modifier.fillMaxSize(),
            enterTransition = { fadeIn(tween(500)) },
            exitTransition = { fadeOut(tween(500)) }
        ) {
            composable("permissions") {
                StartupPermissionsScreen(
                    missingItems = setupMissing,
                    cameraGranted = cameraGranted,
                    notificationsGranted = notificationsGranted,
                    onRequestCameraPermission = onRequestCameraPermission,
                    onRequestNotificationPermission = onRequestNotificationPermission,
                    onContinue = { 
                        if (credential != null) navController.navigate("home") { popUpTo(0) }
                        else navController.navigate("welcome") { popUpTo(0) }
                    }
                )
            }
            composable("welcome") {
                WelcomeScreen(
                    onNext = { navController.navigate("about") }
                )
            }
            composable("about") {
                AboutScreen(
                    onNext = { navController.navigate("connect") }
                )
            }
            composable("connect") {
                // If they have an offer, jump to pairing
                if (pairingOffer != null) {
                    PairingPendingScreen(
                        offer = pairingOffer!!,
                        gateway = gateway,
                        state = connectionState,
                        status = status,
                        error = lastError,
                        onRequestPairing = onStartService,
                        onCancel = { AgentStateStore.setPairingOffer(null) },
                    )
                } else if (showManual) {
                    ManualConnectDialog(
                        host = manualHost, port = manualPort, code = manualCode,
                        onHostChange = { manualHost = it }, onPortChange = { manualPort = it }, onCodeChange = { manualCode = it },
                        onDismiss = { showManual = false },
                        onConnect = {
                            val p = manualPort.toIntOrNull()
                            if (manualHost.isBlank() || p == null || p !in 1..65535) {
                                AgentStateStore.setError("Enter a valid PC IP/host and port (1-65535).")
                                discoveryMessage = "Enter a valid PC IP/host and port (1-65535)."
                                return@ManualConnectDialog
                            }
                            AgentStateStore.setGateway(GatewayEndpoint(name = "Helios-Ai PC", host = manualHost.trim(), port = p))
                            if (manualCode.isNotBlank()) {
                                // Broken-camera path: desktop Add Device shows a
                                // 6-digit code; PAIR_REQUEST carries it and the
                                // gateway issues the credential on match.
                                AgentStateStore.setPairingOffer(PairingOffer(
                                    service = "helios-ai-connect",
                                    host = manualHost.trim(),
                                    port = p,
                                    pairingToken = "",
                                    pairingCode = manualCode.trim(),
                                    expiresInSeconds = 0,
                                    createdAt = "",
                                ))
                                AgentStateStore.setStatus("Pairing code entered")
                            } else {
                                AgentStateStore.setStatus("Manual endpoint selected")
                            }
                            onStartService()
                            showManual = false
                            navController.navigate("pairing_pending")
                        }
                    )
                } else {
                    ConnectChoiceScreen(
                        discovering = discovering,
                        discoveryMessage = discoveryMessage,
                        onScanQr = {
                            if (!cameraGranted) onRequestCameraPermission()
                            navController.navigate("scanner")
                        },
                        onEnterIp = { showManual = true },
                        onFindLocal = {
                            discovering = true
                            discoveryMessage = "Searching this Wi-Fi network for Helios-Ai…"
                            AgentStateStore.setError(null)
                            discovery.start(
                                onFound = {
                                    discovering = false
                                    discoveryMessage = "Found ${it.name} at ${it.host}:${it.port}. Connecting…"
                                    AgentStateStore.setGateway(it)
                                    AgentStateStore.setStatus("Gateway found by discovery")
                                    onStartService()
                                    navController.navigate("pairing_pending")
                                },
                                onError = {
                                    discovering = false
                                    discoveryMessage = it
                                    AgentStateStore.setError(it)
                                }
                            )
                        }
                    )
                }
            }
            composable("scanner") {
                QrScannerScreen(
                    onBack = { navController.popBackStack() },
                    onRequestPermission = onRequestCameraPermission,
                    errorText = scanError,
                    onScanned = { raw ->
                        val offer = PairingPayloadParser.parse(raw)
                        if (offer == null) {
                            scanError = "That QR code does not look like a Helios-Ai pairing code."
                            AgentStateStore.setError(scanError)
                        } else {
                            scanError = null
                            storage.saveGatewayHint(offer)
                            AgentStateStore.setPairingOffer(offer)
                            AgentStateStore.setGateway(GatewayEndpoint(name = "Helios-Ai PC", host = offer.host, port = offer.port))
                            AgentStateStore.setStatus("Pairing payload loaded")
                            navController.popBackStack()
                        }
                    }
                )
            }
            composable("pairing_pending") {
                PairingStatusScreen(
                    gateway = gateway,
                    state = connectionState,
                    status = status,
                    error = lastError,
                    onRetry = onStartService,
                    onCancel = {
                        context.startService(Intent(context, HeliosAiConnectForegroundService::class.java).apply {
                            action = HeliosAiConnectForegroundService.ACTION_STOP
                        })
                        navController.navigate("connect") { popUpTo(0) }
                    },
                )
            }
            composable("connected_anim") {
                ConnectedAnimatedScreen(
                    onFinished = {
                        if (credential != null) navController.navigate("home") { popUpTo(0) }
                        else navController.navigate("pairing_pending") { popUpTo(0) }
                    }
                )
            }
            composable("home") {
                if (credential != null) {
                    ConnectedScreen(
                        credential = credential!!,
                        gateway = gateway,
                        state = connectionState,
                        logs = logs,
                        status = status,
                        onDisconnect = {
                            storage.clearCredential()
                            storage.clearGatewayHint()
                            AgentStateStore.setCredential(null)
                            AgentStateStore.setPairingOffer(null)
                            context.startService(Intent(context, HeliosAiConnectForegroundService::class.java).apply {
                                action = HeliosAiConnectForegroundService.ACTION_STOP
                            })
                            navController.navigate("connect") { popUpTo(0) }
                        },
                        onOpenPermissions = {
                            val intent = Intent(android.provider.Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
                                data = Uri.fromParts("package", context.packageName, null)
                                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                            }
                            context.startActivity(intent)
                        },
                        onOpenChat = { navController.navigate("chat") }
                    )
                } else {
                    PairingStatusScreen(
                        gateway = gateway,
                        state = connectionState,
                        status = status,
                        error = lastError,
                        onRetry = onStartService,
                        onCancel = { navController.navigate("connect") { popUpTo(0) } },
                    )
                }
            }
            composable("chat") {
                ChatScreen(
                    onBack = { navController.popBackStack() },
                    onSendMessage = { text ->
                        val intent = Intent(context, HeliosAiConnectForegroundService::class.java).apply {
                            action = HeliosAiConnectForegroundService.ACTION_SEND_CHAT
                            putExtra(HeliosAiConnectForegroundService.EXTRA_CHAT_TEXT, text)
                        }
                        context.startService(intent)
                    }
                )
            }
        }
    }
}

// --- NEW ONBOARDING SCREENS ---

@Composable
fun GlassCard(content: @Composable () -> Unit) {
    Card(
        modifier = Modifier.fillMaxWidth().padding(horizontal = 24.dp),
        colors = CardDefaults.cardColors(
            containerColor = androidx.compose.ui.graphics.Color.Black.copy(alpha = 0.55f),
            contentColor = MaterialTheme.colorScheme.onSurface,
        ),
        shape = RoundedCornerShape(24.dp),
        border = androidx.compose.foundation.BorderStroke(1.dp, MaterialTheme.colorScheme.primary.copy(alpha = 0.3f))
    ) {
        Column(modifier = Modifier.padding(24.dp), horizontalAlignment = Alignment.CenterHorizontally) {
            content()
        }
    }
}

@Composable
fun WelcomeScreen(onNext: () -> Unit) {
    Column(modifier = Modifier.fillMaxSize(), verticalArrangement = Arrangement.Center, horizontalAlignment = Alignment.CenterHorizontally) {
        Text("HELIOS-AI", style = MaterialTheme.typography.displayLarge, fontWeight = FontWeight.Black, color = MaterialTheme.colorScheme.primary)
        Text("CONNECT", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Light, color = MaterialTheme.colorScheme.secondary)
        Spacer(modifier = Modifier.height(60.dp))
        GlassCard {
            Text("Welcome to the neural bridge.", style = MaterialTheme.typography.bodyLarge, color = androidx.compose.ui.graphics.Color.White)
            Spacer(modifier = Modifier.height(24.dp))
            Button(onClick = onNext, modifier = Modifier.fillMaxWidth()) {
                Text("Get Started")
            }
        }
    }
}

@Composable
fun AboutScreen(onNext: () -> Unit) {
    Column(modifier = Modifier.fillMaxSize(), verticalArrangement = Arrangement.Center, horizontalAlignment = Alignment.CenterHorizontally) {
        GlassCard {
            Text("Hardware Bridge", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold, color = MaterialTheme.colorScheme.primary)
            Spacer(modifier = Modifier.height(16.dp))
            Text("This agent acts as a secure physical bridge between your Android device and your PC's Helios-Ai.", color = androidx.compose.ui.graphics.Color.White, textAlign = androidx.compose.ui.text.style.TextAlign.Center)
            Spacer(modifier = Modifier.height(24.dp))
            Button(onClick = onNext, modifier = Modifier.fillMaxWidth()) {
                Text("Next")
            }
        }
    }
}

@Composable
fun ConnectChoiceScreen(
    discovering: Boolean = false,
    discoveryMessage: String? = null,
    onScanQr: () -> Unit,
    onEnterIp: () -> Unit,
    onFindLocal: () -> Unit,
) {
    Column(modifier = Modifier.fillMaxSize(), verticalArrangement = Arrangement.Center, horizontalAlignment = Alignment.CenterHorizontally) {
        GlassCard {
            Text("Pair Device", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold, color = MaterialTheme.colorScheme.primary)
            Spacer(modifier = Modifier.height(24.dp))
            Button(onClick = onScanQr, modifier = Modifier.fillMaxWidth()) { Text("Scan QR Code") }
            Spacer(modifier = Modifier.height(12.dp))
            OutlinedButton(onClick = onFindLocal, enabled = !discovering, modifier = Modifier.fillMaxWidth()) {
                Text(if (discovering) "Searching…" else "Auto Discover")
            }
            discoveryMessage?.let { msg ->
                Spacer(Modifier.height(12.dp))
                Text(msg, color = androidx.compose.ui.graphics.Color.White, textAlign = androidx.compose.ui.text.style.TextAlign.Center)
            }
            Spacer(modifier = Modifier.height(12.dp))
            TextButton(onClick = onEnterIp) { Text("Enter IP Manually") }
        }
    }
}

@Composable
fun PairingStatusScreen(
    gateway: GatewayEndpoint?,
    state: ConnectionState,
    status: String,
    error: String?,
    onRetry: () -> Unit,
    onCancel: () -> Unit,
) {
    Column(modifier = Modifier.fillMaxSize(), verticalArrangement = Arrangement.Center, horizontalAlignment = Alignment.CenterHorizontally) {
        GlassCard {
            Text("Pairing with Helios-Ai PC", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold, color = MaterialTheme.colorScheme.primary)
            Spacer(modifier = Modifier.height(16.dp))
            Text(gateway?.let { "${it.name} · ${it.host}:${it.port}" } ?: "No PC selected", color = androidx.compose.ui.graphics.Color.White)
            Spacer(modifier = Modifier.height(8.dp))
            Text("State: $state", color = androidx.compose.ui.graphics.Color.White)
            Text(status, color = MaterialTheme.colorScheme.onSurfaceVariant)
            error?.let {
                Spacer(modifier = Modifier.height(8.dp))
                Text(it, color = MaterialTheme.colorScheme.error)
            }
            Spacer(modifier = Modifier.height(16.dp))
            Text(
                "Not paired yet. On the PC open Add Device and enter its 6-digit pairing code here via Enter IP Manually, or approve this phone on the PC. This screen moves on automatically once paired.",
                color = androidx.compose.ui.graphics.Color.White,
                textAlign = androidx.compose.ui.text.style.TextAlign.Center,
            )
            Spacer(modifier = Modifier.height(24.dp))
            Button(onClick = onRetry, modifier = Modifier.fillMaxWidth()) { Text("Retry Connection") }
            Spacer(modifier = Modifier.height(12.dp))
            OutlinedButton(onClick = onCancel, modifier = Modifier.fillMaxWidth()) { Text("Cancel / Choose Another PC") }
        }
    }
}

@Composable
fun ConnectedAnimatedScreen(onFinished: () -> Unit) {
    LaunchedEffect(Unit) {
        delay(2000)
        onFinished()
    }
    Column(modifier = Modifier.fillMaxSize(), verticalArrangement = Arrangement.Center, horizontalAlignment = Alignment.CenterHorizontally) {
        GlassCard {
            Text("Connection Established", style = MaterialTheme.typography.headlineSmall, color = MaterialTheme.colorScheme.primary)
            Spacer(modifier = Modifier.height(16.dp))
            androidx.compose.material3.CircularProgressIndicator(color = MaterialTheme.colorScheme.primary)
        }
    }
}


@Composable
private fun StartupPermissionsScreen(
    missingItems: List<String>,
    cameraGranted: Boolean,
    notificationsGranted: Boolean,
    onRequestCameraPermission: () -> Unit,
    onRequestNotificationPermission: () -> Unit,
    onContinue: () -> Unit,
) {
    Column(
        modifier = Modifier.fillMaxSize().padding(24.dp).background(androidx.compose.ui.graphics.Color.Transparent).verticalScroll(rememberScrollState()),
        verticalArrangement = Arrangement.Center,
    ) {
        Text("SETUP REQUIRED", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Black)
        Spacer(Modifier.height(8.dp))
        Text("Enable the permissions Helios-Ai Connect needs to control your phone reliably.", color = MaterialTheme.colorScheme.onSurfaceVariant)
        Spacer(Modifier.height(20.dp))
        Card(colors = CardDefaults.cardColors(containerColor = androidx.compose.ui.graphics.Color.Black.copy(alpha = 0.55f), contentColor = androidx.compose.ui.graphics.Color.White), border = androidx.compose.foundation.BorderStroke(1.dp, MaterialTheme.colorScheme.primary.copy(alpha = 0.3f))) {
            Column(Modifier.padding(18.dp)) {
                Text("Missing permissions", fontWeight = FontWeight.Bold)
                Spacer(Modifier.height(10.dp))
                PermissionRow("Camera", cameraGranted)
                PermissionRow("Notifications", notificationsGranted)
            }
        }
        Spacer(Modifier.height(20.dp))
        if (!cameraGranted) {
            Button(onClick = onRequestCameraPermission, modifier = Modifier.fillMaxWidth()) { Text("Allow Camera") }
            Spacer(Modifier.height(10.dp))
        }
        if (!notificationsGranted) {
            Button(onClick = onRequestNotificationPermission, modifier = Modifier.fillMaxWidth()) { Text("Allow Notifications") }
            Spacer(Modifier.height(10.dp))
        }
        Button(
            onClick = onContinue,
            enabled = missingItems.isEmpty(),
            modifier = Modifier.fillMaxWidth(),
        ) {
            Text(if (missingItems.isEmpty()) "Continue" else "Finish Setup First")
        }
    }
}

@Composable
private fun PermissionRow(label: String, granted: Boolean) {
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
        Text(label)
        Text(if (granted) "Granted" else "Needed", color = if (granted) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.error)
    }
}

@Composable
private fun DiscoveryScreen(
    gateway: GatewayEndpoint?,
    status: String,
    error: String?,
    onConnect: (() -> Unit)?,
    onFindHeliosAi: () -> Unit,
    onScanQr: () -> Unit,
    onEnterIp: () -> Unit,
) {
    Column(
        modifier = Modifier.fillMaxSize().padding(24.dp).background(androidx.compose.ui.graphics.Color.Transparent).verticalScroll(rememberScrollState()),
        verticalArrangement = Arrangement.Center,
    ) {
        Text("HELIOS-AI CONNECT", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Black, color = androidx.compose.ui.graphics.Color.White)
        Spacer(Modifier.height(8.dp))
        Text("Connect this device to Helios-Ai.", color = MaterialTheme.colorScheme.onSurfaceVariant)
        Spacer(Modifier.height(24.dp))
        Card(colors = CardDefaults.cardColors(containerColor = androidx.compose.ui.graphics.Color.Black.copy(alpha = 0.55f), contentColor = androidx.compose.ui.graphics.Color.White), border = androidx.compose.foundation.BorderStroke(1.dp, MaterialTheme.colorScheme.primary.copy(alpha = 0.3f))) {
            Column(Modifier.padding(20.dp)) {
                Text("Connection", fontWeight = FontWeight.Bold)
                Spacer(Modifier.height(6.dp))
                Text(gateway?.let { "${it.name} · ${it.host}:${it.port}" } ?: "No gateway selected")
                Spacer(Modifier.height(4.dp))
                Text(status, color = MaterialTheme.colorScheme.onSurfaceVariant)
                error?.let {
                    Spacer(Modifier.height(6.dp))
                    Text(it, color = MaterialTheme.colorScheme.error)
                }
            }
        }
        Spacer(Modifier.height(20.dp))
        if (gateway != null && onConnect != null) {
            Button(onClick = onConnect, modifier = Modifier.fillMaxWidth()) { Text("Connect") }
            Spacer(Modifier.height(12.dp))
        }
        Button(onClick = onFindHeliosAi, modifier = Modifier.fillMaxWidth()) { Text("Find Helios-Ai") }
        Spacer(Modifier.height(12.dp))
        FilledTonalButton(onClick = onScanQr, modifier = Modifier.fillMaxWidth()) { Text("Scan QR") }
        Spacer(Modifier.height(12.dp))
        OutlinedButton(onClick = onEnterIp, modifier = Modifier.fillMaxWidth()) { Text("Enter IP") }
    }
}

@Composable
private fun PairingPendingScreen(
    offer: PairingOffer,
    gateway: GatewayEndpoint?,
    state: ConnectionState,
    status: String,
    error: String?,
    onRequestPairing: () -> Unit,
    onCancel: () -> Unit,
) {
    Column(Modifier.fillMaxSize().padding(24.dp), verticalArrangement = Arrangement.Center) {
        Text("CONNECT TO HELIOS-AI?", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Black)
        Spacer(Modifier.height(8.dp))
        Text("${gateway?.name ?: "Helios-Ai PC"}\n${gateway?.host ?: offer.host}:${offer.port}", color = MaterialTheme.colorScheme.onSurfaceVariant)
        Spacer(Modifier.height(20.dp))
        Card(colors = CardDefaults.cardColors(containerColor = androidx.compose.ui.graphics.Color.Black.copy(alpha = 0.55f), contentColor = androidx.compose.ui.graphics.Color.White), border = androidx.compose.foundation.BorderStroke(1.dp, MaterialTheme.colorScheme.primary.copy(alpha = 0.3f))) {
            Column(Modifier.padding(16.dp)) {
                Text("Pair this device?")
                Text("Code ${offer.pairingCode}", fontWeight = FontWeight.Bold)
                Text("State: $state")
                Text("Status: $status")
                error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
            }
        }
        Spacer(Modifier.height(20.dp))
        Button(onClick = onRequestPairing, modifier = Modifier.fillMaxWidth()) { Text("Request Pairing") }
        Spacer(Modifier.height(12.dp))
        OutlinedButton(onClick = onCancel, modifier = Modifier.fillMaxWidth()) { Text("Cancel") }
    }
}

@Composable
private fun ConnectedScreen(
    credential: DeviceCredential,
    gateway: GatewayEndpoint?,
    state: ConnectionState,
    logs: List<String>,
    status: String,
    onDisconnect: () -> Unit,
    onOpenPermissions: () -> Unit,
    onOpenChat: () -> Unit,
) {
    Column(
        modifier = Modifier.fillMaxSize().padding(24.dp).background(androidx.compose.ui.graphics.Color.Transparent).verticalScroll(rememberScrollState()),
    ) {
        Text("HELIOS-AI CONNECT", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Black, color = MaterialTheme.colorScheme.secondary)
        Spacer(Modifier.height(8.dp))
        val (stateLabel, stateColor) = when (state) {
            ConnectionState.CONNECTED -> "Connected" to HeliosStateColors.Executing
            ConnectionState.CONNECTING -> "Connecting" to HeliosStateColors.Listening
            ConnectionState.RECONNECTING -> "Reconnecting" to HeliosStateColors.Thinking
            ConnectionState.DISCONNECTED -> "Disconnected" to HeliosStateColors.Muted
        }
        Row(verticalAlignment = Alignment.CenterVertically) {
            Icon(
                imageVector = Icons.Default.Circle,
                contentDescription = null,
                tint = stateColor,
                modifier = Modifier.size(12.dp),
            )
            Spacer(Modifier.size(8.dp))
            Text(stateLabel, color = stateColor, fontWeight = FontWeight.Bold)
        }
        Spacer(Modifier.height(20.dp))
        Card(colors = CardDefaults.cardColors(containerColor = androidx.compose.ui.graphics.Color.Black.copy(alpha = 0.55f), contentColor = androidx.compose.ui.graphics.Color.White), border = androidx.compose.foundation.BorderStroke(1.dp, MaterialTheme.colorScheme.primary.copy(alpha = 0.3f))) {
            Column(Modifier.padding(16.dp)) {
                Text(gateway?.name ?: "Helios-Ai PC", fontWeight = FontWeight.Bold)
                Text("PC: ${gateway?.host ?: credential.gatewayHost.ifBlank { "unknown" }}:${gateway?.port ?: credential.gatewayPort}")
                Text("This device: ${credential.deviceName.ifBlank { "unknown" }}")
                Text(
                    "Paired: " + credential.pairedAt.substringBefore('T')
                        .ifBlank { "unknown" }
                )
                Text("State: $state")
                Text(status, color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
        }
        Spacer(Modifier.height(16.dp))
        
        Card(
            onClick = onOpenChat,
            modifier = Modifier.fillMaxWidth(),
            colors = CardDefaults.cardColors(
                containerColor = MaterialTheme.colorScheme.primary.copy(alpha = 0.1f),
                contentColor = MaterialTheme.colorScheme.primary
            ),
            border = androidx.compose.foundation.BorderStroke(1.dp, MaterialTheme.colorScheme.primary.copy(alpha = 0.4f))
        ) {
            Row(
                modifier = Modifier.padding(16.dp).fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Column {
                    Text("Helios-Ai Chat", fontWeight = FontWeight.Bold, style = MaterialTheme.typography.titleMedium)
                    Spacer(Modifier.height(4.dp))
                    Text("Synchronized with your PC", style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.primary.copy(alpha = 0.8f))
                }
                Icon(
                    imageVector = androidx.compose.material.icons.Icons.Default.Send,
                    contentDescription = "Open Chat",
                    tint = MaterialTheme.colorScheme.primary
                )
            }
        }
        Spacer(Modifier.height(16.dp))

        UpdateCard()
        Spacer(Modifier.height(16.dp))

        SyncSettingsCard()
        Spacer(Modifier.height(16.dp))

        Button(onClick = onDisconnect, modifier = Modifier.fillMaxWidth()) { Text("Disconnect") }
        Spacer(Modifier.height(12.dp))
        OutlinedButton(
            onClick = onOpenPermissions, 
            modifier = Modifier.fillMaxWidth(),
            colors = androidx.compose.material3.ButtonDefaults.outlinedButtonColors(
                containerColor = androidx.compose.ui.graphics.Color.Black.copy(alpha = 0.5f),
                contentColor = MaterialTheme.colorScheme.primary
            )
        ) {
            Text("Permissions")
        }
        Spacer(Modifier.height(20.dp))
        Text("Recent Logs", fontWeight = FontWeight.Bold)
        Spacer(Modifier.height(8.dp))
        logs.takeLast(8).forEach { line ->
            Text(line, color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
    }
}

@Composable
private fun ManualConnectDialog(
    host: String,
    port: String,
    code: String,
    onHostChange: (String) -> Unit,
    onPortChange: (String) -> Unit,
    onCodeChange: (String) -> Unit,
    onDismiss: () -> Unit,
    onConnect: () -> Unit,
) {
    val fieldColors = androidx.compose.material3.OutlinedTextFieldDefaults.colors(
        focusedBorderColor = MaterialTheme.colorScheme.primary,
        unfocusedBorderColor = MaterialTheme.colorScheme.outline,
        focusedLabelColor = MaterialTheme.colorScheme.primary,
        unfocusedLabelColor = MaterialTheme.colorScheme.onSurfaceVariant,
        cursorColor = MaterialTheme.colorScheme.primary,
        focusedTextColor = MaterialTheme.colorScheme.onSurface,
        unfocusedTextColor = MaterialTheme.colorScheme.onSurface,
    )
    AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = MaterialTheme.colorScheme.surface,
        titleContentColor = MaterialTheme.colorScheme.secondary,
        textContentColor = MaterialTheme.colorScheme.onSurface,
        title = { Text("Enter IP") },
        text = {
            Column {
                OutlinedTextField(value = host, onValueChange = onHostChange, label = { Text("Host") }, singleLine = true, colors = fieldColors)
                Spacer(Modifier.height(8.dp))
                OutlinedTextField(value = port, onValueChange = onPortChange, label = { Text("Port") }, singleLine = true, colors = fieldColors)
                Spacer(Modifier.height(8.dp))
                OutlinedTextField(value = code, onValueChange = onCodeChange, label = { Text("Pairing code from PC (optional)") }, singleLine = true, colors = fieldColors)
            }
        },
        confirmButton = { TextButton(onClick = onConnect) { Text("Connect") } },
        dismissButton = { TextButton(onClick = onDismiss) { Text("Cancel") } },
    )
}

@Composable
private fun QrScannerScreen(
    onBack: () -> Unit,
    onRequestPermission: () -> Unit,
    errorText: String?,
    onScanned: (String) -> Unit,
) {
    val context = LocalContext.current
    val lifecycleOwner = LocalLifecycleOwner.current
    var previewReady by remember { mutableStateOf(false) }
    var scanHandled by remember { mutableStateOf(false) }
    val cameraExecutor = remember { Executors.newSingleThreadExecutor() }
    var cameraError by remember { mutableStateOf<String?>(null) }
    val hasCameraPermission = ContextCompat.checkSelfPermission(context, Manifest.permission.CAMERA) == android.content.pm.PackageManager.PERMISSION_GRANTED

    DisposableEffect(Unit) {
        onDispose {
            cameraExecutor.shutdown()
        }
    }

    Column(Modifier.fillMaxSize().padding(24.dp)) {
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
            TextButton(onClick = onBack) { Text("Back") }
            Text("Scan QR", fontWeight = FontWeight.Bold)
            Spacer(Modifier.size(48.dp))
        }
        Spacer(Modifier.height(16.dp))
        if (!hasCameraPermission) {
            Text("Camera permission is needed to scan the pairing QR code.", color = androidx.compose.ui.graphics.Color.White)
            Spacer(Modifier.height(12.dp))
            Button(onClick = onRequestPermission, modifier = Modifier.fillMaxWidth()) { Text("Allow Camera") }
            Spacer(Modifier.height(12.dp))
        }
        Card(modifier = Modifier.fillMaxWidth().height(420.dp), shape = RoundedCornerShape(20.dp)) {
            AndroidView(
                modifier = Modifier.fillMaxSize(),
                factory = { viewContext ->
                    PreviewView(viewContext).also { previewView ->
                        val cameraProviderFuture = ProcessCameraProvider.getInstance(viewContext)
                        cameraProviderFuture.addListener({
                          try {
                            val cameraProvider = cameraProviderFuture.get()
                            val preview = Preview.Builder().build()
                            val imageAnalysis = ImageAnalysis.Builder()
                                .setBackpressureStrategy(ImageAnalysis.STRATEGY_KEEP_ONLY_LATEST)
                                .build()
                            val scanner = BarcodeScanning.getClient(
                                BarcodeScannerOptions.Builder()
                                    .setBarcodeFormats(Barcode.FORMAT_QR_CODE)
                                    .build(),
                            )
                            imageAnalysis.setAnalyzer(cameraExecutor) { imageProxy ->
                                val mediaImage = imageProxy.image
                                if (mediaImage != null) {
                                    val image = InputImage.fromMediaImage(mediaImage, imageProxy.imageInfo.rotationDegrees)
                                    scanner.process(image)
                                        .addOnSuccessListener { codes ->
                                            if (!scanHandled) {
                                                codes.firstOrNull()?.rawValue?.let { raw ->
                                                    scanHandled = true
                                                    onScanned(raw)
                                                }
                                            }
                                        }
                                        .addOnCompleteListener {
                                            imageProxy.close()
                                        }
                                } else {
                                    imageProxy.close()
                                }
                            }
                            cameraProvider.unbindAll()
                            cameraProvider.bindToLifecycle(
                                lifecycleOwner,
                                CameraSelector.DEFAULT_BACK_CAMERA,
                                preview,
                                imageAnalysis,
                            )
                            preview.setSurfaceProvider(previewView.surfaceProvider)
                            previewReady = true
                          } catch (e: Exception) {
                            cameraError = "Camera failed to start: ${e.message ?: e.javaClass.simpleName}. Check camera permission."
                          }
                        }, ContextCompat.getMainExecutor(viewContext))
                    }
                }
            )
        }
        if (!previewReady) {
            Spacer(Modifier.height(12.dp))
            Text("Camera is preparing.", color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
        cameraError?.let {
            Spacer(Modifier.height(8.dp))
            Text(it, color = MaterialTheme.colorScheme.error)
        }
        if (!errorText.isNullOrBlank()) {
            Spacer(Modifier.height(8.dp))
            Text(errorText, color = MaterialTheme.colorScheme.error)
        }
    }
}
