package com.sos112.system;

import android.Manifest;
import android.app.PendingIntent;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothManager;
import android.bluetooth.le.AdvertiseCallback;
import android.bluetooth.le.AdvertiseData;
import android.bluetooth.le.AdvertiseSettings;
import android.bluetooth.le.BluetoothLeAdvertiser;
import android.bluetooth.le.BluetoothLeScanner;
import android.bluetooth.le.ScanFilter;
import android.bluetooth.le.ScanSettings;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.location.Location;
import android.os.Build;
import android.util.Base64;
import android.util.Log;

import androidx.core.content.ContextCompat;

import org.json.JSONArray;
import org.json.JSONObject;

import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.Locale;
import java.util.concurrent.TimeUnit;

import okhttp3.MediaType;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.RequestBody;
import okhttp3.Response;

/**
 * Handles hands-free zero-network BLE SOS broadcasting (on victim device) and
 * background BLE scan + automatic cloud upload (on nearby Sajag helper phones).
 *
 * Wire format (23 bytes in Manufacturer Specific Data under Company ID 0x534A "SJ"):
 *   [0]     version/flags (0x01, bit 1 = drill mode)
 *   [1..6]  6-byte citizen hex suffix (matches CIT-XXXXXXXXXXXX)
 *   [7..10] int32 latitude * 1e6 (big-endian)
 *   [11..14]int32 longitude * 1e6 (big-endian)
 *   [15..16]uint16 accuracy in meters
 *   [17..20]uint32 epoch seconds
 *   [21]    uint8 battery percentage (0..100, 255 = unknown)
 *   [22]    CRC-8 (poly 0x07) over bytes [0..21]
 */
public final class BleRelayManager {

    private static final String TAG = "SajagBleRelay";
    public static final int COMPANY_ID = 0x534A;
    public static final int PAYLOAD_LEN = 23;
    private static final String PREFS_BLE = "SajagBleRelayPrefs";
    private static final String KEY_RELAY_ENABLED = "ble_relay_enabled";
    private static final String KEY_RELAY_QUEUE = "ble_relay_queue";
    private static final String KEY_SEEN_CACHE = "ble_seen_dedupe";
    private static final String KEY_RELAYED_COUNT = "ble_relayed_count";
    private static final String KEY_CAPTURED_COUNT = "ble_captured_count";
    private static final String KEY_LAST_ADV_AT = "ble_last_adv_at";
    private static final int SCAN_PI_REQ_CODE = 11261;

    private static BluetoothLeAdvertiser activeAdvertiser;
    private static AdvertiseCallback activeAdvCallback;
    private static final OkHttpClient HTTP_CLIENT = new OkHttpClient.Builder()
            .callTimeout(8, TimeUnit.SECONDS)
            .build();

    private BleRelayManager() {}

    public static boolean isRelayEnabled(Context ctx) {
        return ctx.getApplicationContext()
                .getSharedPreferences(PREFS_BLE, Context.MODE_PRIVATE)
                .getBoolean(KEY_RELAY_ENABLED, true);
    }

    public static void setRelayEnabled(Context ctx, boolean enabled) {
        ctx.getApplicationContext()
                .getSharedPreferences(PREFS_BLE, Context.MODE_PRIVATE)
                .edit()
                .putBoolean(KEY_RELAY_ENABLED, enabled)
                .apply();
        if (enabled) {
            startBackgroundScan(ctx);
        } else {
            stopBackgroundScan(ctx);
        }
    }

