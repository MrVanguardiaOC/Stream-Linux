package com.streamlinux.client.ui.theme

import android.app.Activity
import android.os.Build
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.material3.*
import androidx.compose.runtime.Composable
import androidx.compose.runtime.SideEffect
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.sp
import androidx.core.view.WindowCompat

// ─── Palette ────────────────────────────────────────────────────────────────
// Dark: rich midnight navy. Single accent: electric blue.
// No neon, no gradients — depth through surface layers.
private val DarkColorScheme = darkColorScheme(
    primary            = Color(0xFF4B8CFF),  // Electric blue
    onPrimary          = Color.White,
    primaryContainer   = Color(0xFF1A3A6B),
    onPrimaryContainer = Color(0xFFD6E8FF),
    secondary          = Color(0xFF33D17A),  // Success green
    onSecondary        = Color(0xFF002112),
    secondaryContainer = Color(0xFF0A3020),
    onSecondaryContainer = Color(0xFFB3F0D0),
    tertiary           = Color(0xFFE5A50A),  // Amber — warnings/USB
    onTertiary         = Color(0xFF261A00),
    tertiaryContainer  = Color(0xFF3A2800),
    onTertiaryContainer = Color(0xFFFFDFA0),
    error              = Color(0xFFCF6679),
    onError            = Color.White,
    errorContainer     = Color(0xFF4D0E1E),
    onErrorContainer   = Color(0xFFFFD8DF),
    background         = Color(0xFF0B0E1A),  // Deep midnight
    onBackground       = Color(0xFFE8EAF0),
    surface            = Color(0xFF131726),  // Card base
    onSurface          = Color(0xFFE8EAF0),
    surfaceVariant     = Color(0xFF1D2238),  // Grouped row bg
    onSurfaceVariant   = Color(0xFFBCC0D6),
    outline            = Color(0xFF2E3350),
    outlineVariant     = Color(0xFF232742),
    inverseSurface     = Color(0xFFE8EAF0),
    inverseOnSurface   = Color(0xFF1D2238),
)

// Light theme — clean Material You white
private val LightColorScheme = lightColorScheme(
    primary            = Color(0xFF1A5CCC),
    onPrimary          = Color.White,
    primaryContainer   = Color(0xFFD6E8FF),
    onPrimaryContainer = Color(0xFF001848),
    secondary          = Color(0xFF1B7C4B),
    onSecondary        = Color.White,
    secondaryContainer = Color(0xFFB3F0D0),
    onSecondaryContainer = Color(0xFF002112),
    tertiary           = Color(0xFF8A6200),
    onTertiary         = Color.White,
    tertiaryContainer  = Color(0xFFFFDFA0),
    onTertiaryContainer = Color(0xFF261A00),
    error              = Color(0xFFB3263A),
    onError            = Color.White,
    errorContainer     = Color(0xFFFFD8DF),
    onErrorContainer   = Color(0xFF4D0E1E),
    background         = Color(0xFFF6F8FF),
    onBackground       = Color(0xFF0E1120),
    surface            = Color(0xFFFFFFFF),
    onSurface          = Color(0xFF0E1120),
    surfaceVariant     = Color(0xFFECEEF8),
    onSurfaceVariant   = Color(0xFF44475A),
    outline            = Color(0xFF8B8FA8),
    outlineVariant     = Color(0xFFCDD0E3),
)

// ─── Typography ─────────────────────────────────────────────────────────────
val StreamLinuxTypography = Typography(
    displayLarge   = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.Bold,     fontSize = 57.sp, lineHeight = 64.sp, letterSpacing = (-0.25).sp),
    displayMedium  = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.Bold,     fontSize = 45.sp, lineHeight = 52.sp),
    displaySmall   = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.Bold,     fontSize = 36.sp, lineHeight = 44.sp),
    headlineLarge  = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.SemiBold, fontSize = 32.sp, lineHeight = 40.sp),
    headlineMedium = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.SemiBold, fontSize = 28.sp, lineHeight = 36.sp),
    headlineSmall  = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.SemiBold, fontSize = 24.sp, lineHeight = 32.sp),
    titleLarge     = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.SemiBold, fontSize = 20.sp, lineHeight = 28.sp),
    titleMedium    = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.Medium,   fontSize = 16.sp, lineHeight = 24.sp, letterSpacing = 0.15.sp),
    titleSmall     = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.Medium,   fontSize = 14.sp, lineHeight = 20.sp, letterSpacing = 0.1.sp),
    bodyLarge      = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.Normal,   fontSize = 16.sp, lineHeight = 24.sp, letterSpacing = 0.5.sp),
    bodyMedium     = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.Normal,   fontSize = 14.sp, lineHeight = 20.sp, letterSpacing = 0.25.sp),
    bodySmall      = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.Normal,   fontSize = 12.sp, lineHeight = 16.sp, letterSpacing = 0.4.sp),
    labelLarge     = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.Medium,   fontSize = 14.sp, lineHeight = 20.sp, letterSpacing = 0.1.sp),
    labelMedium    = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.Medium,   fontSize = 12.sp, lineHeight = 16.sp, letterSpacing = 0.5.sp),
    labelSmall     = TextStyle(fontFamily = FontFamily.Default, fontWeight = FontWeight.Medium,   fontSize = 11.sp, lineHeight = 16.sp, letterSpacing = 0.5.sp),
)

// ─── Theme composable ────────────────────────────────────────────────────────
@Composable
fun StreamLinuxTheme(
    darkTheme: Boolean = isSystemInDarkTheme(),
    dynamicColor: Boolean = true,
    forcedTheme: String? = null,
    content: @Composable () -> Unit
) {
    val useDarkTheme = when (forcedTheme) {
        "Light" -> false
        "Dark"  -> true
        else    -> darkTheme
    }

    val colorScheme = when {
        dynamicColor && Build.VERSION.SDK_INT >= Build.VERSION_CODES.S -> {
            val ctx = LocalContext.current
            if (useDarkTheme) dynamicDarkColorScheme(ctx) else dynamicLightColorScheme(ctx)
        }
        useDarkTheme -> DarkColorScheme
        else         -> LightColorScheme
    }

    val view = LocalView.current
    if (!view.isInEditMode) {
        SideEffect {
            val window = (view.context as Activity).window
            window.statusBarColor     = colorScheme.background.toArgb()
            window.navigationBarColor = colorScheme.background.toArgb()
            WindowCompat.getInsetsController(window, view).isAppearanceLightStatusBars     = !useDarkTheme
            WindowCompat.getInsetsController(window, view).isAppearanceLightNavigationBars = !useDarkTheme
        }
    }

    MaterialTheme(
        colorScheme = colorScheme,
        typography  = StreamLinuxTypography,
        content     = content
    )
}

