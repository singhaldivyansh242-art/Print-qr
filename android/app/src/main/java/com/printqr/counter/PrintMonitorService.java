package com.printqr.counter;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;

import androidx.core.app.NotificationCompat;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.HashSet;
import java.util.Set;

public class PrintMonitorService extends Service {

    public static final String ACTION_STOP = "com.printqr.counter.ACTION_STOP_MONITOR";
    private static final String PREFS = "printqr_counter_prefs";
    private static final String KEY_BG_ALERTS = "bg_alerts_on";
    private static final String KEY_ADMIN_COOKIE = "admin_cookie";
    private static final String JOBS_API_URL = "https://print-qr-tkd2.onrender.com/api/admin/jobs";

    private static final String BG_CHANNEL_ID = "printqr_bg_monitor";
    private static final String JOB_CHANNEL_ID = "printqr_new_jobs";
    private static final int FG_NOTIF_ID = 1001;

    private volatile boolean running = false;
    private Thread pollThread;
    private final Set<String> seenIds = new HashSet<>();
    private boolean seeded = false;
    private int jobNotifCounter = 2000;

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && ACTION_STOP.equals(intent.getAction())) {
            getSharedPreferences(PREFS, MODE_PRIVATE).edit().putBoolean(KEY_BG_ALERTS, false).apply();
            stopSelf();
            return START_NOT_STICKY;
        }

        ensureChannels();
        Notification fgNotif = buildForegroundNotification();
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(FG_NOTIF_ID, fgNotif, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
        } else {
            startForeground(FG_NOTIF_ID, fgNotif);
        }

        if (!running) {
            running = true;
            pollThread = new Thread(this::pollLoop, "PrintQR-BgMonitor");
            pollThread.start();
        }
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        running = false;
        if (pollThread != null) {
            pollThread.interrupt();
        }
        super.onDestroy();
    }

    private void ensureChannels() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
            if (nm == null) return;

            NotificationChannel bgChannel = new NotificationChannel(
                    BG_CHANNEL_ID,
                    "Shop Background Listener",
                    NotificationManager.IMPORTANCE_LOW
            );
            bgChannel.setDescription("Keeps PrintQR listening for incoming customer files");
            bgChannel.setShowBadge(false);
            nm.createNotificationChannel(bgChannel);

            NotificationChannel jobChannel = new NotificationChannel(
                    JOB_CHANNEL_ID,
                    "New Print Requests",
                    NotificationManager.IMPORTANCE_HIGH
            );
            jobChannel.setDescription("Alerts when a customer uploads a file to print");
            jobChannel.enableVibration(true);
            nm.createNotificationChannel(jobChannel);
        }
    }

    private Notification buildForegroundNotification() {
        Intent openIntent = new Intent(this, MainActivity.class);
        openIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        int piFlags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            piFlags |= PendingIntent.FLAG_IMMUTABLE;
        }
        PendingIntent openPending = PendingIntent.getActivity(this, 10, openIntent, piFlags);

        Intent stopIntent = new Intent(this, PrintMonitorService.class);
        stopIntent.setAction(ACTION_STOP);
        PendingIntent stopPending = PendingIntent.getService(this, 11, stopIntent, piFlags);

        return new NotificationCompat.Builder(this, BG_CHANNEL_ID)
                .setSmallIcon(R.drawable.ic_app_logo_fg)
                .setContentTitle("PrintQR Shop Alerts Active")
                .setContentText("Listening for new customer print jobs")
                .setOngoing(true)
                .setPriority(NotificationCompat.PRIORITY_LOW)
                .setContentIntent(openPending)
                .addAction(0, "Stop Alerts", stopPending)
                .build();
    }

    private void pollLoop() {
        while (running) {
            try {
                checkServerJobs();
            } catch (Exception ignored) {
            }
            try {
                Thread.sleep(6000);
            } catch (InterruptedException e) {
                break;
            }
        }
    }

    private void checkServerJobs() throws Exception {
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        String cookie = prefs.getString(KEY_ADMIN_COOKIE, "");
        if (cookie == null || cookie.trim().isEmpty()) {
            return;
        }

        HttpURLConnection conn = (HttpURLConnection) new URL(JOBS_API_URL).openConnection();
        conn.setConnectTimeout(10000);
        conn.setReadTimeout(15000);
        conn.setRequestProperty("Cookie", cookie);
        conn.connect();

        int code = conn.getResponseCode();
        if (code != 200) {
            conn.disconnect();
            return;
        }

        String body;
        try (InputStream is = conn.getInputStream();
             ByteArrayOutputStream bos = new ByteArrayOutputStream()) {
            byte[] buf = new byte[4096];
            int len;
            while ((len = is.read(buf)) != -1) {
                bos.write(buf, 0, len);
            }
            body = new String(bos.toByteArray(), StandardCharsets.UTF_8);
        } finally {
            conn.disconnect();
        }

        JSONObject root = new JSONObject(body);
        JSONArray jobs = root.optJSONArray("jobs");
        if (jobs == null) return;

        if (!seeded) {
            for (int i = 0; i < jobs.length(); i++) {
                JSONObject j = jobs.optJSONObject(i);
                if (j != null) {
                    String id = j.optString("id", "");
                    if (!id.isEmpty()) seenIds.add(id);
                }
            }
            seeded = true;
            return;
        }

        for (int i = 0; i < jobs.length(); i++) {
            JSONObject j = jobs.optJSONObject(i);
            if (j == null) continue;
            String id = j.optString("id", "");
            if (id.isEmpty() || seenIds.contains(id)) continue;
            seenIds.add(id);

            String status = j.optString("status", "");
            if (!"pending".equals(status)) continue;

            String token = j.optString("token", "#");
            String customer = j.optString("customer_name", "Customer");
            String printType = j.optString("print_type", "Print");
            int copies = j.optInt("copies", 1);
            String filename = j.optString("filename", "file");

            postJobNotification(
                    "New Print " + token + " — " + customer,
                    copies + "x " + printType + " • " + filename
            );
        }
    }

    private void postJobNotification(String title, String text) {
        Intent openIntent = new Intent(this, MainActivity.class);
        openIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        int piFlags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            piFlags |= PendingIntent.FLAG_IMMUTABLE;
        }
        PendingIntent openPending = PendingIntent.getActivity(this, 12, openIntent, piFlags);

        NotificationCompat.Builder builder = new NotificationCompat.Builder(this, JOB_CHANNEL_ID)
                .setSmallIcon(R.drawable.ic_app_logo_fg)
                .setContentTitle(title)
                .setContentText(text)
                .setPriority(NotificationCompat.PRIORITY_HIGH)
                .setDefaults(NotificationCompat.DEFAULT_ALL)
                .setAutoCancel(true)
                .setContentIntent(openPending);

        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm != null) {
            nm.notify(++jobNotifCounter, builder.build());
        }
    }
}
