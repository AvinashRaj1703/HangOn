package com.sos112.system;

import android.Manifest;
import android.app.AlertDialog;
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
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import androidx.annotation.NonNull;
import androidx.annotation.Nullable;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;

import java.io.InputStream;
import java.util.ArrayList;
import java.util.List;

public class MainActivity extends AppCompatActivity {

    private static final String TAG = "MainActivity";
    private static final int PERMISSION_REQ_CODE = 1121;
    private static final int BG_LOC_REQ_CODE = 1122;
    private static final String PREFS_NAME = "SajagSosPrefs";
    private static final String DEFAULT_SERVER_BASE = BuildConfig.DEFAULT_SERVER_URL;
    private static final String ASSET_ORIGIN = "https://localassets.sajag.internal";
    private static final String ASSET_ENTRY_URL = ASSET_ORIGIN + "/target_web.html";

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
    private boolean isVisibleInForeground = false;
    private boolean isScreenOff = false;
    private android.content.BroadcastReceiver screenStateReceiver;
    private String lastServerUrl = toWsTargetUrl(DEFAULT_SERVER_BASE);
    private String lastTargetId = "";

    private String[] buildRequiredPermissions() {
        List<String> perms = new ArrayList<>();
        perms.add(Manifest.permission.CAMERA);
        perms.add(Manifest.permission.RECORD_AUDIO);
        perms.add(Manifest.permission.ACCESS_FINE_LOCATION);
        perms.add(Manifest.permission.ACCESS_COARSE_LOCATION);
        if (BuildConfig.ALLOW_DIRECT_SMS) {
            perms.add(Manifest.permission.SEND_SMS);
        }
        return perms.toArray(new String[0]);
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_main);

        String savedWs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getString("server_ws_url", "");
        if (!savedWs.isEmpty()) {
            lastServerUrl = savedWs;
        }

