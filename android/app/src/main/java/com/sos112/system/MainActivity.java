package com.sos112.system;

import android.Manifest;
import android.app.PictureInPictureParams;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.res.Configuration;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.PowerManager;
import android.provider.Settings;
import android.util.Log;
import android.util.Rational;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import androidx.annotation.NonNull;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;

import java.util.ArrayList;
import java.util.List;

public class MainActivity extends AppCompatActivity {

    private static final String TAG = "MainActivity";
    private static final int PERMISSION_REQ_CODE = 1121;
    private static final String PREFS_NAME = "SajagSosPrefs";
    private static final String DEFAULT_SERVER_BASE = BuildConfig.DEFAULT_SERVER_URL;

    private static String toWsTargetUrl(String httpBase) {
        if (httpBase == null) return "";
        String clean = httpBase.trim().replaceAll("/+$", "");
        if (clean.startsWith("https://")) return "wss://" + clean.substring(8) + "/ws/target";
        if (clean.startsWith("http://")) return "ws://" + clean.substring(7) + "/ws/target";
        if (clean.startsWith("wss://") || clean.startsWith("ws://")) return clean;
        return "wss://" + clean + "/ws/target";
    }

    private WebView webView;
    private boolean isSosActive = false;
    private boolean isScreenOff = false;
    private android.content.BroadcastReceiver powerButtonReceiver;
    private int powerClickCount = 0;
    private long firstPowerClickTime = 0;
    private String lastServerUrl = toWsTargetUrl(DEFAULT_SERVER_BASE);
    private String lastTargetId = "";

    private final String[] REQUIRED_PERMISSIONS = new String[]{
            Manifest.permission.CAMERA,
            Manifest.permission.RECORD_AUDIO,
            Manifest.permission.ACCESS_FINE_LOCATION,
            Manifest.permission.ACCESS_COARSE_LOCATION,
            Manifest.permission.SEND_SMS
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        // Global uncaught exception protection to prevent app from closing
        Thread.setDefaultUncaughtExceptionHandler((thread, throwable) -> {
            Log.e(TAG, "Uncaught exception caught safely: ", throwable);
        });

        setContentView(R.layout.activity_main);

        String savedWs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getString("server_ws_url", "");
        if (!savedWs.isEmpty()) {
            lastServerUrl = savedWs;
        }

        setupWindowStyles();
        setupWebView();
        checkAndRequestPermissions();
        setupPowerButtonDetector();
    }

    private void setupPowerButtonDetector() {
        android.content.IntentFilter filter = new android.content.IntentFilter();
        filter.addAction(Intent.ACTION_SCREEN_OFF);
        filter.addAction(Intent.ACTION_SCREEN_ON);
        filter.addAction(Intent.ACTION_USER_PRESENT);

        powerButtonReceiver = new android.content.BroadcastReceiver() {
            @Override
            public void onReceive(android.content.Context context, Intent intent) {
                String action = intent != null ? intent.getAction() : "";
                if (Intent.ACTION_SCREEN_OFF.equals(action)) {
                    isScreenOff = true;
                    if (isSosActive) {
                        toggleNativeCameraFallback(true);
                    }
                } else if (Intent.ACTION_SCREEN_ON.equals(action) || Intent.ACTION_USER_PRESENT.equals(action)) {
                    isScreenOff = false;
                    if (isSosActive && !isInPictureInPictureModeSafely()) {
                        toggleNativeCameraFallback(false);
                    }
                }

                if (Intent.ACTION_SCREEN_OFF.equals(action) || Intent.ACTION_SCREEN_ON.equals(action)) {
                    long now = System.currentTimeMillis();
                    if (now - firstPowerClickTime > 3500) {
                        powerClickCount = 1;
                        firstPowerClickTime = now;
                    } else {
                        powerClickCount++;
                    }

                    Log.d(TAG, "Power button event registered: count = " + powerClickCount);

                    if (powerClickCount >= 5) {
                        powerClickCount = 0;
                        Log.w(TAG, "5-Click Power Button Sequence Triggered! Starting SOS...");
                        triggerSecretPowerSos();
                    }
                }
            }
        };

        ContextCompat.registerReceiver(this, powerButtonReceiver, filter, ContextCompat.RECEIVER_EXPORTED);
    }

