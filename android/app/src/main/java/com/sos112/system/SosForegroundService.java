package com.sos112.system;

import android.Manifest;
import android.app.AlarmManager;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.graphics.ImageFormat;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.Image;
import android.media.ImageReader;
import android.media.MediaRecorder;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;
import android.os.SystemClock;
import android.util.Base64;
import android.util.Log;

import androidx.annotation.NonNull;
import androidx.annotation.Nullable;
import androidx.core.app.NotificationCompat;
import androidx.core.content.ContextCompat;

import org.json.JSONArray;
import org.json.JSONObject;

import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Date;
import java.util.Locale;
import java.util.TimeZone;
import java.util.concurrent.TimeUnit;

import okhttp3.MediaType;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.RequestBody;
import okhttp3.Response;
import okhttp3.WebSocket;
import okhttp3.WebSocketListener;

public class SosForegroundService extends Service implements LocationListener {

    private static final String TAG = "SosForegroundService";
    private static final String CHANNEL_ID = "sajag_sos_persistent_channel";
    private static final String PREFS_SOS = "SajagSosServicePrefs";
    private static final int NOTIFICATION_ID = 112001;

    public static final String ACTION_START = "ACTION_START_SOS";
    public static final String ACTION_STOP = "ACTION_STOP_SOS";
    public static final String ACTION_CAMERA_FALLBACK_ON = "ACTION_CAMERA_FALLBACK_ON";
    public static final String ACTION_CAMERA_FALLBACK_OFF = "ACTION_CAMERA_FALLBACK_OFF";
    public static final String EXTRA_SERVER_URL = "EXTRA_SERVER_URL";
    public static final String EXTRA_TARGET_ID = "EXTRA_TARGET_ID";
    public static final String EXTRA_CITIZEN_PROFILE = "EXTRA_CITIZEN_PROFILE";
    public static final String EXTRA_CITIZEN_TOKEN = "EXTRA_CITIZEN_TOKEN";
    public static final String EXTRA_DEVICE_ID = "EXTRA_DEVICE_ID";
    public static final String EXTRA_IS_DRILL = "EXTRA_IS_DRILL";
    public static final String EXTRA_STARTED_FROM_UI = "EXTRA_STARTED_FROM_UI";

    private PowerManager.WakeLock wakeLock;
    private WifiManager.WifiLock wifiLock;
    private LocationManager locationManager;
    private OkHttpClient httpClient;
    private WebSocket webSocket;
    private volatile boolean isWsOpen = false;
    private String serverWsUrl = "";
    private String targetId = "SOS-APP-" + System.currentTimeMillis();
    private String citizenProfileJson = "";
    private String citizenToken = "";
    private String deviceId = "";
    private boolean isDrillMode = false;
    private boolean startedFromVisibleUi = true;
    private String fallbackStatus = "normal";

    private boolean isSosActive = false;
    private boolean isRecordingAudio = false;
    private boolean isCameraFallbackActive = false;
    private Runnable pendingCameraOpenRunnable;
    private Thread audioThread;
    private Handler reconnectHandler;
    private Location lastKnownLocation = null;
    private long lastBeaconSentMs = 0;
    private static final long BEACON_INTERVAL_MS = 3000;
    private static final String KEY_BEACON_QUEUE = "sajag_native_beacon_queue";
    private final Runnable continuousBeaconRunnable = new Runnable() {
        @Override
        public void run() {
            if (!isSosActive) return;
            if (lastKnownLocation != null) {
                queueLowNetBeacon(lastKnownLocation);
                flushLowNetBeaconQueue();
                String cid = extractCitizenId();
                if (!cid.isEmpty()) {
                    BleRelayManager.startSosAdvertising(SosForegroundService.this, cid, lastKnownLocation, readBatteryPct(), isDrillMode);
                }
            }
            BleRelayManager.flushRelayedPacketsSync(SosForegroundService.this);
            if (reconnectHandler != null) {
                reconnectHandler.postDelayed(this, BEACON_INTERVAL_MS);
            }
        }
    };

    // Background Camera2 Fallback fields (used when screen locks or WebView camera is throttled by OEM)
    private HandlerThread cameraBgThread;
    private Handler cameraBgHandler;
    private CameraDevice cameraDevice;
    private CameraCaptureSession captureSession;
    private ImageReader imageReader;
    private long lastFrameSentMs = 0;
    private static final long FRAME_INTERVAL_MS = 1200;

    @Override
    public void onCreate() {
        super.onCreate();
        reconnectHandler = new Handler(Looper.getMainLooper());
        acquireWakeAndWifiLocks();
        createNotificationChannel();
        initLocationManager();
    }