        setupWindowStyles();
        setupWebView();
        setupScreenStateReceiver();
    }

    private void setupScreenStateReceiver() {
        android.content.IntentFilter filter = new android.content.IntentFilter();
        filter.addAction(Intent.ACTION_SCREEN_OFF);
        filter.addAction(Intent.ACTION_SCREEN_ON);
        filter.addAction(Intent.ACTION_USER_PRESENT);

        screenStateReceiver = new android.content.BroadcastReceiver() {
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
            }
        };

        ContextCompat.registerReceiver(this, screenStateReceiver, filter, ContextCompat.RECEIVER_EXPORTED);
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

    @Override
    protected void onUserLeaveHint() {
        super.onUserLeaveHint();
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
        if (isSosActive && isInPictureInPictureMode) {
            toggleNativeCameraFallback(false);
            if (webView != null) {
                webView.onResume();
                webView.resumeTimers();
            }
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        isVisibleInForeground = true;
        if (webView != null) {
            webView.onResume();
            webView.resumeTimers();
        }
        if (isSosActive && !isScreenOff) {
            toggleNativeCameraFallback(false);
        }
        // Sync if notification "Stop SOS" stopped the active session while app was closed
        if (isSosActive && !SecureTokenStore.isSosActive(this)) {
            isSosActive = false;
            if (webView != null) {
                webView.evaluateJavascript("if (typeof handleExternalSosStopped === 'function') { handleExternalSosStopped(); }", null);
            }
        }
    }

    @Override
    protected void onPause() {
        super.onPause();
        isVisibleInForeground = false;
        if (isSosActive && webView != null) {
            webView.onResume();
            webView.resumeTimers();
        }
    }

    @Override
    protected void onStop() {
        super.onStop();
        if (isSosActive && !isInPictureInPictureModeSafely()) {
            toggleNativeCameraFallback(true);
        }
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        if (screenStateReceiver != null) {
            try {
                unregisterReceiver(screenStateReceiver);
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

    private boolean isAllowedWebOrigin(Uri uri) {
        if (uri == null) return false;
        String urlStr = uri.toString();
        if (urlStr.startsWith(ASSET_ORIGIN)) return true;
        try {
            Uri configured = Uri.parse(getSavedHttpServerBase());
            return configured.getScheme() != null
                    && configured.getScheme().equalsIgnoreCase(uri.getScheme())
                    && configured.getHost() != null
                    && configured.getHost().equalsIgnoreCase(uri.getHost())
                    && configured.getPort() == uri.getPort();
        } catch (Exception e) {
            return false;
        }
    }

    private String getSavedHttpServerBase() {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        return prefs.getString("server_http_base", DEFAULT_SERVER_BASE);
    }

    private void setupWebView() {
        // Release security hardening: disable WebView remote debugging in release builds
        if (BuildConfig.DEBUG) {
            WebView.setWebContentsDebuggingEnabled(true);
        } else {
            WebView.setWebContentsDebuggingEnabled(false);
        }

        webView = findViewById(R.id.webView);
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(false);
        settings.setGeolocationEnabled(true);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setAllowFileAccessFromFileURLs(false);
        settings.setAllowUniversalAccessFromFileURLs(false);
        settings.setCacheMode(WebSettings.LOAD_DEFAULT);

        webView.setBackgroundColor(Color.parseColor("#f0f4f9"));

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onPermissionRequest(final PermissionRequest request) {
                runOnUiThread(() -> {
                    try {
                        if (isAllowedWebOrigin(request.getOrigin())) {
                            request.grant(request.getResources());
                        } else {
                            request.deny();
                        }
                    } catch (Exception e) {
                        Log.e(TAG, "Error handling web permission request", e);
                    }
                });
            }

            @Override
            public void onGeolocationPermissionsShowPrompt(String origin, android.webkit.GeolocationPermissions.Callback callback) {
                boolean allowed = false;
                try {
                    allowed = isAllowedWebOrigin(Uri.parse(origin));
                } catch (Exception ignored) {}
                callback.invoke(origin, allowed, false);
            }
        });

        webView.setWebViewClient(new WebViewClient() {
            @Nullable
            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                Uri uri = request != null ? request.getUrl() : null;
                if (uri != null && "localassets.sajag.internal".equalsIgnoreCase(uri.getHost())) {
                    try {
                        InputStream is = getAssets().open("target_web.html");
                        return new WebResourceResponse("text/html", "UTF-8", is);
                    } catch (Exception e) {
                        Log.e(TAG, "Asset open failed", e);
                    }
                }
                return super.shouldInterceptRequest(view, request);
            }

            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request != null ? request.getUrl() : null;
                if (uri == null) return true;
                String scheme = uri.getScheme() != null ? uri.getScheme().toLowerCase() : "";
                if ("smsto".equals(scheme) || "sms".equals(scheme) || "mailto".equals(scheme)) {
                    try {
                        startActivity(new Intent(Intent.ACTION_SENDTO, uri));
                    } catch (Exception ignored) {}
                    return true;
                }
                if ("tel".equals(scheme)) {
                    try {
                        startActivity(new Intent(Intent.ACTION_DIAL, uri));
                    } catch (Exception ignored) {}
                    return true;
                }
                if (isAllowedWebOrigin(uri)) {
                    // Open privacy policy externally or inside same verified origin only
                    if (uri.getPath() != null && uri.getPath().startsWith("/privacy")) {
                        try {
                            startActivity(new Intent(Intent.ACTION_VIEW, uri));
                        } catch (Exception ignored) {}
                        return true;
                    }
                    return false;
                }
                Log.w(TAG, "Blocked navigation to untrusted origin: " + uri);
                return true;
            }
        });

        webView.addJavascriptInterface(new AndroidBridge(), "AndroidBridge");
        webView.loadUrl(ASSET_ENTRY_URL);
    }

    private void showRationaleAndRequestPermissions() {
        List<String> missing = new ArrayList<>();
        for (String perm : buildRequiredPermissions()) {
            if (ContextCompat.checkSelfPermission(this, perm) != PackageManager.PERMISSION_GRANTED) {
                missing.add(perm);
            }
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                missing.add(Manifest.permission.POST_NOTIFICATIONS);
            }
        }
        if (missing.isEmpty()) {
            ensureBackgroundLocationWithRationale();
            return;
        }

        new AlertDialog.Builder(this)
                .setTitle("Permissions Required for SOS / आपातकालीन अनुमतियाँ")
                .setMessage("Sajag SOS needs Camera, Microphone, Location, and Notification permissions ONLY so you can stream live help to your chosen and nearest stations after pressing SOS. Nothing runs before SOS.\n\nकेवल SOS दबाने पर ही कैमरा, माइक्रोफ़ोन और लोकेशन साझा की जाएगी।")
                .setPositiveButton("Continue / आगे बढ़ें", (d, w) ->
                        ActivityCompat.requestPermissions(this, missing.toArray(new String[0]), PERMISSION_REQ_CODE))
                .setNegativeButton("Cancel / रद्द करें", null)
                .show();
    }

    private void ensureBackgroundLocationWithRationale() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            boolean hasFine = ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
            boolean hasBg = ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_BACKGROUND_LOCATION) == PackageManager.PERMISSION_GRANTED;
            if (hasFine && !hasBg) {
                new AlertDialog.Builder(this)
                        .setTitle("Background Location / बैकग्राउंड लोकेशन")
                        .setMessage("Allow location access 'All the time' so responders still get GPS updates if your screen locks during an active SOS.\n\nस्क्रीन लॉक होने पर भी SOS लोकेशन भेजने हेतु 'हमेशा अनुमति दें' चुनें।")
                        .setPositiveButton("Allow / अनुमति दें", (d, w) ->
                                ActivityCompat.requestPermissions(this, new String[]{Manifest.permission.ACCESS_BACKGROUND_LOCATION}, BG_LOC_REQ_CODE))
                        .setNegativeButton("Skip / अभी नहीं", null)
                        .show();
            }
        }
    }

    private void openBatterySettingsScreen() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            try {
                Intent appSettings = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS);
                appSettings.setData(Uri.parse("package:" + getPackageName()));
                startActivity(appSettings);
                Toast.makeText(this, "Tap Battery -> Unrestricted for reliable SOS updates", Toast.LENGTH_LONG).show();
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
            ensureBackgroundLocationWithRationale();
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
        public void clearLocalAuthData() {
            try {
                SecureTokenStore.clearAllCitizenData(MainActivity.this);
                getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().clear().apply();
            } catch (Exception ignored) {}
        }

        @JavascriptInterface
        public void ensureUnrestrictedPermissions() {
            runOnUiThread(() -> showRationaleAndRequestPermissions());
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
                    serviceIntent.putExtra(SosForegroundService.EXTRA_STARTED_FROM_UI, isVisibleInForeground);

                    String pilotSms = getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getString("pilot_sms_number", "");
                    if (!pilotSms.isEmpty()) {
                        serviceIntent.putExtra(SosForegroundService.EXTRA_SMS_TARGET, pilotSms);
                    }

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
                String wsUrl = toWsTargetUrl(clean);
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
            return getSavedHttpServerBase();
        }

        @JavascriptInterface
        public void setPilotSmsNumber(String number) {
            String clean = number != null ? number.trim() : "";
            String digits = clean.replaceAll("\\D", "");
            if ("112".equals(digits)) clean = "";
            getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().putString("pilot_sms_number", clean).apply();
        }

        @JavascriptInterface
        public String getNativeFallbackStatus() {
            return getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getString("native_fallback_status", "normal");
        }

        @JavascriptInterface
        public void openSmsComposer(String phoneNumber, String bodyText) {
            String clean = phoneNumber != null ? phoneNumber.trim() : "";
            String digits = clean.replaceAll("\\D", "");
            if (clean.isEmpty() || "112".equals(digits)) {
                return;
            }
            runOnUiThread(() -> {
                try {
                    Intent smsIntent = new Intent(Intent.ACTION_SENDTO, Uri.parse("smsto:" + Uri.encode(clean)));
                    if (bodyText != null && !bodyText.isEmpty()) {
                        smsIntent.putExtra("sms_body", bodyText);
                    }
                    startActivity(smsIntent);
                } catch (Exception e) {
                    Log.w(TAG, "Could not launch SMS composer", e);
                }
            });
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
                boolean notif = Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU ||
                        ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED;
                boolean batteryOk = true;
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                    PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
                    batteryOk = pm != null && pm.isIgnoringBatteryOptimizations(getPackageName());
                }
                return String.format(
                        "{\"camera\":%s,\"mic\":%s,\"fineLocation\":%s,\"backgroundLocation\":%s,\"notifications\":%s,\"batteryUnrestricted\":%s}",
                        cam, mic, fineLoc, bgLoc, notif, batteryOk
                );
            } catch (Exception e) {
                return "{}";
            }
        }
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }
}
