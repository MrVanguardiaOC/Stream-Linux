package com.streamlinux.client.security

import android.content.Context
import android.os.Build
import android.util.Log
import androidx.biometric.BiometricManager
import androidx.biometric.BiometricManager.Authenticators.BIOMETRIC_STRONG
import androidx.biometric.BiometricManager.Authenticators.BIOMETRIC_WEAK
import androidx.biometric.BiometricManager.Authenticators.DEVICE_CREDENTIAL
import androidx.biometric.BiometricPrompt
import androidx.core.content.ContextCompat
import androidx.fragment.app.FragmentActivity

/**
 * BiometricHelper
 *
 * Wraps the AndroidX Biometric API to show a fingerprint/face/PIN unlock
 * dialog before allowing a connection to proceed.
 *
 * Features:
 *  - Supports fingerprint (strong), face unlock (weak), and device PIN fallback
 *  - Graceful degradation: if no biometric is enrolled, falls through to PIN
 *  - Provides lambda callbacks for success / error / cancellation
 *  - Stateless: call authenticate() from FragmentActivity every time auth is needed
 *
 * Usage:
 *   val helper = BiometricHelper(context)
 *   helper.authenticate(
 *       activity  = this,
 *       title     = "Connect to StreamLinux",
 *       subtitle  = "Verify your identity to stream",
 *       onSuccess = { startStreaming() },
 *       onError   = { code, msg -> showError(msg) },
 *       onCancel  = { /* back-pressed */ }
 *   )
 */
class BiometricHelper(private val context: Context) {

    companion object {
        private const val TAG = "BiometricHelper"

        /**
         * Which authenticators to accept.
         * BIOMETRIC_STRONG  = fingerprint (most secure)
         * BIOMETRIC_WEAK    = face unlock (convenience; less secure)
         * DEVICE_CREDENTIAL = PIN / pattern / password (always allow as fallback)
         */
        private val ALLOWED_AUTHENTICATORS =
            BIOMETRIC_STRONG or BIOMETRIC_WEAK or DEVICE_CREDENTIAL
    }

    // ── Availability check ────────────────────────────────────────────────

    /**
     * Check whether biometric or device credential authentication is
     * available and enrolled on this device.
     *
     * @return [BiometricAvailability] describing the current state.
     */
    fun checkAvailability(): BiometricAvailability {
        val mgr = BiometricManager.from(context)
        return when (mgr.canAuthenticate(ALLOWED_AUTHENTICATORS)) {
            BiometricManager.BIOMETRIC_SUCCESS ->
                BiometricAvailability.AVAILABLE

            BiometricManager.BIOMETRIC_ERROR_NONE_ENROLLED ->
                BiometricAvailability.NOT_ENROLLED

            BiometricManager.BIOMETRIC_ERROR_NO_HARDWARE,
            BiometricManager.BIOMETRIC_ERROR_HW_UNAVAILABLE ->
                BiometricAvailability.NO_HARDWARE

            BiometricManager.BIOMETRIC_ERROR_SECURITY_UPDATE_REQUIRED ->
                BiometricAvailability.SECURITY_UPDATE_REQUIRED

            BiometricManager.BIOMETRIC_ERROR_UNSUPPORTED ->
                BiometricAvailability.UNSUPPORTED

            else -> BiometricAvailability.UNAVAILABLE
        }
    }

    // ── Authentication prompt ─────────────────────────────────────────────

    /**
     * Show the biometric/PIN authentication prompt.
     *
     * Must be called from a [FragmentActivity]; the API requires a valid
     * Fragment context to show the system dialog.
     *
     * @param activity   The hosting FragmentActivity (typically your ConnectActivity).
     * @param title      Dialog title (localizable string).
     * @param subtitle   Optional subtitle.
     * @param description Optional longer description.
     * @param negativeText Text for the cancel button. Only used when
     *                     DEVICE_CREDENTIAL is NOT in the allowed list.
     * @param onSuccess  Called when authentication succeeds.
     * @param onError    Called on unrecoverable error. Parameters: (errorCode, message).
     * @param onCancel   Called when the user cancels / presses back.
     */
    fun authenticate(
        activity: FragmentActivity,
        title: String = "Autenticación requerida",
        subtitle: String = "Verifica tu identidad para conectarte",
        description: String = "StreamLinux necesita confirmar que eres tú antes de iniciar el stream.",
        negativeText: String = "Cancelar",
        onSuccess: () -> Unit,
        onError: (Int, String) -> Unit = { _, _ -> },
        onCancel: () -> Unit = {}
    ) {
        val availability = checkAvailability()
        if (availability == BiometricAvailability.NO_HARDWARE ||
            availability == BiometricAvailability.UNSUPPORTED) {
            Log.w(TAG, "Biometric unavailable ($availability), skipping auth")
            // If there is literally no way to authenticate, allow the action
            onSuccess()
            return
        }

        val executor = ContextCompat.getMainExecutor(context)

        val callback = object : BiometricPrompt.AuthenticationCallback() {
            override fun onAuthenticationSucceeded(result: BiometricPrompt.AuthenticationResult) {
                Log.d(TAG, "Auth succeeded, type=${result.authenticationType}")
                onSuccess()
            }

            override fun onAuthenticationError(errorCode: Int, errString: CharSequence) {
                Log.e(TAG, "Auth error $errorCode: $errString")
                when (errorCode) {
                    BiometricPrompt.ERROR_NEGATIVE_BUTTON,
                    BiometricPrompt.ERROR_USER_CANCELED ->
                        onCancel()

                    else ->
                        onError(errorCode, errString.toString())
                }
            }

            override fun onAuthenticationFailed() {
                // Fingerprint/face not recognized — system shows retry UI,
                // no need to handle here unless you want a custom message
                Log.d(TAG, "Auth attempt failed (system retrying)")
            }
        }

        val prompt = BiometricPrompt(activity, executor, callback)

        val promptInfo = BiometricPrompt.PromptInfo.Builder()
            .setTitle(title)
            .setSubtitle(subtitle)
            .setDescription(description)
            .setAllowedAuthenticators(ALLOWED_AUTHENTICATORS)
            // setNegativeButtonText is mutually exclusive with DEVICE_CREDENTIAL
            // The system automatically shows a cancel button when PIN is allowed
            .build()

        prompt.authenticate(promptInfo)
    }

    // ── Convenience helpers ───────────────────────────────────────────────

    /** Returns true if any form of biometric or credential auth is available. */
    val isAvailable: Boolean
        get() = checkAvailability() == BiometricAvailability.AVAILABLE

    /** Returns true if hardware is present but credentials are not enrolled. */
    val needsEnrollment: Boolean
        get() = checkAvailability() == BiometricAvailability.NOT_ENROLLED
}

/**
 * Enum describing why biometric authentication may not be available.
 */
enum class BiometricAvailability {
    AVAILABLE,
    NOT_ENROLLED,
    NO_HARDWARE,
    SECURITY_UPDATE_REQUIRED,
    UNSUPPORTED,
    UNAVAILABLE
}
