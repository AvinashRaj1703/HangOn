package com.sos112.system;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import android.util.Log;

import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.util.UUID;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/**
 * Stores citizen JWT, device ID, and SOS persistence flags encrypted with
 * a hardware-backed AES-256-GCM key in AndroidKeyStore.
 */
public final class SecureTokenStore {

    private static final String TAG = "SecureTokenStore";
    private static final String KEYSTORE_PROVIDER = "AndroidKeyStore";
    private static final String KEY_ALIAS = "SajagCitizenMasterKey_v1";
    private static final String PREFS_FILE = "SajagSecureStore";
    private static final String TRANSFORMATION = "AES/GCM/NoPadding";
    private static final int GCM_TAG_BITS = 128;

    private static final String KEY_DEVICE_ID = "enc_device_id";
    private static final String KEY_CITIZEN_JWT = "enc_citizen_jwt";
    private static final String KEY_CITIZEN_PROFILE = "enc_citizen_profile";
    private static final String KEY_SOS_ACTIVE = "sos_active";
    private static final String KEY_SOS_DRILL = "sos_drill";
    private static final String KEY_SOS_WS_URL = "enc_sos_ws_url";
    private static final String KEY_SOS_TARGET_ID = "enc_sos_target_id";

    private SecureTokenStore() {}

    private static SecretKey getOrCreateMasterKey() throws Exception {
        KeyStore ks = KeyStore.getInstance(KEYSTORE_PROVIDER);
        ks.load(null);
        if (ks.containsAlias(KEY_ALIAS)) {
            KeyStore.Entry entry = ks.getEntry(KEY_ALIAS, null);
            if (entry instanceof KeyStore.SecretKeyEntry) {
                return ((KeyStore.SecretKeyEntry) entry).getSecretKey();
            }
        }
        KeyGenerator keyGen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE_PROVIDER);
        KeyGenParameterSpec spec = new KeyGenParameterSpec.Builder(
                KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT
        )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build();
        keyGen.init(spec);
        return keyGen.generateKey();
    }

    private static String encrypt(String plaintext) {
        if (plaintext == null) return "";
        try {
            SecretKey key = getOrCreateMasterKey();
            Cipher cipher = Cipher.getInstance(TRANSFORMATION);
            cipher.init(Cipher.ENCRYPT_MODE, key);
            byte[] iv = cipher.getIV();
            byte[] ciphertext = cipher.doFinal(plaintext.getBytes(StandardCharsets.UTF_8));
            return Base64.encodeToString(iv, Base64.NO_WRAP) + ":" + Base64.encodeToString(ciphertext, Base64.NO_WRAP);
        } catch (Exception e) {
            Log.e(TAG, "Keystore encryption error", e);
            return "";
        }
    }

    private static String decrypt(String stored) {
        if (stored == null || stored.isEmpty() || !stored.contains(":")) return "";
        try {
            String[] parts = stored.split(":", 2);
            byte[] iv = Base64.decode(parts[0], Base64.NO_WRAP);
            byte[] ciphertext = Base64.decode(parts[1], Base64.NO_WRAP);
            SecretKey key = getOrCreateMasterKey();
            Cipher cipher = Cipher.getInstance(TRANSFORMATION);
            cipher.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(GCM_TAG_BITS, iv));
            byte[] plain = cipher.doFinal(ciphertext);
            return new String(plain, StandardCharsets.UTF_8);
        } catch (Exception e) {
            Log.w(TAG, "Keystore decryption error", e);
            return "";
        }
    }

    private static SharedPreferences prefs(Context ctx) {
        return ctx.getApplicationContext().getSharedPreferences(PREFS_FILE, Context.MODE_PRIVATE);
    }

    public static synchronized String getOrCreateDeviceId(Context ctx) {
        SharedPreferences sp = prefs(ctx);
        String existing = decrypt(sp.getString(KEY_DEVICE_ID, ""));
        if (!existing.isEmpty()) return existing;
        String generated = "AND-" + UUID.randomUUID().toString();
        sp.edit().putString(KEY_DEVICE_ID, encrypt(generated)).apply();
        return generated;
    }

    public static void saveCitizenJwt(Context ctx, String jwt) {
        prefs(ctx).edit().putString(KEY_CITIZEN_JWT, jwt != null ? encrypt(jwt) : "").apply();
    }

    public static String getCitizenJwt(Context ctx) {
        return decrypt(prefs(ctx).getString(KEY_CITIZEN_JWT, ""));
    }

    public static void saveCitizenProfileJson(Context ctx, String profileJson) {
        prefs(ctx).edit().putString(KEY_CITIZEN_PROFILE, profileJson != null ? encrypt(profileJson) : "").apply();
    }

    public static String getCitizenProfileJson(Context ctx) {
        return decrypt(prefs(ctx).getString(KEY_CITIZEN_PROFILE, ""));
    }

    public static void saveSosState(Context ctx, boolean active, String wsUrl, String targetId, boolean isDrill) {
        prefs(ctx).edit()
                .putBoolean(KEY_SOS_ACTIVE, active)
                .putBoolean(KEY_SOS_DRILL, isDrill)
                .putString(KEY_SOS_WS_URL, wsUrl != null ? encrypt(wsUrl) : "")
                .putString(KEY_SOS_TARGET_ID, targetId != null ? encrypt(targetId) : "")
                .apply();
    }

    public static boolean isSosActive(Context ctx) {
        return prefs(ctx).getBoolean(KEY_SOS_ACTIVE, false);
    }

    public static boolean isDrillMode(Context ctx) {
        return prefs(ctx).getBoolean(KEY_SOS_DRILL, false);
    }

    public static String getSavedWsUrl(Context ctx) {
        return decrypt(prefs(ctx).getString(KEY_SOS_WS_URL, ""));
    }

    public static String getSavedTargetId(Context ctx) {
        return decrypt(prefs(ctx).getString(KEY_SOS_TARGET_ID, ""));
    }

    public static void clearAllCitizenData(Context ctx) {
        prefs(ctx).edit().clear().apply();
    }
}