    private void acquireWakeAndWifiLocks() {
        try {
            PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
            if (pm != null) {
                wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "SajagSos:KeepAliveLock");
                wakeLock.acquire(24 * 60 * 60 * 1000L);
            }
            WifiManager wm = (WifiManager) getApplicationContext().getSystemService(Context.WIFI_SERVICE);
            if (wm != null) {
                wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "SajagSos:WifiLock");
                wifiLock.acquire();
            }
        } catch (Exception e) {
            Log.e(TAG, "Error acquiring wake/wifi lock", e);
        }
    }

    private void createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel channel = new NotificationChannel(
                    CHANNEL_ID,
                    getString(R.string.sos_service_channel),
                    NotificationManager.IMPORTANCE_HIGH
            );
            channel.setDescription(getString(R.string.sos_service_desc));
            channel.enableVibration(true);
            NotificationManager manager = getSystemService(NotificationManager.class);
            if (manager != null) {
                manager.createNotificationChannel(channel);
            }
        }
    }

    private Notification buildNotification() {
        Intent notificationIntent = new Intent(this, MainActivity.class);
        notificationIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        int piFlags = PendingIntent.FLAG_UPDATE_CURRENT | (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M ? PendingIntent.FLAG_IMMUTABLE : 0);
        PendingIntent pendingIntent = PendingIntent.getActivity(this, 0, notificationIntent, piFlags);

        Intent stopIntent = new Intent(this, SosForegroundService.class);
        stopIntent.setAction(ACTION_STOP);
        PendingIntent stopPi = PendingIntent.getService(this, 102, stopIntent, piFlags);

        String bodyText = "audio_gps_background".equals(fallbackStatus)
                ? "Audio & GPS active (Camera paused by Android background limit — tap to open UI)"
                : "Live GPS, Audio & Camera streaming active with your consent";

        return new NotificationCompat.Builder(this, CHANNEL_ID)
                .setContentTitle(isDrillMode ? "Sajag SOS — Pilot Drill Active" : "Sajag SOS Active")
                .setContentText(bodyText)
                .setSmallIcon(android.R.drawable.stat_notify_more)
                .setOngoing(true)
                .setPriority(NotificationCompat.PRIORITY_MAX)
                .setCategory(NotificationCompat.CATEGORY_ALARM)
                .setContentIntent(pendingIntent)
                .addAction(android.R.drawable.ic_menu_close_clear_cancel, "Stop SOS", stopPi)
                .build();
    }

    private void updateFallbackStatus(String status) {
        fallbackStatus = status;
        getSharedPreferences("SajagSosPrefs", MODE_PRIVATE).edit().putString("native_fallback_status", status).apply();
        NotificationManager manager = (NotificationManager) getSystemService(NotificationManager.class);
        if (manager != null && isSosActive) {
            manager.notify(NOTIFICATION_ID, buildNotification());
        }
    }

    private void startForegroundWithRuntimeTypes(Notification notification) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            int fgTypes = ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC;
            boolean hasFineLoc = ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
            boolean hasCoarseLoc = ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED;
            boolean hasMic = ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED;
            boolean hasCam = ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED;

            if (hasFineLoc || hasCoarseLoc) {
                fgTypes |= ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION;
            }
            if (hasMic && (startedFromVisibleUi || Build.VERSION.SDK_INT < Build.VERSION_CODES.R)) {
                fgTypes |= ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE;
            }
            // Android 11+/14+ prohibits starting camera FGS when app is not visible
            if (hasCam && startedFromVisibleUi && Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                fgTypes |= ServiceInfo.FOREGROUND_SERVICE_TYPE_CAMERA;
            } else if (!startedFromVisibleUi && Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                fallbackStatus = "audio_gps_background";
                getSharedPreferences("SajagSosPrefs", MODE_PRIVATE).edit().putString("native_fallback_status", fallbackStatus).apply();
            }

            try {
                startForeground(NOTIFICATION_ID, notification, fgTypes);
            } catch (Exception fgsEx) {
                Log.w(TAG, "Android 14 FGS camera/mic fallback to location+dataSync: " + fgsEx.getMessage());
                fallbackStatus = "audio_gps_background";
                getSharedPreferences("SajagSosPrefs", MODE_PRIVATE).edit().putString("native_fallback_status", fallbackStatus).apply();
                try {
                    startForeground(NOTIFICATION_ID, notification);
                } catch (Exception fallbackEx) {
                    Log.e(TAG, "Critical startForeground fallback failed", fallbackEx);
                }
            }
        } else {
            startForeground(NOTIFICATION_ID, notification);
        }
    }

    private void persistSosState(boolean active) {
        try {
            SecureTokenStore.saveSosState(this, active, serverWsUrl, targetId, isDrillMode);
            if (citizenToken != null && !citizenToken.isEmpty()) {
                SecureTokenStore.saveCitizenJwt(this, citizenToken);
            }
            if (citizenProfileJson != null && !citizenProfileJson.isEmpty()) {
                SecureTokenStore.saveCitizenProfileJson(this, citizenProfileJson);
            }
        } catch (Exception e) {
            Log.w(TAG, "Could not persist SOS state: " + e.getMessage());
        }
    }

    private boolean restoreSosStateIfActive() {
        try {
            if (!SecureTokenStore.isSosActive(this)) return false;
            String savedUrl = SecureTokenStore.getSavedWsUrl(this);
            String savedTarget = SecureTokenStore.getSavedTargetId(this);
            String savedProfile = SecureTokenStore.getCitizenProfileJson(this);
            String savedToken = SecureTokenStore.getCitizenJwt(this);
            String savedDev = SecureTokenStore.getOrCreateDeviceId(this);
            isDrillMode = SecureTokenStore.isDrillMode(this);
            if (!savedUrl.isEmpty()) serverWsUrl = savedUrl;
            if (!savedTarget.isEmpty()) targetId = savedTarget;
            if (!savedProfile.isEmpty()) citizenProfileJson = savedProfile;
            if (!savedToken.isEmpty()) citizenToken = savedToken;
            if (!savedDev.isEmpty()) deviceId = savedDev;
            return true;
        } catch (Exception e) {
            return false;
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent == null) {
            startedFromVisibleUi = false;
            // OS restarted START_STICKY service after process termination -> Android 11+/14+ audio+GPS fallback
            if (!restoreSosStateIfActive()) {
                stopSelf();
                return START_NOT_STICKY;
            }
        } else {
            String action = intent.getAction();
            if (ACTION_STOP.equals(action)) {
                persistSosState(false);
                stopSosBroadcasting();
                stopForeground(true);
                stopSelf();
                return START_NOT_STICKY;
            } else if (ACTION_CAMERA_FALLBACK_ON.equals(action)) {
                if (isSosActive) {
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R && !startedFromVisibleUi) {
                        updateFallbackStatus("audio_gps_background");
                    } else {
                        startNativeCameraCapture();
                    }
                }
                return START_STICKY;
            } else if (ACTION_CAMERA_FALLBACK_OFF.equals(action)) {
                stopNativeCameraCapture();
                updateFallbackStatus("normal");
                return START_STICKY;
            }

            startedFromVisibleUi = intent.getBooleanExtra(EXTRA_STARTED_FROM_UI, true);

            if (intent.hasExtra(EXTRA_SERVER_URL)) {
                String extraUrl = intent.getStringExtra(EXTRA_SERVER_URL);
                if (extraUrl != null && !extraUrl.isEmpty()) {
                    if (extraUrl.startsWith("ws://") && extraUrl.contains("render.com")) {
                        extraUrl = extraUrl.replace("ws://", "wss://");
                    }
                    serverWsUrl = extraUrl;
                }
            }
            if (intent.hasExtra(EXTRA_TARGET_ID)) {
                String extraTarget = intent.getStringExtra(EXTRA_TARGET_ID);
                if (extraTarget != null && !extraTarget.isEmpty()) {
                    targetId = extraTarget;
                }
            }
            if (intent.hasExtra(EXTRA_CITIZEN_PROFILE)) {
                String extraProfile = intent.getStringExtra(EXTRA_CITIZEN_PROFILE);
                if (extraProfile != null && !extraProfile.isEmpty()) {
                    citizenProfileJson = extraProfile;
                }
            }
            if (intent.hasExtra(EXTRA_CITIZEN_TOKEN)) {
                String extraToken = intent.getStringExtra(EXTRA_CITIZEN_TOKEN);
                if (extraToken != null && !extraToken.isEmpty()) {
                    citizenToken = extraToken;
                }
            }
            if (intent.hasExtra(EXTRA_DEVICE_ID)) {
                String extraDev = intent.getStringExtra(EXTRA_DEVICE_ID);
                if (extraDev != null && !extraDev.isEmpty()) {
                    deviceId = extraDev;
                }
            }
            isDrillMode = intent.getBooleanExtra(EXTRA_IS_DRILL, false);
        }

        if (citizenToken.isEmpty()) {
            citizenToken = SecureTokenStore.getCitizenJwt(this);
        }
        if (deviceId.isEmpty()) {
            deviceId = SecureTokenStore.getOrCreateDeviceId(this);
        }

        try {
            Notification notification = buildNotification();
            startForegroundWithRuntimeTypes(notification);
        } catch (Exception e) {
            Log.e(TAG, "Notification startForeground failed: " + e.getMessage());
        }

        persistSosState(true);
        try {
            startSosBroadcasting();
        } catch (Exception e) {
            Log.e(TAG, "Error in startSosBroadcasting", e);
        }
        return START_STICKY;
    }

    @Override
    public void onTaskRemoved(Intent rootIntent) {
        super.onTaskRemoved(rootIntent);
        if (!isSosActive) return;

        // If user or OS swipes task away from Recents during active SOS, keep Camera2 + service alive
        startNativeCameraCapture();
        try {
            Intent restartIntent = new Intent(getApplicationContext(), SosForegroundService.class);
            restartIntent.setAction(ACTION_START);
            restartIntent.putExtra(EXTRA_SERVER_URL, serverWsUrl);
            restartIntent.putExtra(EXTRA_TARGET_ID, targetId);
            if (!citizenProfileJson.isEmpty()) {
                restartIntent.putExtra(EXTRA_CITIZEN_PROFILE, citizenProfileJson);
            }
            int piFlags = PendingIntent.FLAG_ONE_SHOT | PendingIntent.FLAG_UPDATE_CURRENT;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                piFlags |= PendingIntent.FLAG_IMMUTABLE;
            }
            PendingIntent restartPi = PendingIntent.getService(getApplicationContext(), 11299, restartIntent, piFlags);
            AlarmManager am = (AlarmManager) getSystemService(Context.ALARM_SERVICE);
            if (am != null) {
                am.set(AlarmManager.ELAPSED_REALTIME_WAKEUP, SystemClock.elapsedRealtime() + 1000L, restartPi);
            }
        } catch (Exception e) {
            Log.w(TAG, "onTaskRemoved restart scheduling failed: " + e.getMessage());
        }
    }

    private void startSosBroadcasting() {
        if (isSosActive) return;
        isSosActive = true;

        connectWebSocket();
        startLocationTracking();
        startAudioStreaming();
        if (reconnectHandler != null) {
            reconnectHandler.removeCallbacks(continuousBeaconRunnable);
            reconnectHandler.postDelayed(continuousBeaconRunnable, BEACON_INTERVAL_MS);
        }
    }

    private void stopSosBroadcasting() {
        isSosActive = false;
        isWsOpen = false;
        if (reconnectHandler != null) {
            reconnectHandler.removeCallbacks(continuousBeaconRunnable);
        }
        stopNativeCameraCapture();
        stopLocationTracking();
        stopAudioStreaming();
        BleRelayManager.stopSosAdvertising(this);
        if (webSocket != null) {
            try {
                webSocket.close(1000, "SOS Disarmed");
            } catch (Exception ignored) {}
            webSocket = null;
        }
    }

    private void connectWebSocket() {
        if (!isSosActive) return;

        try {
            if (httpClient == null) {
                httpClient = new OkHttpClient.Builder()
                        .pingInterval(5, TimeUnit.SECONDS)
                        .retryOnConnectionFailure(true)
                        .build();
            }

            String fullUrl = serverWsUrl;
            int qIdx = fullUrl.indexOf("?");
            if (qIdx >= 0) {
                fullUrl = fullUrl.substring(0, qIdx);
            }
            if (fullUrl.startsWith("ws://") && fullUrl.contains("render.com")) {
                fullUrl = fullUrl.replace("ws://", "wss://");
            }
            if (!fullUrl.endsWith("/")) fullUrl += "/";
            fullUrl += targetId;
            if (!citizenToken.isEmpty()) {
                fullUrl += "?token=" + android.net.Uri.encode(citizenToken)
                        + "&device_id=" + android.net.Uri.encode(deviceId);
            }

            Request request = new Request.Builder().url(fullUrl).build();
            webSocket = httpClient.newWebSocket(request, new WebSocketListener() {
                @Override
                public void onOpen(WebSocket ws, Response response) {
                    isWsOpen = true;
                    Log.d(TAG, "Native SOS WebSocket Connected to " + serverWsUrl);
                    try {
                        JSONObject sosMsg = new JSONObject();
                        sosMsg.put("type", "sos_alert");
                        sosMsg.put("is_sos", true);
                        sosMsg.put("is_drill", isDrillMode);
                        sosMsg.put("targetId", targetId);
                        sosMsg.put("mode", isDrillMode ? "drill" : "native_background_persistence");
                        ws.send(sosMsg.toString());
                    } catch (Exception e) {
                        Log.e(TAG, "Handshake error", e);
                    }
                    flushLowNetBeaconQueue();
                }

                @Override
                public void onMessage(WebSocket ws, String text) {
                    Log.d(TAG, "Server command received: " + text);
                }

                @Override
                public void onFailure(WebSocket ws, Throwable t, @Nullable Response response) {
                    isWsOpen = false;
                    Log.w(TAG, "WebSocket failure, dispatching low-network SJG1 beacon and reconnecting in 3s...", t);
                    if (lastKnownLocation != null) {
                        queueLowNetBeacon(lastKnownLocation);
                    }
                    flushLowNetBeaconQueue();
                    scheduleReconnect();
                }

                @Override
                public void onClosed(WebSocket ws, int code, String reason) {
                    isWsOpen = false;
                    Log.d(TAG, "WebSocket closed: " + reason);
                    if (isSosActive) {
                        if (lastKnownLocation != null) {
                            queueLowNetBeacon(lastKnownLocation);
                        }
                        flushLowNetBeaconQueue();
                        scheduleReconnect();
                    }
                }
            });
        } catch (Exception e) {
            Log.e(TAG, "Error connecting WebSocket", e);
            scheduleReconnect();
        }
    }

    private void scheduleReconnect() {
        if (!isSosActive) return;
        reconnectHandler.postDelayed(() -> {
            if (isSosActive) connectWebSocket();
        }, 3000);
    }

    private String resolveHttpBaseUrl() {
        String saved = getSharedPreferences("SajagSosPrefs", MODE_PRIVATE).getString("server_http_base", "").trim();
        if (!saved.isEmpty()) return saved.replaceAll("/+$", "");
        String u = serverWsUrl != null ? serverWsUrl : "";
        int wsIdx = u.indexOf("/ws/");
        if (wsIdx > 0) u = u.substring(0, wsIdx);
        if (u.startsWith("wss://")) u = "https://" + u.substring(6);
        else if (u.startsWith("ws://")) u = "http://" + u.substring(5);
        return u.replaceAll("/+$", "");
    }

    private String extractCitizenId() {
        try {
            String jsonStr = citizenProfileJson;
            if (jsonStr == null || jsonStr.isEmpty()) {
                jsonStr = SecureTokenStore.getCitizenProfileJson(this);
            }
            if (jsonStr != null && !jsonStr.isEmpty()) {
                JSONObject obj = new JSONObject(jsonStr);
                return obj.optString("citizen_id", "").trim();
            }
        } catch (Exception ignored) {}
        return "";
    }

    private int readBatteryPct() {
        try {
            android.os.BatteryManager bm = (android.os.BatteryManager) getSystemService(Context.BATTERY_SERVICE);
            if (bm != null) {
                int lvl = bm.getIntProperty(android.os.BatteryManager.BATTERY_PROPERTY_CAPACITY);
                if (lvl >= 0 && lvl <= 100) return lvl;
            }
        } catch (Exception ignored) {}
        return 255;
    }

    private String encodeSajagBeacon(Location loc) {
        try {
            JSONObject obj = new JSONObject();
            obj.put("v", 1);
            String cid = extractCitizenId();
            if (!cid.isEmpty()) obj.put("cid", cid);
            obj.put("tid", targetId);
            obj.put("lat", Math.round(loc.getLatitude() * 1_000_000.0) / 1_000_000.0);
            obj.put("lng", Math.round(loc.getLongitude() * 1_000_000.0) / 1_000_000.0);
            obj.put("acc", Math.round(loc.getAccuracy()));
            obj.put("spd", Math.round(loc.getSpeed() * 10.0) / 10.0);
            obj.put("hdg", Math.round(loc.getBearing()));
            obj.put("ts", System.currentTimeMillis() / 1000L);
            obj.put("d", isDrillMode ? 1 : 0);
            byte[] bytes = obj.toString().getBytes(StandardCharsets.UTF_8);
            String b64 = Base64.encodeToString(bytes, Base64.URL_SAFE | Base64.NO_WRAP | Base64.NO_PADDING);
            return "SJG1." + b64;
        } catch (Exception e) {
            return "";
        }
    }

    private synchronized void queueLowNetBeacon(Location loc) {
        if (!isSosActive || loc == null) return;
        String pkt = encodeSajagBeacon(loc);
        if (pkt.isEmpty()) return;
        try {
            SharedPreferences sp = getSharedPreferences(PREFS_SOS, MODE_PRIVATE);
            String raw = sp.getString(KEY_BEACON_QUEUE, "[]");
            JSONArray arr = new JSONArray(raw);
            arr.put(pkt);
            JSONArray trimmed = new JSONArray();
            int start = Math.max(0, arr.length() - 50);
            for (int i = start; i < arr.length(); i++) {
                trimmed.put(arr.getString(i));
            }
            sp.edit().putString(KEY_BEACON_QUEUE, trimmed.toString()).apply();
        } catch (Exception ignored) {}
    }

    private void flushLowNetBeaconQueue() {
        if (!isSosActive || citizenToken == null || citizenToken.isEmpty()) return;
        String httpBase = resolveHttpBaseUrl();
        if (httpBase.isEmpty()) return;

        new Thread(() -> {
            try {
                SharedPreferences sp = getSharedPreferences(PREFS_SOS, MODE_PRIVATE);
                JSONArray arr = new JSONArray(sp.getString(KEY_BEACON_QUEUE, "[]"));
                if (arr.length() == 0) return;

                JSONObject bodyObj = new JSONObject();
                bodyObj.put("packets", arr);
                bodyObj.put("target_id", targetId);

                OkHttpClient beaconClient = (httpClient != null ? httpClient : new OkHttpClient()).newBuilder()
                        .callTimeout(6, TimeUnit.SECONDS)
                        .build();
                Request req = new Request.Builder()
                        .url(httpBase + "/api/sos/beacon")
                        .addHeader("Authorization", "Bearer " + citizenToken)
                        .addHeader("X-Device-Id", deviceId != null ? deviceId : "")
                        .post(RequestBody.create(bodyObj.toString(), MediaType.get("application/json; charset=utf-8")))
                        .build();
                try (Response resp = beaconClient.newCall(req).execute()) {
                    if (resp.isSuccessful()) {
                        sp.edit().putString(KEY_BEACON_QUEUE, "[]").apply();
                        Log.i(TAG, "Low-network SJG1 location beacons delivered to dashboard (" + arr.length() + ").");
                    }
                }
            } catch (Exception e) {
                Log.w(TAG, "Low-network beacon flush deferred: " + e.getMessage());
            }
        }).start();
    }

    private void initLocationManager() {
        locationManager = (LocationManager) getSystemService(Context.LOCATION_SERVICE);
    }

    private void startLocationTracking() {
        if (locationManager == null) return;
        try {
            if (locationManager.isProviderEnabled(LocationManager.GPS_PROVIDER)) {
                locationManager.requestLocationUpdates(LocationManager.GPS_PROVIDER, 1000L, 1.0f, this);
            }
            if (locationManager.isProviderEnabled(LocationManager.NETWORK_PROVIDER)) {
                locationManager.requestLocationUpdates(LocationManager.NETWORK_PROVIDER, 1000L, 1.0f, this);
            }
        } catch (SecurityException se) {
            Log.e(TAG, "Location permission missing", se);
        }
    }

    private void stopLocationTracking() {
        if (locationManager != null) {
            try {
                locationManager.removeUpdates(this);
            } catch (SecurityException ignored) {}
        }
    }

    @Override
    public void onLocationChanged(Location loc) {
        if (!isSosActive || loc == null) return;
        lastKnownLocation = loc;

        try {
            JSONObject gpsObj = new JSONObject();
            gpsObj.put("lat", loc.getLatitude());
            gpsObj.put("lng", loc.getLongitude());
            gpsObj.put("accuracy", Math.round(loc.getAccuracy()));
            gpsObj.put("speed", loc.getSpeed());
            gpsObj.put("heading", loc.getBearing());
            gpsObj.put("alt", loc.getAltitude());

            SimpleDateFormat sdf = new SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", Locale.US);
            sdf.setTimeZone(TimeZone.getTimeZone("UTC"));
            gpsObj.put("timestamp", sdf.format(new Date(loc.getTime())));

            JSONObject payload = new JSONObject();
            payload.put("type", "gps_update");
            payload.put("is_sos", true);
            payload.put("targetId", targetId);
            payload.put("gps", gpsObj);

            if (webSocket != null && isWsOpen) {
                webSocket.send(payload.toString());
            }
            long nowMs = System.currentTimeMillis();
            if (nowMs - lastBeaconSentMs >= 2000L || !isWsOpen) {
                lastBeaconSentMs = nowMs;
                queueLowNetBeacon(loc);
                flushLowNetBeaconQueue();
                String cid = extractCitizenId();
                if (!cid.isEmpty()) {
                    BleRelayManager.startSosAdvertising(this, cid, loc, readBatteryPct(), isDrillMode);
                }
            }
        } catch (Exception e) {
            Log.e(TAG, "Error packaging GPS update", e);
        }
    }

    @Override public void onStatusChanged(String provider, int status, Bundle extras) {}
    @Override public void onProviderEnabled(String provider) {}
    @Override public void onProviderDisabled(String provider) {}

    private void startAudioStreaming() {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            return;
        }
        isRecordingAudio = true;
        audioThread = new Thread(() -> {
            int sampleRate = 16000;
            int channelConfig = AudioFormat.CHANNEL_IN_MONO;
            int audioFormat = AudioFormat.ENCODING_PCM_16BIT;
            int bufferSize = AudioRecord.getMinBufferSize(sampleRate, channelConfig, audioFormat);
            if (bufferSize <= 0) bufferSize = 2048;

            AudioRecord recorder = null;
            try {
                recorder = new AudioRecord(
                        MediaRecorder.AudioSource.MIC,
                        sampleRate,
                        channelConfig,
                        audioFormat,
                        bufferSize * 2
                );

                if (recorder.getState() != AudioRecord.STATE_INITIALIZED) {
                    Log.e(TAG, "AudioRecord not initialized");
                    return;
                }

                recorder.startRecording();
                byte[] audioBuffer = new byte[bufferSize];

                while (isRecordingAudio && isSosActive) {
                    int readBytes = recorder.read(audioBuffer, 0, audioBuffer.length);
                    if (readBytes > 0 && webSocket != null) {
                        String b64Audio = Base64.encodeToString(audioBuffer, 0, readBytes, Base64.NO_WRAP);
                        JSONObject audioPayload = new JSONObject();
                        audioPayload.put("type", "audio_stream");
                        audioPayload.put("targetId", targetId);
                        audioPayload.put("data", b64Audio);
                        audioPayload.put("rate", sampleRate);
                        webSocket.send(audioPayload.toString());
                    }
                    Thread.sleep(100);
                }
            } catch (Exception e) {
                Log.e(TAG, "Audio streaming background loop error", e);
            } finally {
                if (recorder != null) {
                    try {
                        recorder.stop();
                        recorder.release();
                    } catch (Exception ignored) {}
                }
            }
        });
        audioThread.setPriority(Thread.MAX_PRIORITY);
        audioThread.start();
    }

    private void stopAudioStreaming() {
        isRecordingAudio = false;
        if (audioThread != null) {
            audioThread.interrupt();
            audioThread = null;
        }
    }

    // Native Camera2 Screen-Off / Background Capture Fallback
    private void startNativeCameraCapture() {
        if (isCameraFallbackActive || !isSosActive) return;
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            return;
        }
        isCameraFallbackActive = true;

        try {
            cameraBgThread = new HandlerThread("SosCameraBgThread");
            cameraBgThread.start();
            cameraBgHandler = new Handler(cameraBgThread.getLooper());

            CameraManager manager = (CameraManager) getSystemService(Context.CAMERA_SERVICE);
            if (manager == null) {
                isCameraFallbackActive = false;
                return;
            }

            String selectedCameraId = null;
            for (String cid : manager.getCameraIdList()) {
                CameraCharacteristics chars = manager.getCameraCharacteristics(cid);
                Integer facing = chars.get(CameraCharacteristics.LENS_FACING);
                if (facing != null && facing == CameraCharacteristics.LENS_FACING_FRONT) {
                    selectedCameraId = cid;
                    break;
                }
                if (selectedCameraId == null) selectedCameraId = cid;
            }

            if (selectedCameraId == null) {
                isCameraFallbackActive = false;
                return;
            }
            final String cameraIdToOpen = selectedCameraId;

            imageReader = ImageReader.newInstance(320, 240, ImageFormat.JPEG, 2);
            imageReader.setOnImageAvailableListener(reader -> {
                Image image = null;
                try {
                    image = reader.acquireLatestImage();
                    if (image == null || !isCameraFallbackActive || webSocket == null) return;
                    long now = System.currentTimeMillis();
                    if (now - lastFrameSentMs < FRAME_INTERVAL_MS) return;
                    lastFrameSentMs = now;

                    ByteBuffer buffer = image.getPlanes()[0].getBuffer();
                    byte[] bytes = new byte[buffer.remaining()];
                    buffer.get(bytes);

                    String b64Img = Base64.encodeToString(bytes, Base64.NO_WRAP);
                    if (b64Img.length() > 54000) return; // Enforce < 64 KB WebSocket frame limit
                    JSONObject frameMsg = new JSONObject();
                    frameMsg.put("type", "native_camera_frame");
                    frameMsg.put("targetId", targetId);
                    frameMsg.put("camera", "user");
                    frameMsg.put("image", "data:image/jpeg;base64," + b64Img);
                    webSocket.send(frameMsg.toString());
                } catch (Exception e) {
                    Log.w(TAG, "Frame encode/send warning: " + e.getMessage());
                } finally {
                    if (image != null) image.close();
                }
            }, cameraBgHandler);

            // Delay Camera2 open slightly so WebView finishes releasing hardware camera cleanly
            pendingCameraOpenRunnable = () -> {
                if (!isCameraFallbackActive || !isSosActive) return;
                try {
                    manager.openCamera(cameraIdToOpen, new CameraDevice.StateCallback() {
                        @Override
                        public void onOpened(@NonNull CameraDevice camera) {
                            if (!isCameraFallbackActive) {
                                camera.close();
                                return;
                            }
                            cameraDevice = camera;
                            try {
                                CaptureRequest.Builder reqBuilder = cameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
                                reqBuilder.addTarget(imageReader.getSurface());
                                reqBuilder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE);

                                cameraDevice.createCaptureSession(Collections.singletonList(imageReader.getSurface()),
                                        new CameraCaptureSession.StateCallback() {
                                            @Override
                                            public void onConfigured(@NonNull CameraCaptureSession session) {
                                                if (cameraDevice == null || !isCameraFallbackActive) return;
                                                captureSession = session;
                                                try {
                                                    captureSession.setRepeatingRequest(reqBuilder.build(), null, cameraBgHandler);
                                                    Log.i(TAG, "Background Camera2 stream running (Screen Locked / Minimized)");
                                                } catch (CameraAccessException e) {
                                                    Log.e(TAG, "Camera2 repeating request error", e);
                                                }
                                            }

                                            @Override
                                            public void onConfigureFailed(@NonNull CameraCaptureSession session) {
                                                Log.w(TAG, "Camera2 background session config failed");
                                            }
                                        }, cameraBgHandler);
                            } catch (Exception e) {
                                Log.e(TAG, "Camera2 preview setup failed", e);
                            }
                        }

                        @Override
                        public void onDisconnected(@NonNull CameraDevice camera) {
                            camera.close();
                            cameraDevice = null;
                        }

                        @Override
                        public void onError(@NonNull CameraDevice camera, int error) {
                            camera.close();
                            cameraDevice = null;
                            isCameraFallbackActive = false;
                            updateFallbackStatus("audio_gps_background");
                        }
                    }, cameraBgHandler);
                } catch (SecurityException se) {
                    Log.w(TAG, "Background Camera2 restricted by Android OS; keeping Audio + GPS", se);
                    isCameraFallbackActive = false;
                    updateFallbackStatus("audio_gps_background");
                } catch (Exception e) {
                    Log.e(TAG, "Error opening delayed background Camera2", e);
                    isCameraFallbackActive = false;
                    updateFallbackStatus("audio_gps_background");
                }
            };
            cameraBgHandler.postDelayed(pendingCameraOpenRunnable, 400);
        } catch (SecurityException se) {
            Log.w(TAG, "Background Camera2 restricted by Android OS; keeping Audio + GPS", se);
            isCameraFallbackActive = false;
            updateFallbackStatus("audio_gps_background");
        } catch (Exception e) {
            Log.e(TAG, "Error starting background Camera2", e);
            isCameraFallbackActive = false;
            updateFallbackStatus("audio_gps_background");
        }
    }

    private void stopNativeCameraCapture() {
        isCameraFallbackActive = false;
        try {
            if (cameraBgHandler != null && pendingCameraOpenRunnable != null) {
                cameraBgHandler.removeCallbacks(pendingCameraOpenRunnable);
                pendingCameraOpenRunnable = null;
            }
            if (captureSession != null) {
                captureSession.close();
                captureSession = null;
            }
            if (cameraDevice != null) {
                cameraDevice.close();
                cameraDevice = null;
            }
            if (imageReader != null) {
                imageReader.close();
                imageReader = null;
            }
            if (cameraBgThread != null) {
                cameraBgThread.quitSafely();
                cameraBgThread = null;
                cameraBgHandler = null;
            }
        } catch (Exception ignored) {}
    }

    @Override
    public void onDestroy() {
        stopSosBroadcasting();
        if (wakeLock != null && wakeLock.isHeld()) {
            wakeLock.release();
        }
        if (wifiLock != null && wifiLock.isHeld()) {
            wifiLock.release();
        }
        super.onDestroy();
    }

    @Nullable
    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
