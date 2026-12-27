# ProGuard / R8 keep rules for Sajag SOS Android release build
-keepclassmembers class * {
    @android.webkit.JavascriptInterface <methods>;
}
-keep class com.sos112.system.MainActivity$AndroidBridge { *; }
-keep class com.sos112.system.SecureTokenStore { *; }
-keep class com.sos112.system.SosForegroundService { *; }
-keep class com.sos112.system.BleRelayManager { *; }
-keep class com.sos112.system.BleRelayReceiver { *; }

# OkHttp / Kotlin stdlib warnings suppression
-dontwarn okhttp3.**
-dontwarn okio.**
-dontwarn javax.annotation.**
-dontwarn org.codehaus.mojo.animal_sniffer.**