    public static boolean hasScanPermission(Context ctx) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            return ContextCompat.checkSelfPermission(ctx, Manifest.permission.BLUETOOTH_SCAN) == PackageManager.PERMISSION_GRANTED;
        }
        return ContextCompat.checkSelfPermission(ctx, Manifest.permission.BLUETOOTH) == PackageManager.PERMISSION_GRANTED
                && ContextCompat.checkSelfPermission(ctx, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
    }

    public static boolean hasAdvertisePermission(Context ctx) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            return ContextCompat.checkSelfPermission(ctx, Manifest.permission.BLUETOOTH_ADVERTISE) == PackageManager.PERMISSION_GRANTED;
        }
        return ContextCompat.checkSelfPermission(ctx, Manifest.permission.BLUETOOTH_ADMIN) == PackageManager.PERMISSION_GRANTED
                || ContextCompat.checkSelfPermission(ctx, Manifest.permission.BLUETOOTH) == PackageManager.PERMISSION_GRANTED;
    }

    public static byte crc8(byte[] data, int len) {
        int crc = 0;
        for (int i = 0; i < len; i++) {
            crc ^= (data[i] & 0xFF);
            for (int b = 0; b < 8; b++) {
                if ((crc & 0x80) != 0) {
                    crc = ((crc << 1) ^ 0x07) & 0xFF;
                } else {
                    crc = (crc << 1) & 0xFF;
                }
            }
        }
        return (byte) (crc & 0xFF);
    }

    public static byte[] encodeBlePayload(String citizenId, Location loc, int batteryPct, boolean isDrill) {
        if (citizenId == null || loc == null) return null;
        String hex = citizenId.trim().toUpperCase(Locale.US).replace("CIT-", "").replaceAll("[^0-9A-F]", "");
        if (hex.length() < 12) return null;
        hex = hex.substring(0, 12);

        byte[] out = new byte[PAYLOAD_LEN];
        ByteBuffer buf = ByteBuffer.wrap(out).order(ByteOrder.BIG_ENDIAN);
        buf.put((byte) (isDrill ? 0x03 : 0x01));
        for (int i = 0; i < 6; i++) {
            int val = Integer.parseInt(hex.substring(i * 2, i * 2 + 2), 16);
            buf.put((byte) val);
        }
        buf.putInt((int) Math.round(loc.getLatitude() * 1_000_000.0));
        buf.putInt((int) Math.round(loc.getLongitude() * 1_000_000.0));
        int acc = Math.max(0, Math.min(65535, Math.round(loc.getAccuracy())));
        buf.putShort((short) acc);
        long tsSec = System.currentTimeMillis() / 1000L;
        buf.putInt((int) tsSec);
        int bat = (batteryPct >= 0 && batteryPct <= 100) ? batteryPct : 255;
        buf.put((byte) bat);
        out[22] = crc8(out, 22);
        return out;
    }

    public static String decodeBlePayloadToSjg1(byte[] raw) {
        if (raw == null || raw.length != PAYLOAD_LEN) return "";
        if (crc8(raw, 22) != raw[22]) return "";
        int versionByte = raw[0] & 0xFF;
        if ((versionByte & 0x01) == 0) return "";
        boolean isDrill = (versionByte & 0x02) != 0;

        StringBuilder hex = new StringBuilder("CIT-");
        for (int i = 1; i <= 6; i++) {
            hex.append(String.format(Locale.US, "%02X", raw[i] & 0xFF));
        }

        ByteBuffer buf = ByteBuffer.wrap(raw, 7, 15).order(ByteOrder.BIG_ENDIAN);
        double lat = buf.getInt() / 1_000_000.0;
        double lng = buf.getInt() / 1_000_000.0;
        int acc = buf.getShort() & 0xFFFF;
        long ts = buf.getInt() & 0xFFFFFFFFL;
        int bat = buf.get() & 0xFF;
        if (lat < -90.0 || lat > 90.0 || lng < -180.0 || lng > 180.0) return "";

        try {
            JSONObject obj = new JSONObject();
            obj.put("v", 1);
            obj.put("cid", hex.toString());
            obj.put("lat", Math.round(lat * 1_000_000.0) / 1_000_000.0);
            obj.put("lng", Math.round(lng * 1_000_000.0) / 1_000_000.0);
            obj.put("acc", acc);
            obj.put("ts", ts);
            obj.put("d", isDrill ? 1 : 0);
            if (bat <= 100) obj.put("bat", bat);
            byte[] bytes = obj.toString().getBytes(StandardCharsets.UTF_8);
            String b64 = Base64.encodeToString(bytes, Base64.URL_SAFE | Base64.NO_WRAP | Base64.NO_PADDING);
            return "SJG1." + b64;
        } catch (Exception e) {
            return "";
        }
    }

    public static synchronized void startSosAdvertising(Context ctx, String citizenId, Location loc, int batteryPct, boolean isDrill) {
        if (ctx == null || loc == null || !hasAdvertisePermission(ctx)) return;
        byte[] payload = encodeBlePayload(citizenId, loc, batteryPct, isDrill);
        if (payload == null) return;

        try {
            BluetoothManager bm = (BluetoothManager) ctx.getSystemService(Context.BLUETOOTH_SERVICE);
            BluetoothAdapter adapter = bm != null ? bm.getAdapter() : null;
            if (adapter == null || !adapter.isEnabled()) return;
            BluetoothLeAdvertiser advertiser = adapter.getBluetoothLeAdvertiser();
            if (advertiser == null) return;

            stopSosAdvertising(ctx);

            AdvertiseSettings settings = new AdvertiseSettings.Builder()
                    .setAdvertiseMode(AdvertiseSettings.ADVERTISE_MODE_LOW_POWER)
                    .setTxPowerLevel(AdvertiseSettings.ADVERTISE_TX_POWER_HIGH)
                    .setConnectable(false)
                    .setTimeout(0)
                    .build();

            AdvertiseData data = new AdvertiseData.Builder()
                    .setIncludeDeviceName(false)
                    .setIncludeTxPowerLevel(false)
                    .addManufacturerData(COMPANY_ID, payload)
                    .build();

            activeAdvertiser = advertiser;
            activeAdvCallback = new AdvertiseCallback() {
                @Override
                public void onStartSuccess(AdvertiseSettings settingsInEffect) {
                    ctx.getApplicationContext()
                            .getSharedPreferences(PREFS_BLE, Context.MODE_PRIVATE)
                            .edit()
                            .putLong(KEY_LAST_ADV_AT, System.currentTimeMillis())
                            .apply();
                }

                @Override
                public void onStartFailure(int errorCode) {
                    Log.w(TAG, "BLE SOS advertise failed code=" + errorCode);
                }
            };
            advertiser.startAdvertising(settings, data, activeAdvCallback);
        } catch (SecurityException se) {
            Log.w(TAG, "BLE advertise permission denied: " + se.getMessage());
        } catch (Exception e) {
            Log.w(TAG, "BLE advertise error: " + e.getMessage());
        }
    }

    public static synchronized void stopSosAdvertising(Context ctx) {
        try {
            if (activeAdvertiser != null && activeAdvCallback != null && hasAdvertisePermission(ctx)) {
                activeAdvertiser.stopAdvertising(activeAdvCallback);
            }
        } catch (Exception ignored) {
        } finally {
            activeAdvCallback = null;
        }
    }

    private static PendingIntent buildScanPendingIntent(Context ctx) {
        Intent intent = new Intent(ctx.getApplicationContext(), BleRelayReceiver.class);
        intent.setAction(BleRelayReceiver.ACTION_BLE_SCAN_RESULT);
        int flags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            flags |= PendingIntent.FLAG_MUTABLE;
        }
        return PendingIntent.getBroadcast(ctx.getApplicationContext(), SCAN_PI_REQ_CODE, intent, flags);
    }

    public static void startBackgroundScan(Context ctx) {
        if (ctx == null || !isRelayEnabled(ctx) || !hasScanPermission(ctx)) return;
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return;
        try {
            BluetoothManager bm = (BluetoothManager) ctx.getSystemService(Context.BLUETOOTH_SERVICE);
            BluetoothAdapter adapter = bm != null ? bm.getAdapter() : null;
            if (adapter == null || !adapter.isEnabled()) return;
            BluetoothLeScanner scanner = adapter.getBluetoothLeScanner();
            if (scanner == null) return;

            // Match any Sajag BLE SOS manufacturer frame (version bitmask 0x01)
            byte[] filterData = new byte[] { 0x01 };
            byte[] filterMask = new byte[] { 0x01 };
            ScanFilter filter = new ScanFilter.Builder()
                    .setManufacturerData(COMPANY_ID, filterData, filterMask)
                    .build();

            ScanSettings settings = new ScanSettings.Builder()
                    .setScanMode(ScanSettings.SCAN_MODE_LOW_POWER)
                    .build();

            scanner.startScan(Collections.singletonList(filter), settings, buildScanPendingIntent(ctx));
            Log.i(TAG, "Started background BLE SOS community relay scan.");
        } catch (SecurityException se) {
            Log.w(TAG, "BLE scan permission missing: " + se.getMessage());
        } catch (Exception e) {
            Log.w(TAG, "Could not start background BLE scan: " + e.getMessage());
        }
    }

    public static void stopBackgroundScan(Context ctx) {
        if (ctx == null || Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return;
        try {
            BluetoothManager bm = (BluetoothManager) ctx.getSystemService(Context.BLUETOOTH_SERVICE);
            BluetoothAdapter adapter = bm != null ? bm.getAdapter() : null;
            BluetoothLeScanner scanner = adapter != null ? adapter.getBluetoothLeScanner() : null;
            if (scanner != null && hasScanPermission(ctx)) {
                scanner.stopScan(buildScanPendingIntent(ctx));
            }
        } catch (Exception ignored) {}
    }

    public static synchronized void queueCapturedPacket(Context ctx, String sjg1Packet) {
        if (ctx == null || sjg1Packet == null || sjg1Packet.isEmpty()) return;
        SharedPreferences sp = ctx.getApplicationContext().getSharedPreferences(PREFS_BLE, Context.MODE_PRIVATE);

        // Deduplicate identical packets within recent history
        String seenRaw = sp.getString(KEY_SEEN_CACHE, "[]");
        try {
            JSONArray seen = new JSONArray(seenRaw);
            for (int i = 0; i < seen.length(); i++) {
                if (sjg1Packet.equals(seen.getString(i))) return;
            }
            seen.put(sjg1Packet);
            JSONArray trimmedSeen = new JSONArray();
            for (int i = Math.max(0, seen.length() - 60); i < seen.length(); i++) {
                trimmedSeen.put(seen.getString(i));
            }

            JSONArray queue = new JSONArray(sp.getString(KEY_RELAY_QUEUE, "[]"));
            queue.put(sjg1Packet);
            JSONArray trimmedQueue = new JSONArray();
            for (int i = Math.max(0, queue.length() - 50); i < queue.length(); i++) {
                trimmedQueue.put(queue.getString(i));
            }

            int capCount = sp.getInt(KEY_CAPTURED_COUNT, 0) + 1;
            sp.edit()
                    .putString(KEY_SEEN_CACHE, trimmedSeen.toString())
                    .putString(KEY_RELAY_QUEUE, trimmedQueue.toString())
                    .putInt(KEY_CAPTURED_COUNT, capCount)
                    .apply();
        } catch (Exception ignored) {}
    }

    public static void flushRelayedPacketsSync(Context ctx) {
        if (ctx == null) return;
        Context appCtx = ctx.getApplicationContext();
        String jwt = SecureTokenStore.getCitizenJwt(appCtx);
        String devId = SecureTokenStore.getOrCreateDeviceId(appCtx);
        if (jwt == null || jwt.isEmpty()) return;

        SharedPreferences mainPrefs = appCtx.getSharedPreferences("SajagSosPrefs", Context.MODE_PRIVATE);
        String httpBase = mainPrefs.getString("server_http_base", BuildConfig.DEFAULT_SERVER_URL).trim().replaceAll("/+$", "");
        if (httpBase.isEmpty()) return;

        SharedPreferences sp = appCtx.getSharedPreferences(PREFS_BLE, Context.MODE_PRIVATE);
        try {
            JSONArray arr = new JSONArray(sp.getString(KEY_RELAY_QUEUE, "[]"));
            if (arr.length() == 0) return;

            JSONObject bodyObj = new JSONObject();
            bodyObj.put("packets", arr);

            Request req = new Request.Builder()
                    .url(httpBase + "/api/sos/beacon/relay")
                    .addHeader("Authorization", "Bearer " + jwt)
                    .addHeader("X-Device-Id", devId != null ? devId : "")
                    .post(RequestBody.create(bodyObj.toString(), MediaType.get("application/json; charset=utf-8")))
                    .build();

            try (Response resp = HTTP_CLIENT.newCall(req).execute()) {
                if (resp.isSuccessful()) {
                    int totalRelayed = sp.getInt(KEY_RELAYED_COUNT, 0) + arr.length();
                    sp.edit()
                            .putString(KEY_RELAY_QUEUE, "[]")
                            .putInt(KEY_RELAYED_COUNT, totalRelayed)
                            .apply();
                    Log.i(TAG, "BLE community relay uploaded " + arr.length() + " victim beacon(s).");
                }
            }
        } catch (Exception e) {
            Log.d(TAG, "BLE relay upload deferred (offline): " + e.getMessage());
        }
    }

    public static String getStatsJson(Context ctx) {
        SharedPreferences sp = ctx.getApplicationContext().getSharedPreferences(PREFS_BLE, Context.MODE_PRIVATE);
        try {
            JSONArray q = new JSONArray(sp.getString(KEY_RELAY_QUEUE, "[]"));
            JSONObject obj = new JSONObject();
            obj.put("enabled", sp.getBoolean(KEY_RELAY_ENABLED, true));
            obj.put("scanPermission", hasScanPermission(ctx));
            obj.put("advertisePermission", hasAdvertisePermission(ctx));
            obj.put("capturedCount", sp.getInt(KEY_CAPTURED_COUNT, 0));
            obj.put("relayedCount", sp.getInt(KEY_RELAYED_COUNT, 0));
            obj.put("queuedCount", q.length());
            obj.put("lastAdvertiseAt", sp.getLong(KEY_LAST_ADV_AT, 0));
            return obj.toString();
        } catch (Exception e) {
            return "{}";
        }
    }
}
