package com.heliosai.connect.network

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.net.wifi.WifiManager
import android.os.Handler
import android.os.Looper
import com.heliosai.connect.core.AgentStateStore
import com.heliosai.connect.core.GatewayEndpoint

/**
 * Finds the desktop gateway via mDNS/DNS-SD. The desktop advertises
 * `_heliosai._tcp.local.` (helios_ai_connect/gateway/discovery.py); NSD wants
 * the type without the `.local.` suffix.
 *
 * All callbacks are delivered on the main thread: NSD listeners fire on a
 * binder thread, and the UI navigates/starts services from onFound, which is
 * only legal on main. A search that finds nothing times out with a visible
 * error instead of spinning silently forever.
 */
class HeliosAiGatewayDiscovery(private val context: Context) {
    private val nsdManager = context.getSystemService(Context.NSD_SERVICE) as NsdManager
    private val mainHandler = Handler(Looper.getMainLooper())
    private var discoveryListener: NsdManager.DiscoveryListener? = null
    private var multicastLock: WifiManager.MulticastLock? = null
    private var timeoutRunnable: Runnable? = null
    @Volatile private var finished = true

    fun start(onFound: (GatewayEndpoint) -> Unit, onError: (String) -> Unit = {}) {
        stop()
        finished = false
        acquireMulticastLock()

        fun fail(message: String) {
            mainHandler.post {
                if (finished) return@post
                finished = true
                stop()
                onError(message)
            }
        }

        timeoutRunnable = Runnable {
            fail(
                "No Helios-Ai PC found on this Wi-Fi network. Make sure Helios is " +
                    "running on the PC, both devices are on the same network, and " +
                    "Windows Firewall allows Helios — or enter the PC IP manually."
            )
        }.also { mainHandler.postDelayed(it, TIMEOUT_MS) }

        val listener = object : NsdManager.DiscoveryListener {
            override fun onStartDiscoveryFailed(serviceType: String?, errorCode: Int) {
                fail("Discovery could not start (error $errorCode). Try again or enter the PC IP manually.")
            }

            override fun onStopDiscoveryFailed(serviceType: String?, errorCode: Int) = Unit
            override fun onDiscoveryStarted(serviceType: String?) = Unit
            override fun onDiscoveryStopped(serviceType: String?) = Unit
            override fun onServiceLost(serviceInfo: NsdServiceInfo) = Unit

            override fun onServiceFound(serviceInfo: NsdServiceInfo) {
                val serviceType = serviceInfo.serviceType ?: return
                if (!serviceType.contains("_heliosai._tcp", ignoreCase = true)) return
                // A fresh ResolveListener per service: reusing one listener for
                // concurrent resolves fails with FAILURE_ALREADY_ACTIVE.
                nsdManager.resolveService(serviceInfo, object : NsdManager.ResolveListener {
                    override fun onResolveFailed(info: NsdServiceInfo?, errorCode: Int) {
                        if (errorCode != NsdManager.FAILURE_ALREADY_ACTIVE) {
                            fail("Found a Helios-Ai PC but could not resolve its address (error $errorCode).")
                        }
                    }

                    override fun onServiceResolved(info: NsdServiceInfo) {
                        @Suppress("DEPRECATION")
                        val host = info.host?.hostAddress.orEmpty()
                        val port = info.port
                        if (host.isBlank() || port <= 0) return
                        mainHandler.post {
                            if (finished) return@post
                            finished = true
                            stop()
                            val endpoint = GatewayEndpoint(
                                name = info.serviceName ?: "Helios-Ai PC",
                                host = host,
                                port = port,
                            )
                            AgentStateStore.setGateway(endpoint)
                            onFound(endpoint)
                        }
                    }
                })
            }
        }
        discoveryListener = listener
        runCatching {
            nsdManager.discoverServices("_heliosai._tcp.", NsdManager.PROTOCOL_DNS_SD, listener)
        }.onFailure {
            fail("Discovery unavailable: ${it.message ?: it.javaClass.simpleName}")
        }
    }

    fun stop() {
        timeoutRunnable?.let { mainHandler.removeCallbacks(it) }
        timeoutRunnable = null
        discoveryListener?.let { listener ->
            runCatching { nsdManager.stopServiceDiscovery(listener) }
        }
        discoveryListener = null
        multicastLock?.let { lock -> runCatching { if (lock.isHeld) lock.release() } }
        multicastLock = null
    }

    private fun acquireMulticastLock() {
        // Many devices drop mDNS multicast unless the app holds this lock
        // (needs CHANGE_WIFI_MULTICAST_STATE in the manifest).
        runCatching {
            val wifi = context.applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
            multicastLock = wifi.createMulticastLock("heliosai-discovery").apply {
                setReferenceCounted(false)
                acquire()
            }
        }
    }

    companion object {
        const val TIMEOUT_MS = 15_000L
    }
}
