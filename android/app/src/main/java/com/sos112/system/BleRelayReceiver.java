package com.sos112.system;

import android.bluetooth.le.BluetoothLeScanner;
import android.bluetooth.le.ScanRecord;
import android.bluetooth.le.ScanResult;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.util.Log;

import java.util.List;

/**
 * Background PendingIntent BroadcastReceiver triggered by Android BluetoothLeScanner
 * whenever a zero-network Sajag SOS BLE advertisement enters range (~30-100 m).
 */
public class BleRelayReceiver extends BroadcastReceiver {

    private static final String TAG = "SajagBleRelayRx";
    public static final String ACTION_BLE_SCAN_RESULT = "com.sos112.system.ACTION_BLE_SCAN_RESULT";

    @Override
    public void onReceive(Context context, Intent intent) {
        if (context == null || intent == null) return;
        if (!BleRelayManager.isRelayEnabled(context)) return;

        List<ScanResult> results = intent.getParcelableArrayListExtra(BluetoothLeScanner.EXTRA_LIST_SCAN_RESULT);
        if (results == null || results.isEmpty()) return;

        boolean capturedAny = false;
        for (ScanResult sr : results) {
            if (sr == null) continue;
            ScanRecord record = sr.getScanRecord();
            if (record == null) continue;
            byte[] mfgData = record.getManufacturerSpecificData(BleRelayManager.COMPANY_ID);
            if (mfgData == null) continue;
            String sjg1Packet = BleRelayManager.decodeBlePayloadToSjg1(mfgData);
            if (!sjg1Packet.isEmpty()) {
                BleRelayManager.queueCapturedPacket(context, sjg1Packet);
                capturedAny = true;
                Log.d(TAG, "Captured zero-network BLE SOS beacon from nearby device.");
            }
        }

        if (capturedAny) {
            final PendingResult pending = goAsync();
            new Thread(() -> {
                try {
                    BleRelayManager.flushRelayedPacketsSync(context);
                } finally {
                    pending.finish();
                }
            }).start();
        }
    }
}