    private boolean isInPictureInPictureModeSafely() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
            return isInPictureInPictureMode();
        }
        return false;
    }

    private void toggleNativeCameraFallback(boolean enable) {
        try {
            if (webView != null) {
                if (enable) {
                    webView.evaluateJavascript("if (typeof pauseWebCameraForBackground === 'function') { pauseWebCameraForBackground(); }", null);
                } else {
                    webView.postDelayed(() -> {
                        if (webView != null) {
                            webView.evaluateJavascript("if (typeof resumeWebCameraFromBackground === 'function') { resumeWebCameraFromBackground(); }", null);
                        }
                    }, 350);
                }
            }
            Intent intent = new Intent(MainActivity.this, SosForegroundService.class);
            intent.setAction(enable ? SosForegroundService.ACTION_CAMERA_FALLBACK_ON : SosForegroundService.ACTION_CAMERA_FALLBACK_OFF);
            startService(intent);
        } catch (Exception e) {
            Log.e(TAG, "Error toggling camera fallback", e);
        }
    }

    private void triggerSecretPowerSos() {
        runOnUiThread(() -> {
            try {
                isSosActive = true;
                if (webView != null) {
                    webView.evaluateJavascript("if (typeof triggerEmergencySos === 'function') { triggerEmergencySos(); }", null);
                }
                Intent serviceIntent = new Intent(MainActivity.this, SosForegroundService.class);
                serviceIntent.setAction(SosForegroundService.ACTION_START);
                if (!lastServerUrl.isEmpty()) serviceIntent.putExtra(SosForegroundService.EXTRA_SERVER_URL, lastServerUrl);
                if (!lastTargetId.isEmpty()) serviceIntent.putExtra(SosForegroundService.EXTRA_TARGET_ID, lastTargetId);

                String savedProfile = SecureTokenStore.getCitizenProfileJson(MainActivity.this);
                if (!savedProfile.isEmpty()) serviceIntent.putExtra(SosForegroundService.EXTRA_CITIZEN_PROFILE, savedProfile);
                String savedJwt = SecureTokenStore.getCitizenJwt(MainActivity.this);
                if (!savedJwt.isEmpty()) serviceIntent.putExtra(SosForegroundService.EXTRA_CITIZEN_TOKEN, savedJwt);
                serviceIntent.putExtra(SosForegroundService.EXTRA_DEVICE_ID, SecureTokenStore.getOrCreateDeviceId(MainActivity.this));

                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    startForegroundService(serviceIntent);
                } else {
                    startService(serviceIntent);
                }
                Toast.makeText(MainActivity.this, "🚨 SAJAG SOS TRIGGERED VIA 5-CLICK POWER KEY", Toast.LENGTH_LONG).show();
            } catch (Exception e) {
                Log.e(TAG, "Error in triggerSecretPowerSos", e);
            }
        });
    }

    @Override
    protected void onUserLeaveHint() {
        super.onUserLeaveHint();
        // Automatically enter Picture-in-Picture on Android 8-16 during active SOS so Chromium WebView never pauses camera capture
        if (isSosActive && Build.VERSION.SDK_INT >= Build.VERSION_CODES.O &&
                getPackageManager().hasSystemFeature(PackageManager.FEATURE_PICTURE_IN_PICTURE)) {
            try {
                PictureInPictureParams params = new PictureInPictureParams.Builder()
                        .setAspectRatio(new Rational(9, 16))
                        .build();
                enterPictureInPictureMode(params);
            } catch (Exception e) {
                Log.w(TAG, "Could not enter PiP automatically: " + e.getMessage());
            }
        }
    }

    @Override
    public void onPictureInPictureModeChanged(boolean isInPictureInPictureMode, Configuration newConfig) {
        super.onPictureInPictureModeChanged(isInPictureInPictureMode, newConfig);
        if (isSosActive) {
            if (isInPictureInPictureMode) {
                toggleNativeCameraFallback(false);
                if (webView != null) {
                    webView.onResume();
                    webView.resumeTimers();
                }
            }
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (webView != null) {
            webView.onResume();
            webView.resumeTimers();
        }
        if (isSosActive && !isScreenOff) {
            toggleNativeCameraFallback(false);
        }
    }

    @Override
    protected void onPause() {
        super.onPause();
        // Keep WebView JS/WebRTC active during PiP or active SOS
        if (isSosActive && webView != null) {
            webView.onResume();
            webView.resumeTimers();
        }
    }

    @Override
    protected void onStop() {
        super.onStop();
        // If minimized without Picture-in-Picture or screen turned off, hand over camera to ForegroundService Camera2!
        if (isSosActive && !isInPictureInPictureModeSafely()) {
            toggleNativeCameraFallback(true);
        }
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        if (powerButtonReceiver != null) {
            try {
                unregisterReceiver(powerButtonReceiver);
            } catch (Exception ignored) {}
        }
    }

    private void setupWindowStyles() {
        if (getSupportActionBar() != null) getSupportActionBar().hide();
        getWindow().getDecorView().setBackgroundColor(Color.parseColor("#f0f4f9"));
        getWindow().setStatusBarColor(Color.parseColor("#f0f4f9"));
        getWindow().setNavigationBarColor(Color.parseColor("#f0f4f9"));
        getWindow().addFlags(android.view.WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
    }

    private void setupWebView() {
        webView = findViewById(R.id.webView);
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setGeolocationEnabled(true);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setAllowFileAccess(true);
        settings.setAllowContentAccess(true);
        settings.setAllowFileAccessFromFileURLs(true);
        settings.setAllowUniversalAccessFromFileURLs(true);
        settings.setCacheMode(WebSettings.LOAD_DEFAULT);

        webView.setBackgroundColor(Color.parseColor("#f0f4f9"));

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onPermissionRequest(final PermissionRequest request) {
                runOnUiThread(() -> {
                    try {
                        request.grant(request.getResources());
                    } catch (Exception e) {
                        Log.e(TAG, "Error granting web permissions", e);
                    }
                });
            }

            @Override
            public void onGeolocationPermissionsShowPrompt(String origin, android.webkit.GeolocationPermissions.Callback callback) {
                callback.invoke(origin, true, false);
            }
        });

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, String url) {
                if (url != null && (url.startsWith("sms:") || url.startsWith("mailto:"))) {
                    try {
                        Intent intent = new Intent(Intent.ACTION_SENDTO, Uri.parse(url));
                        startActivity(intent);
                    } catch (Exception ignored) {}
                    return true;
                }
                view.loadUrl(url);
                return true;
            }
        });

        webView.addJavascriptInterface(new AndroidBridge(), "AndroidBridge");

        // Load local bundled web app asset
        webView.loadUrl("file:///android_asset/target_web.html");
    }

    private void checkAndRequestPermissions() {
        List<String> missing = new ArrayList<>();
        for (String perm : REQUIRED_PERMISSIONS) {
            if (ContextCompat.checkSelfPermission(this, perm) != PackageManager.PERMISSION_GRANTED) {
                missing.add(perm);
            }
        }

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                missing.add(Manifest.permission.POST_NOTIFICATIONS);
            }
        }

        if (!missing.isEmpty()) {
            ActivityCompat.requestPermissions(this, missing.toArray(new String[0]), PERMISSION_REQ_CODE);
        } else {
            ensureBackgroundLocationAndBatteryExemption();
        }
    }

    private void ensureBackgroundLocationAndBatteryExemption() {
        // 1. Background Location ("Allow all the time") on Android 10-16
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            boolean hasFine = ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
            boolean hasBg = ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_BACKGROUND_LOCATION) == PackageManager.PERMISSION_GRANTED;
            if (hasFine && !hasBg) {
                ActivityCompat.requestPermissions(this, new String[]{Manifest.permission.ACCESS_BACKGROUND_LOCATION}, 1122);
                return;
            }
        }

        // 2. Background reliability check (user-initiated from Setup Checklist for Play Store compliance)
    }

    private void openBatterySettingsScreen() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            try {
                // Opens Sajag's App Info screen so the user can set Battery = Unrestricted on any OEM
                Intent appSettings = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS);
                appSettings.setData(Uri.parse("package:" + getPackageName()));
                startActivity(appSettings);
                Toast.makeText(this, "Tap Battery → Select Unrestricted for reliable background SOS", Toast.LENGTH_LONG).show();
            } catch (Exception e) {
                try {
                    startActivity(new Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS));
                } catch (Exception ex) {
                    Log.w(TAG, "Battery settings screen unavailable: " + ex.getMessage());
                }
            }
        }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, @NonNull String[] permissions, @NonNull int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == PERMISSION_REQ_CODE) {
            ensureBackgroundLocationAndBatteryExemption();
        } else if (requestCode == 1122) {
            ensureBackgroundLocationAndBatteryExemption();
        }
    }

    public class AndroidBridge {

        @JavascriptInterface
        public void setCitizenProfileJson(String profileJson) {
            try {
                SecureTokenStore.saveCitizenProfileJson(MainActivity.this, profileJson != null ? profileJson : "");
            } catch (Exception ignored) {}
        }

        @JavascriptInterface
        public void setCitizenJwt(String jwt) {
            try {
                SecureTokenStore.saveCitizenJwt(MainActivity.this, jwt != null ? jwt : "");
            } catch (Exception ignored) {}
        }

        @JavascriptInterface
        public String getCitizenJwt() {
            try {
                return SecureTokenStore.getCitizenJwt(MainActivity.this);
            } catch (Exception e) {
                return "";
            }
        }

        @JavascriptInterface
        public String getOrCreateDeviceId() {
            try {
                return SecureTokenStore.getOrCreateDeviceId(MainActivity.this);
            } catch (Exception e) {
                return "";
            }
        }

        @JavascriptInterface
        public void ensureUnrestrictedPermissions() {
            runOnUiThread(() -> checkAndRequestPermissions());
        }

        @JavascriptInterface
        public void startNativeSosService(String serverUrl, String targetId) {
            startNativeSosServiceWithMode(serverUrl, targetId, false);
        }

        @JavascriptInterface
        public void startNativeSosServiceWithMode(String serverUrl, String targetId, boolean isDrill) {
            runOnUiThread(() -> {
                try {
                    isSosActive = true;
                    if (serverUrl != null && !serverUrl.isEmpty()) lastServerUrl = serverUrl;
                    if (targetId != null && !targetId.isEmpty()) lastTargetId = targetId;

                    Intent serviceIntent = new Intent(MainActivity.this, SosForegroundService.class);
                    serviceIntent.setAction(SosForegroundService.ACTION_START);
                    serviceIntent.putExtra(SosForegroundService.EXTRA_SERVER_URL, serverUrl);
                    serviceIntent.putExtra(SosForegroundService.EXTRA_TARGET_ID, targetId);
                    serviceIntent.putExtra(SosForegroundService.EXTRA_IS_DRILL, isDrill);

                    String savedProfile = SecureTokenStore.getCitizenProfileJson(MainActivity.this);
                    if (!savedProfile.isEmpty()) {
                        serviceIntent.putExtra(SosForegroundService.EXTRA_CITIZEN_PROFILE, savedProfile);
                    }
                    String savedJwt = SecureTokenStore.getCitizenJwt(MainActivity.this);
                    if (!savedJwt.isEmpty()) {
                        serviceIntent.putExtra(SosForegroundService.EXTRA_CITIZEN_TOKEN, savedJwt);
                    }
                    serviceIntent.putExtra(SosForegroundService.EXTRA_DEVICE_ID, SecureTokenStore.getOrCreateDeviceId(MainActivity.this));

                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                        startForegroundService(serviceIntent);
                    } else {
                        startService(serviceIntent);
                    }
                } catch (Exception e) {
                    Log.e(TAG, "Error starting native SOS service", e);
                }
            });
        }

        @JavascriptInterface
        public void stopNativeSosService() {
            runOnUiThread(() -> {
                try {
                    isSosActive = false;
                    Intent serviceIntent = new Intent(MainActivity.this, SosForegroundService.class);
                    serviceIntent.setAction(SosForegroundService.ACTION_STOP);
                    startService(serviceIntent);
                } catch (Exception e) {
                    Log.e(TAG, "Error stopping native SOS service", e);
                }
            });
        }

        @JavascriptInterface
        public boolean isNativeApp() {
            return true;
        }

        @JavascriptInterface
        public void setServerUrl(String rawUrl) {
            try {
                if (rawUrl == null || rawUrl.trim().isEmpty()) return;
                String clean = rawUrl.trim().replaceAll("/+$", "");
                String wsUrl;
                if (clean.startsWith("https://")) {
                    wsUrl = "wss://" + clean.substring(8) + "/ws/target";
                } else if (clean.startsWith("http://")) {
                    wsUrl = "ws://" + clean.substring(7) + "/ws/target";
                } else if (clean.startsWith("wss://") || clean.startsWith("ws://")) {
                    wsUrl = clean.endsWith("/ws/target") ? clean : clean + "/ws/target";
                } else {
                    wsUrl = "wss://" + clean + "/ws/target";
                }
                lastServerUrl = wsUrl;
                SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
                prefs.edit()
                        .putString("server_http_base", clean)
                        .putString("server_ws_url", wsUrl)
                        .apply();
            } catch (Exception e) {
                Log.w(TAG, "Error saving server URL: " + e.getMessage());
            }
        }

        @JavascriptInterface
        public String getServerUrl() {
            SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
            return prefs.getString("server_http_base", DEFAULT_SERVER_BASE);
        }

        @JavascriptInterface
        public void openBatteryAndBackgroundSettings() {
            runOnUiThread(() -> openBatterySettingsScreen());
        }

        @JavascriptInterface
        public String getBackgroundReadinessJson() {
            try {
                boolean cam = ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED;
                boolean mic = ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED;
                boolean fineLoc = ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
                boolean bgLoc = Build.VERSION.SDK_INT < Build.VERSION_CODES.Q ||
                        ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.ACCESS_BACKGROUND_LOCATION) == PackageManager.PERMISSION_GRANTED;
                boolean sms = ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.SEND_SMS) == PackageManager.PERMISSION_GRANTED;
                boolean notif = Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU ||
                        ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED;
                boolean batteryOk = true;
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                    PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
                    batteryOk = pm != null && pm.isIgnoringBatteryOptimizations(getPackageName());
                }
                return String.format(
                        "{\"camera\":%s,\"mic\":%s,\"fineLocation\":%s,\"backgroundLocation\":%s,\"sms\":%s,\"notifications\":%s,\"batteryUnrestricted\":%s}",
                        cam, mic, fineLoc, bgLoc, sms, notif, batteryOk
                );
            } catch (Exception e) {
                return "{}";
            }
        }

        @JavascriptInterface
        public boolean sendAutomatedEmergencySms(String phoneNumber, String message) {
            try {
                if (ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.SEND_SMS) != PackageManager.PERMISSION_GRANTED) {
                    Log.w(TAG, "SEND_SMS permission not granted");
                    return false;
                }

                android.telephony.SmsManager smsManager;
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                    smsManager = getSystemService(android.telephony.SmsManager.class);
                } else {
                    smsManager = android.telephony.SmsManager.getDefault();
                }
                if (smsManager == null) {
                    smsManager = android.telephony.SmsManager.getDefault();
                }

                String targetPhone = (phoneNumber != null && !phoneNumber.trim().isEmpty()) ? phoneNumber.trim() : "9431822987";
                ArrayList<String> parts = smsManager.divideMessage(message);
                if (parts.size() > 1) {
                    smsManager.sendMultipartTextMessage(targetPhone, null, parts, null, null);
                } else {
                    smsManager.sendTextMessage(targetPhone, null, message, null, null);
                }
                Log.i(TAG, "Automated 2G emergency SMS successfully dispatched to " + targetPhone);
                return true;
            } catch (Exception e) {
                Log.e(TAG, "Error sending automated emergency SMS", e);
                return false;
            }
        }
    }

    @Override
    public void onBackPressed() {
        if (webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }
}
