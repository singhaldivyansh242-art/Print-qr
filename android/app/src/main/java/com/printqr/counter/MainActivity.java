package com.printqr.counter;

import android.Manifest;
import android.app.Activity;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.ClipData;
import android.content.ContentValues;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Matrix;
import android.graphics.Paint;
import android.graphics.RectF;
import android.graphics.drawable.GradientDrawable;
import android.graphics.pdf.PdfDocument;
import android.media.ExifInterface;
import android.media.MediaScannerConnection;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.CancellationSignal;
import android.os.Environment;
import android.os.ParcelFileDescriptor;
import android.print.PageRange;
import android.print.PrintAttributes;
import android.print.PrintDocumentAdapter;
import android.print.PrintDocumentInfo;
import android.print.PrintManager;
import android.provider.MediaStore;
import android.util.Base64;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.TextView;
import android.widget.Toast;

import androidx.activity.result.ActivityResultLauncher;
import androidx.activity.result.contract.ActivityResultContracts;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.app.ActivityCompat;
import androidx.core.app.NotificationCompat;
import androidx.core.content.ContextCompat;
import androidx.core.content.FileProvider;
import androidx.print.PrintHelper;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

public class MainActivity extends AppCompatActivity {

    private static final String DEFAULT_ADMIN_URL = "https://print-qr-tkd2.onrender.com/admin";
    private static final String PASSPORT_LOCAL_URL = "https://appassets.androidplatform.net/assets/index.html";

    private static final String PREFS = "printqr_counter_prefs";
    private static final String NOTIF_CHANNEL_ID = "printqr_new_jobs";
    private static final String KEY_RAW_CAM_PATH = "raw_cam_path";
    private static final String KEY_PENDING_CAM_TS = "pending_cam_ts";
    private static final String KEY_BG_ALERTS = "bg_alerts_on";
    private static final String KEY_KEEP_AWAKE = "keep_awake_on";
    private static final String KEY_ADMIN_COOKIE = "admin_cookie";

    private int notifCounter = 100;
    private WebView webView;
    private TextView cornerRefreshBtn;
    private ValueCallback<Uri[]> filePathCallback;
    private boolean pageReady = false;
    private boolean showingErrorPage = false;
    private String lastFailedUrl = DEFAULT_ADMIN_URL;

    private final ActivityResultLauncher<Intent> filePickerLauncher =
            registerForActivityResult(new ActivityResultContracts.StartActivityForResult(), result -> {
                if (filePathCallback == null) return;
                Uri[] results = null;
                if (result.getResultCode() == Activity.RESULT_OK && result.getData() != null) {
                    Uri dataUri = result.getData().getData();
                    if (dataUri != null) {
                        results = new Uri[]{dataUri};
                    }
                }
                filePathCallback.onReceiveValue(results);
                filePathCallback = null;
            });

    private final ActivityResultLauncher<Intent> nativeCameraLauncher =
            registerForActivityResult(new ActivityResultContracts.StartActivityForResult(), result -> {
                if (result.getResultCode() != Activity.RESULT_OK) return;
                final Intent data = result.getData();
                final SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
                final String rawPath = prefs.getString(KEY_RAW_CAM_PATH, null);

                new Thread(() -> {
                    try {
                        Bitmap bmp = null;
                        if (rawPath != null) {
                            File file = new File(rawPath);
                            if (file.exists() && file.length() > 0) {
                                bmp = decodeAndFixOrientation(rawPath, 1280);
                            }
                        }
                        if (bmp == null && data != null && data.getData() != null) {
                            try (InputStream is = getContentResolver().openInputStream(data.getData())) {
                                if (is != null) bmp = BitmapFactory.decodeStream(is);
                            }
                        }
                        if (bmp == null && data != null && data.getExtras() != null) {
                            Object extra = data.getExtras().get("data");
                            if (extra instanceof Bitmap) bmp = (Bitmap) extra;
                        }
                        if (bmp == null) {
                            runOnUiThread(() -> Toast.makeText(MainActivity.this, "Camera returned empty photo.", Toast.LENGTH_LONG).show());
                            return;
                        }

                        File readyFile = new File(getCacheDir(), "last_camera_photo.jpg");
                        try (FileOutputStream fos = new FileOutputStream(readyFile)) {
                            bmp.compress(Bitmap.CompressFormat.JPEG, 92, fos);
                        }
                        bmp.recycle();

                        long ts = System.currentTimeMillis();
                        prefs.edit().putLong(KEY_PENDING_CAM_TS, ts).apply();
                        runOnUiThread(this::deliverPendingCameraPhoto);
                    } catch (Exception e) {
                        runOnUiThread(() -> Toast.makeText(MainActivity.this, "Camera load failed: " + e.getMessage(), Toast.LENGTH_LONG).show());
                    }
                }).start();
            });

    private int dp(int value) {
        return Math.round(TypedValue.applyDimension(
                TypedValue.COMPLEX_UNIT_DIP, value, getResources().getDisplayMetrics()
        ));
    }

    private void deliverPendingCameraPhoto() {
        if (!pageReady || webView == null) return;
        String currentUrl = webView.getUrl();
        if (currentUrl == null || !currentUrl.startsWith("https://appassets.androidplatform.net/")) return;

        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        long ts = prefs.getLong(KEY_PENDING_CAM_TS, 0L);
        if (ts > 0L) {
            prefs.edit().remove(KEY_PENDING_CAM_TS).apply();
            String url = "https://appassets.androidplatform.net/camera/photo.jpg?t=" + ts;
            webView.evaluateJavascript("if (window.onNativeCameraPhoto) window.onNativeCameraPhoto('" + url + "');", null);
        }
    }

    private Bitmap decodeAndFixOrientation(String path, int maxDim) {
        BitmapFactory.Options bounds = new BitmapFactory.Options();
        bounds.inJustDecodeBounds = true;
        BitmapFactory.decodeFile(path, bounds);

        int inSampleSize = 1;
        int longest = Math.max(bounds.outWidth, bounds.outHeight);
        while (longest / inSampleSize > maxDim * 2) {
            inSampleSize *= 2;
        }

        BitmapFactory.Options opts = new BitmapFactory.Options();
        opts.inSampleSize = inSampleSize;
        Bitmap bmp = BitmapFactory.decodeFile(path, opts);
        if (bmp == null) return null;

        int rotation = 0;
        try {
            ExifInterface exif = new ExifInterface(path);
            int orientation = exif.getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL);
            if (orientation == ExifInterface.ORIENTATION_ROTATE_90) rotation = 90;
            else if (orientation == ExifInterface.ORIENTATION_ROTATE_180) rotation = 180;
            else if (orientation == ExifInterface.ORIENTATION_ROTATE_270) rotation = 270;
        } catch (Exception ignored) {
        }

        int w = bmp.getWidth();
        int h = bmp.getHeight();
        float scale = 1.0f;
        if (Math.max(w, h) > maxDim) {
            scale = (float) maxDim / Math.max(w, h);
        }

        if (rotation != 0 || scale < 1.0f) {
            Matrix matrix = new Matrix();
            if (scale < 1.0f) matrix.postScale(scale, scale);
            if (rotation != 0) matrix.postRotate(rotation);
            Bitmap transformed = Bitmap.createBitmap(bmp, 0, 0, w, h, matrix, true);
            if (transformed != bmp) bmp.recycle();
            return transformed;
        }
        return bmp;
    }

    private byte[] downloadBytesWithCookies(String fileUrl) throws Exception {
        URL url = new URL(fileUrl);
        HttpURLConnection conn = (HttpURLConnection) url.openConnection();
        conn.setConnectTimeout(15000);
        conn.setReadTimeout(30000);
        String cookies = CookieManager.getInstance().getCookie(fileUrl);
        if (cookies != null) {
            conn.setRequestProperty("Cookie", cookies);
        }
        conn.connect();
        int code = conn.getResponseCode();
        if (code < 200 || code >= 300) {
            throw new Exception("Server returned HTTP " + code);
        }
        try (InputStream is = conn.getInputStream();
             ByteArrayOutputStream bos = new ByteArrayOutputStream()) {
            byte[] buf = new byte[8192];
            int len;
            while ((len = is.read(buf)) != -1) {
                bos.write(buf, 0, len);
            }
            return bos.toByteArray();
        } finally {
            conn.disconnect();
        }
    }

    private void saveBytesToDownloads(byte[] bytes, String fileName, String mimeType) throws Exception {
        String safeName = (fileName == null || fileName.trim().isEmpty()) ? ("printqr_" + System.currentTimeMillis()) : fileName.replaceAll("[\\\\/:*?\"<>|]", "_");
        String safeMime = (mimeType == null || mimeType.trim().isEmpty()) ? "application/octet-stream" : mimeType;

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            ContentValues values = new ContentValues();
            values.put(MediaStore.Downloads.DISPLAY_NAME, safeName);
            values.put(MediaStore.Downloads.MIME_TYPE, safeMime);
            values.put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/PrintQR");

            Uri uri = getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values);
            if (uri == null) throw new Exception("Could not create Downloads entry");
            try (OutputStream out = getContentResolver().openOutputStream(uri)) {
                if (out == null) throw new Exception("Could not open Downloads output stream");
                out.write(bytes);
            }
        } else {
            File dir = new File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), "PrintQR");
            if (!dir.exists()) dir.mkdirs();
            File outFile = new File(dir, safeName);
            try (FileOutputStream fos = new FileOutputStream(outFile)) {
                fos.write(bytes);
            }
            MediaScannerConnection.scanFile(this, new String[]{outFile.getAbsolutePath()}, new String[]{safeMime}, null);
        }
        runOnUiThread(() -> Toast.makeText(MainActivity.this, "Saved to Downloads/PrintQR/" + safeName, Toast.LENGTH_LONG).show());
    }

    private byte[] buildIdCopyPdfBytes(Bitmap frontBmp, Bitmap backBmp) throws Exception {
        PdfDocument doc = new PdfDocument();
        PdfDocument.PageInfo pageInfo = new PdfDocument.PageInfo.Builder(595, 842, 1).create();
        PdfDocument.Page page = doc.startPage(pageInfo);
        Canvas canvas = page.getCanvas();
        canvas.drawColor(Color.WHITE);

        Paint borderPaint = new Paint();
        borderPaint.setColor(Color.LTGRAY);
        borderPaint.setStyle(Paint.Style.STROKE);
        borderPaint.setStrokeWidth(1f);

        float targetW = 260f;
        float frontH = targetW * ((float) frontBmp.getHeight() / Math.max(1, frontBmp.getWidth()));
        float backH = targetW * ((float) backBmp.getHeight() / Math.max(1, backBmp.getWidth()));
        frontH = Math.min(frontH, 320f);
        backH = Math.min(backH, 320f);

        float left = (595f - targetW) / 2f;
        float top1 = 90f;
        RectF r1 = new RectF(left, top1, left + targetW, top1 + frontH);
        canvas.drawBitmap(frontBmp, null, r1, null);
        canvas.drawRect(r1, borderPaint);

        float top2 = top1 + frontH + 45f;
        RectF r2 = new RectF(left, top2, left + targetW, top2 + backH);
        canvas.drawBitmap(backBmp, null, r2, null);
        canvas.drawRect(r2, borderPaint);

        doc.finishPage(page);
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        doc.writeTo(bos);
        doc.close();
        return bos.toByteArray();
    }

    private byte[] buildSingleImagePdfBytes(Bitmap bmp) throws Exception {
        PdfDocument doc = new PdfDocument();
        PdfDocument.PageInfo pageInfo = new PdfDocument.PageInfo.Builder(595, 842, 1).create();
        PdfDocument.Page page = doc.startPage(pageInfo);
        Canvas canvas = page.getCanvas();
        canvas.drawColor(Color.WHITE);

        float margin = 24f;
        float maxW = 595f - margin * 2f;
        float maxH = 842f - margin * 2f;
        float scale = Math.min(maxW / Math.max(1, bmp.getWidth()), maxH / Math.max(1, bmp.getHeight()));
        float drawW = bmp.getWidth() * scale;
        float drawH = bmp.getHeight() * scale;
        float left = (595f - drawW) / 2f;
        float top = (842f - drawH) / 2f;

        canvas.drawBitmap(bmp, null, new RectF(left, top, left + drawW, top + drawH), null);
        doc.finishPage(page);
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        doc.writeTo(bos);
        doc.close();
        return bos.toByteArray();
    }

    private void printPdfFile(File pdfFile, String jobName, boolean isColor) {
        PrintManager printManager = (PrintManager) getSystemService(Context.PRINT_SERVICE);
        if (printManager == null) {
            Toast.makeText(this, "Print service unavailable.", Toast.LENGTH_LONG).show();
            return;
        }
        PrintDocumentAdapter adapter = new PrintDocumentAdapter() {
            @Override
            public void onLayout(PrintAttributes oldAttributes, PrintAttributes newAttributes,
                                 CancellationSignal cancellationSignal,
                                 LayoutResultCallback callback, Bundle extras) {
                if (cancellationSignal.isCanceled()) {
                    callback.onLayoutCancelled();
                    return;
                }
                PrintDocumentInfo info = new PrintDocumentInfo.Builder(jobName)
                        .setContentType(PrintDocumentInfo.CONTENT_TYPE_DOCUMENT)
                        .build();
                callback.onLayoutFinished(info, true);
            }

            @Override
            public void onWrite(PageRange[] pages, ParcelFileDescriptor destination,
                                CancellationSignal cancellationSignal,
                                WriteResultCallback callback) {
                try (InputStream in = new FileInputStream(pdfFile);
                     OutputStream out = new FileOutputStream(destination.getFileDescriptor())) {
                    byte[] buf = new byte[8192];
                    int len;
                    while ((len = in.read(buf)) != -1) {
                        if (cancellationSignal.isCanceled()) {
                            callback.onWriteCancelled();
                            return;
                        }
                        out.write(buf, 0, len);
                    }
                    callback.onWriteFinished(new PageRange[]{PageRange.ALL_PAGES});
                } catch (Exception e) {
                    callback.onWriteFailed(e.getMessage());
                }
            }
        };
        PrintAttributes attrs = new PrintAttributes.Builder()
                .setColorMode(isColor ? PrintAttributes.COLOR_MODE_COLOR : PrintAttributes.COLOR_MODE_MONOCHROME)
                .build();
        printManager.print(jobName, adapter, attrs);
    }

    private void printBitmapNative(Bitmap bitmap, String jobName, boolean isColor) {
        PrintHelper printHelper = new PrintHelper(this);
        printHelper.setScaleMode(PrintHelper.SCALE_MODE_FIT);
        printHelper.setColorMode(isColor ? PrintHelper.COLOR_MODE_COLOR : PrintHelper.COLOR_MODE_MONOCHROME);
        printHelper.printBitmap(jobName, bitmap);
    }

    private void setupNotifications() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel channel = new NotificationChannel(
                    NOTIF_CHANNEL_ID,
                    "New Print Requests",
                    NotificationManager.IMPORTANCE_HIGH
            );
            channel.setDescription("Alerts when a customer uploads a file to print");
            channel.enableVibration(true);
            NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
            if (nm != null) {
                nm.createNotificationChannel(channel);
            }
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                    != PackageManager.PERMISSION_GRANTED) {
                ActivityCompat.requestPermissions(this, new String[]{Manifest.permission.POST_NOTIFICATIONS}, 101);
            }
        }
    }

    private void applyKeepAwake(boolean awake) {
        runOnUiThread(() -> {
            if (awake) {
                getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
            } else {
                getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
            }
        });
    }

    private void syncAdminCookie(String url) {
        if (url != null && url.startsWith("https://print-qr-tkd2.onrender.com/admin") && !url.contains("/login")) {
            String cookies = CookieManager.getInstance().getCookie(url);
            if (cookies != null && !cookies.trim().isEmpty()) {
                getSharedPreferences(PREFS, MODE_PRIVATE)
                        .edit()
                        .putString(KEY_ADMIN_COOKIE, cookies)
                        .apply();
            }
        }
    }

    private String buildReconnectHtml(String targetUrl) {
        return "<!DOCTYPE html><html><head><meta charset='UTF-8'>"
                + "<meta name='viewport' content='width=device-width,initial-scale=1.0'>"
                + "<style>"
                + "*{box-sizing:border-box;margin:0;padding:0;font-family:-apple-system,BlinkMacSystemFont,sans-serif}"
                + "body{background:#0f172a;color:#f8fafc;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px}"
                + ".card{width:100%;max-width:360px;background:#1e293b;border:1px solid #334155;border-radius:20px;padding:28px 20px;text-align:center}"
                + ".icon{font-size:2.6rem;margin-bottom:10px}"
                + "h2{font-size:1.2rem;margin-bottom:8px;color:#fff}"
                + "p{font-size:0.86rem;color:#94a3b8;line-height:1.5;margin-bottom:18px}"
                + "button{width:100%;padding:14px;border:none;border-radius:12px;background:linear-gradient(135deg,#0ea5e9,#2563eb);color:#fff;font-size:0.98rem;font-weight:800;cursor:pointer}"
                + ".sub{margin-top:12px;font-size:0.78rem;color:#64748b}"
                + "</style></head><body><div class='card'>"
                + "<div class='icon'>📡</div>"
                + "<h2>Reconnecting to Counter...</h2>"
                + "<p>Server is waking up or Wi-Fi briefly dropped. Tap below or wait a few seconds.</p>"
                + "<button onclick='retryNow()'>🔄 Retry Now</button>"
                + "<div class='sub' id='cnt'>Auto-retrying in 5s...</div>"
                + "</div><script>"
                + "function retryNow(){if(window.AndroidBridge&&window.AndroidBridge.retryConnection){window.AndroidBridge.retryConnection();}else{location.reload();}}"
                + "let s=5;setInterval(()=>{s--;if(s<=0){retryNow();}else{document.getElementById('cnt').textContent='Auto-retrying in '+s+'s...';}},1000);"
                + "</script></body></html>";
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setupNotifications();

        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        applyKeepAwake(prefs.getBoolean(KEY_KEEP_AWAKE, false));

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.parseColor("#0F172A"));

        webView = new WebView(this);
        root.addView(webView, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
        ));

        // Little floating corner refresh button (bottom-right)
        cornerRefreshBtn = new TextView(this);
        cornerRefreshBtn.setText("🔄");
        cornerRefreshBtn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 18);
        cornerRefreshBtn.setGravity(Gravity.CENTER);
        cornerRefreshBtn.setContentDescription("Refresh Queue");
        GradientDrawable bg = new GradientDrawable();
        bg.setShape(GradientDrawable.OVAL);
        bg.setColor(Color.parseColor("#DD1E293B"));
        bg.setStroke(dp(1), Color.parseColor("#38BDF8"));
        cornerRefreshBtn.setBackground(bg);
        cornerRefreshBtn.setElevation(dp(6));

        FrameLayout.LayoutParams fabLp = new FrameLayout.LayoutParams(dp(44), dp(44));
        fabLp.gravity = Gravity.BOTTOM | Gravity.END;
        fabLp.setMargins(0, 0, dp(14), dp(18));
        root.addView(cornerRefreshBtn, fabLp);

        cornerRefreshBtn.setOnClickListener(v -> {
            cornerRefreshBtn.animate().rotationBy(360f).setDuration(380).start();
            if (showingErrorPage) {
                showingErrorPage = false;
                webView.loadUrl(lastFailedUrl != null ? lastFailedUrl : DEFAULT_ADMIN_URL);
            } else {
                webView.reload();
            }
            Toast.makeText(MainActivity.this, "Refreshing...", Toast.LENGTH_SHORT).show();
        });

        setContentView(root);

        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(webView, true);

        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(true);
        settings.setMediaPlaybackRequiresUserGesture(false);

        webView.addJavascriptInterface(new AndroidBridge(), "AndroidBridge");

        // Working in-app downloads (Downloads/PrintQR/)
        webView.setDownloadListener((url, userAgent, contentDisposition, mimetype, contentLength) -> {
            String guessed = URLUtil.guessFileName(url, contentDisposition, mimetype);
            Toast.makeText(MainActivity.this, "Downloading " + guessed + "...", Toast.LENGTH_SHORT).show();
            new Thread(() -> {
                try {
                    byte[] data = downloadBytesWithCookies(url);
                    saveBytesToDownloads(data, guessed, mimetype);
                } catch (Exception e) {
                    runOnUiThread(() -> Toast.makeText(MainActivity.this, "Download failed: " + e.getMessage(), Toast.LENGTH_LONG).show());
                }
            }).start();
        });

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public void onPageFinished(WebView view, String url) {
                super.onPageFinished(view, url);
                pageReady = true;
                if (url != null && url.startsWith("http")) {
                    showingErrorPage = false;
                    syncAdminCookie(url);
                }
                if (cornerRefreshBtn != null) {
                    boolean isPassport = url != null && url.startsWith("https://appassets.androidplatform.net/");
                    cornerRefreshBtn.setVisibility(isPassport ? View.GONE : View.VISIBLE);
                }
                deliverPendingCameraPhoto();
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                super.onReceivedError(view, request, error);
                if (request != null && request.isForMainFrame()) {
                    String failing = request.getUrl() != null ? request.getUrl().toString() : DEFAULT_ADMIN_URL;
                    if (failing.startsWith("http")) {
                        lastFailedUrl = failing;
                    }
                    showingErrorPage = true;
                    view.loadDataWithBaseURL(null, buildReconnectHtml(lastFailedUrl), "text/html", "UTF-8", null);
                }
            }

            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                if ("appassets.androidplatform.net".equals(uri.getHost())) {
                    String path = uri.getPath();
                    if ("/camera/photo.jpg".equals(path)) {
                        try {
                            File readyFile = new File(getCacheDir(), "last_camera_photo.jpg");
                            if (readyFile.exists()) {
                                WebResourceResponse resp = new WebResourceResponse("image/jpeg", "UTF-8", new FileInputStream(readyFile));
                                Map<String, String> headers = new HashMap<>();
                                headers.put("Access-Control-Allow-Origin", "*");
                                headers.put("Cache-Control", "no-store");
                                resp.setResponseHeaders(headers);
                                return resp;
                            }
                        } catch (Exception ignored) {
                        }
                    }
                    if (path != null && path.startsWith("/assets/")) {
                        String assetPath = path.substring("/assets/".length());
                        try {
                            InputStream is = getAssets().open(assetPath);
                            String mime = guessMime(assetPath);
                            WebResourceResponse resp = new WebResourceResponse(mime, "UTF-8", is);
                            Map<String, String> headers = new HashMap<>();
                            headers.put("Access-Control-Allow-Origin", "*");
                            resp.setResponseHeaders(headers);
                            return resp;
                        } catch (Exception e) {
                            return super.shouldInterceptRequest(view, request);
                        }
                    }
                }
                return super.shouldInterceptRequest(view, request);
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView webView, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (filePathCallback != null) filePathCallback.onReceiveValue(null);
                filePathCallback = callback;
                Intent intent = new Intent(Intent.ACTION_GET_CONTENT);
                intent.addCategory(Intent.CATEGORY_OPENABLE);
                intent.setType("*/*");
                filePickerLauncher.launch(Intent.createChooser(intent, "Select File"));
                return true;
            }
        });

        if (prefs.getBoolean(KEY_BG_ALERTS, false)) {
            Intent svc = new Intent(this, PrintMonitorService.class);
            ContextCompat.startForegroundService(this, svc);
        }

        webView.loadUrl(DEFAULT_ADMIN_URL);
    }

    private String guessMime(String name) {
        String lower = name.toLowerCase();
        if (lower.endsWith(".html")) return "text/html";
        if (lower.endsWith(".js") || lower.endsWith(".mjs")) return "application/javascript";
        if (lower.endsWith(".wasm")) return "application/wasm";
        if (lower.endsWith(".css")) return "text/css";
        if (lower.endsWith(".onnx")) return "application/octet-stream";
        if (lower.endsWith(".png")) return "image/png";
        if (lower.endsWith(".jpg") || lower.endsWith(".jpeg")) return "image/jpeg";
        return "application/octet-stream";
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.getUrl() != null && webView.getUrl().startsWith("https://appassets.androidplatform.net/")) {
            webView.loadUrl(DEFAULT_ADMIN_URL);
            return;
        }
        if (webView != null && webView.canGoBack() && !showingErrorPage) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    public class AndroidBridge {

        @JavascriptInterface
        public void retryConnection() {
            runOnUiThread(() -> {
                showingErrorPage = false;
                webView.loadUrl(lastFailedUrl != null ? lastFailedUrl : DEFAULT_ADMIN_URL);
            });
        }

        @JavascriptInterface
        public boolean isBgAlertsOn() {
            return getSharedPreferences(PREFS, MODE_PRIVATE).getBoolean(KEY_BG_ALERTS, false);
        }

        @JavascriptInterface
        public boolean toggleBgAlerts() {
            SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
            boolean next = !prefs.getBoolean(KEY_BG_ALERTS, false);
            prefs.edit().putBoolean(KEY_BG_ALERTS, next).apply();
            syncAdminCookie(DEFAULT_ADMIN_URL);
            runOnUiThread(() -> {
                Intent svc = new Intent(MainActivity.this, PrintMonitorService.class);
                if (next) {
                    ContextCompat.startForegroundService(MainActivity.this, svc);
                } else {
                    stopService(svc);
                }
            });
            return next;
        }

        @JavascriptInterface
        public boolean isKeepAwake() {
            return getSharedPreferences(PREFS, MODE_PRIVATE).getBoolean(KEY_KEEP_AWAKE, false);
        }

        @JavascriptInterface
        public boolean toggleKeepAwake() {
            SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
            boolean next = !prefs.getBoolean(KEY_KEEP_AWAKE, false);
            prefs.edit().putBoolean(KEY_KEEP_AWAKE, next).apply();
            applyKeepAwake(next);
            return next;
        }

        @JavascriptInterface
        public void showNotification(String title, String message) {
            runOnUiThread(() -> {
                try {
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
                            ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.POST_NOTIFICATIONS)
                                    != PackageManager.PERMISSION_GRANTED) {
                        return;
                    }
                    Intent intent = new Intent(MainActivity.this, MainActivity.class);
                    intent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
                    int piFlags = PendingIntent.FLAG_UPDATE_CURRENT;
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                        piFlags |= PendingIntent.FLAG_IMMUTABLE;
                    }
                    PendingIntent pendingIntent = PendingIntent.getActivity(MainActivity.this, 0, intent, piFlags);

                    NotificationCompat.Builder builder = new NotificationCompat.Builder(MainActivity.this, NOTIF_CHANNEL_ID)
                            .setSmallIcon(R.drawable.ic_app_logo_fg)
                            .setContentTitle(title != null && !title.isEmpty() ? title : "New Print Request")
                            .setContentText(message != null ? message : "A customer uploaded a file to print.")
                            .setPriority(NotificationCompat.PRIORITY_HIGH)
                            .setDefaults(NotificationCompat.DEFAULT_ALL)
                            .setAutoCancel(true)
                            .setContentIntent(pendingIntent);

                    NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
                    if (nm != null) {
                        nm.notify(++notifCounter, builder.build());
                    }
                } catch (Exception ignored) {
                }
            });
        }

        @JavascriptInterface
        public void printCurrentPage(String jobName) {
            runOnUiThread(() -> {
                try {
                    PrintManager printManager = (PrintManager) getSystemService(Context.PRINT_SERVICE);
                    if (printManager == null) {
                        Toast.makeText(MainActivity.this, "Print service unavailable.", Toast.LENGTH_LONG).show();
                        return;
                    }
                    String name = (jobName != null && !jobName.trim().isEmpty()) ? jobName : "PrintQR_Page";
                    PrintDocumentAdapter adapter = webView.createPrintDocumentAdapter(name);
                    printManager.print(name, adapter, new PrintAttributes.Builder().build());
                } catch (Exception e) {
                    Toast.makeText(MainActivity.this, "Page print failed: " + e.getMessage(), Toast.LENGTH_LONG).show();
                }
            });
        }

        @JavascriptInterface
        public void openCounterQueue() {
            runOnUiThread(() -> {
                pageReady = false;
                webView.loadUrl(DEFAULT_ADMIN_URL);
            });
        }

        @JavascriptInterface
        public void saveJobAsPdf(String fileUrl, String backUrl, String filename, String mime, boolean hasBack) {
            new Thread(() -> {
                try {
                    String baseName = (filename != null && !filename.trim().isEmpty()) ? filename.trim() : ("PrintQR_" + System.currentTimeMillis());
                    int dot = baseName.lastIndexOf('.');
                    String stem = (dot > 0) ? baseName.substring(0, dot) : baseName;

                    if (hasBack && backUrl != null && !backUrl.isEmpty()) {
                        byte[] frontBytes = downloadBytesWithCookies(fileUrl);
                        byte[] backBytes = downloadBytesWithCookies(backUrl);
                        Bitmap frontBmp = BitmapFactory.decodeByteArray(frontBytes, 0, frontBytes.length);
                        Bitmap backBmp = BitmapFactory.decodeByteArray(backBytes, 0, backBytes.length);
                        if (frontBmp == null || backBmp == null) throw new Exception("Could not decode ID images.");
                        byte[] pdfBytes = buildIdCopyPdfBytes(frontBmp, backBmp);
                        frontBmp.recycle();
                        backBmp.recycle();
                        saveBytesToDownloads(pdfBytes, stem + ".pdf", "application/pdf");
                        return;
                    }

                    byte[] data = downloadBytesWithCookies(fileUrl);
                    String lowerName = baseName.toLowerCase();
                    String lowerMime = mime != null ? mime.toLowerCase() : "";
                    boolean isPdf = lowerName.endsWith(".pdf") || lowerMime.contains("pdf");
                    boolean isImage = lowerMime.startsWith("image/") || lowerName.endsWith(".jpg")
                            || lowerName.endsWith(".jpeg") || lowerName.endsWith(".png") || lowerName.endsWith(".webp");

                    if (isPdf) {
                        saveBytesToDownloads(data, stem + ".pdf", "application/pdf");
                    } else if (isImage) {
                        Bitmap bmp = BitmapFactory.decodeByteArray(data, 0, data.length);
                        if (bmp == null) throw new Exception("Could not decode image.");
                        byte[] pdfBytes = buildSingleImagePdfBytes(bmp);
                        bmp.recycle();
                        saveBytesToDownloads(pdfBytes, stem + ".pdf", "application/pdf");
                    } else {
                        saveBytesToDownloads(data, baseName, mime);
                    }
                } catch (Exception e) {
                    runOnUiThread(() -> Toast.makeText(MainActivity.this, "Save PDF failed: " + e.getMessage(), Toast.LENGTH_LONG).show());
                }
            }).start();
        }

        @JavascriptInterface
        public void printFile(String fileUrl, String filename, String mime) {
            printFile(fileUrl, filename, mime, true);
        }

        @JavascriptInterface
        public void printFile(String fileUrl, String filename, String mime, boolean isColor) {
            new Thread(() -> {
                try {
                    byte[] data = downloadBytesWithCookies(fileUrl);
                    String lowerName = filename != null ? filename.toLowerCase() : "";
                    String lowerMime = mime != null ? mime.toLowerCase() : "";
                    boolean isPdf = lowerName.endsWith(".pdf") || lowerMime.contains("pdf");
                    boolean isImage = lowerMime.startsWith("image/") || lowerName.endsWith(".jpg")
                            || lowerName.endsWith(".jpeg") || lowerName.endsWith(".png") || lowerName.endsWith(".webp");

                    if (isPdf) {
                        File pdfFile = new File(getCacheDir(), "print_job.pdf");
                        try (FileOutputStream fos = new FileOutputStream(pdfFile)) {
                            fos.write(data);
                        }
                        runOnUiThread(() -> printPdfFile(pdfFile, filename != null ? filename : "Document.pdf", isColor));
                    } else if (isImage) {
                        Bitmap bmp = BitmapFactory.decodeByteArray(data, 0, data.length);
                        if (bmp == null) throw new Exception("Could not decode image.");
                        runOnUiThread(() -> printBitmapNative(bmp, filename != null ? filename : "Photo", isColor));
                    } else {
                        File shareDir = new File(getCacheDir(), "shared");
                        if (!shareDir.exists()) shareDir.mkdirs();
                        File outFile = new File(shareDir, filename != null ? filename : "document");
                        try (FileOutputStream fos = new FileOutputStream(outFile)) {
                            fos.write(data);
                        }
                        Uri uri = FileProvider.getUriForFile(MainActivity.this, getPackageName() + ".fileprovider", outFile);
                        Intent shareIntent = new Intent(Intent.ACTION_SEND);
                        shareIntent.setType(mime != null && !mime.isEmpty() ? mime : "*/*");
                        shareIntent.putExtra(Intent.EXTRA_STREAM, uri);
                        shareIntent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
                        runOnUiThread(() -> startActivity(Intent.createChooser(shareIntent, "Open / Print with...")));
                    }
                } catch (Exception e) {
                    runOnUiThread(() -> Toast.makeText(MainActivity.this, "Print failed: " + e.getMessage(), Toast.LENGTH_LONG).show());
                }
            }).start();
        }

        @JavascriptInterface
        public void printIdCopy(String frontUrl, String backUrl, String jobName) {
            printIdCopy(frontUrl, backUrl, jobName, false);
        }

        @JavascriptInterface
        public void printIdCopy(String frontUrl, String backUrl, String jobName, boolean isColor) {
            new Thread(() -> {
                try {
                    byte[] frontBytes = downloadBytesWithCookies(frontUrl);
                    byte[] backBytes = downloadBytesWithCookies(backUrl);

                    Bitmap frontBmp = BitmapFactory.decodeByteArray(frontBytes, 0, frontBytes.length);
                    Bitmap backBmp = BitmapFactory.decodeByteArray(backBytes, 0, backBytes.length);
                    if (frontBmp == null || backBmp == null) {
                        throw new Exception("Could not decode front or back ID image.");
                    }

                    byte[] pdfBytes = buildIdCopyPdfBytes(frontBmp, backBmp);
                    frontBmp.recycle();
                    backBmp.recycle();

                    File pdfFile = new File(getCacheDir(), "id_copy_print.pdf");
                    try (FileOutputStream fos = new FileOutputStream(pdfFile)) {
                        fos.write(pdfBytes);
                    }

                    runOnUiThread(() -> printPdfFile(pdfFile, jobName != null ? jobName : "ID_Copy.pdf", isColor));
                } catch (Exception e) {
                    runOnUiThread(() -> Toast.makeText(MainActivity.this, "ID Print failed: " + e.getMessage(), Toast.LENGTH_LONG).show());
                }
            }).start();
        }

        @JavascriptInterface
        public void printDataUrl(String dataUrl, String jobName) {
            new Thread(() -> {
                try {
                    String base64 = dataUrl.contains(",") ? dataUrl.split(",", 2)[1] : dataUrl;
                    byte[] bytes = Base64.decode(base64, Base64.DEFAULT);
                    Bitmap bmp = BitmapFactory.decodeByteArray(bytes, 0, bytes.length);
                    if (bmp == null) throw new Exception("Could not decode passport sheet.");
                    runOnUiThread(() -> printBitmapNative(bmp, jobName != null ? jobName : "Passport_4x6", true));
                } catch (Exception e) {
                    runOnUiThread(() -> Toast.makeText(MainActivity.this, "Print failed: " + e.getMessage(), Toast.LENGTH_LONG).show());
                }
            }).start();
        }

        @JavascriptInterface
        public void openPassportStudio(String fileUrl, String filename) {
            if (fileUrl == null || fileUrl.trim().isEmpty()) {
                runOnUiThread(() -> {
                    pageReady = false;
                    webView.loadUrl(PASSPORT_LOCAL_URL);
                });
                return;
            }
            new Thread(() -> {
                try {
                    byte[] data = downloadBytesWithCookies(fileUrl);
                    File rawFile = new File(getCacheDir(), "remote_passport_raw.jpg");
                    try (FileOutputStream fos = new FileOutputStream(rawFile)) {
                        fos.write(data);
                    }
                    Bitmap bmp = decodeAndFixOrientation(rawFile.getAbsolutePath(), 1280);
                    if (bmp == null) throw new Exception("Could not decode customer photo.");

                    File readyFile = new File(getCacheDir(), "last_camera_photo.jpg");
                    try (FileOutputStream fos = new FileOutputStream(readyFile)) {
                        bmp.compress(Bitmap.CompressFormat.JPEG, 92, fos);
                    }
                    bmp.recycle();

                    long ts = System.currentTimeMillis();
                    getSharedPreferences(PREFS, MODE_PRIVATE)
                            .edit()
                            .putLong(KEY_PENDING_CAM_TS, ts)
                            .apply();

                    runOnUiThread(() -> {
                        pageReady = false;
                        webView.loadUrl(PASSPORT_LOCAL_URL);
                    });
                } catch (Exception e) {
                    runOnUiThread(() -> Toast.makeText(MainActivity.this, "Could not load photo into Passport Studio: " + e.getMessage(), Toast.LENGTH_LONG).show());
                }
            }).start();
        }

        @JavascriptInterface
        public String consumePendingCameraUrl() {
            SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
            long ts = prefs.getLong(KEY_PENDING_CAM_TS, 0L);
            if (ts > 0L) {
                prefs.edit().remove(KEY_PENDING_CAM_TS).apply();
                return "https://appassets.androidplatform.net/camera/photo.jpg?t=" + ts;
            }
            return "";
        }

        @JavascriptInterface
        public void openCamera() {
            runOnUiThread(() -> {
                try {
                    File camDir = new File(getCacheDir(), "shared");
                    if (!camDir.exists()) camDir.mkdirs();
                    File photoFile = new File(camDir, "cam_" + System.currentTimeMillis() + ".jpg");

                    getSharedPreferences(PREFS, MODE_PRIVATE)
                            .edit()
                            .putString(KEY_RAW_CAM_PATH, photoFile.getAbsolutePath())
                            .remove(KEY_PENDING_CAM_TS)
                            .apply();

                    Uri photoUri = FileProvider.getUriForFile(
                            MainActivity.this,
                            getPackageName() + ".fileprovider",
                            photoFile
                    );

                    Intent camIntent = new Intent(MediaStore.ACTION_IMAGE_CAPTURE);
                    camIntent.putExtra(MediaStore.EXTRA_OUTPUT, photoUri);
                    camIntent.setClipData(ClipData.newRawUri("CameraPhoto", photoUri));
                    camIntent.addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION | Intent.FLAG_GRANT_READ_URI_PERMISSION);

                    List<ResolveInfo> resInfoList = getPackageManager().queryIntentActivities(camIntent, PackageManager.MATCH_DEFAULT_ONLY);
                    for (ResolveInfo resolveInfo : resInfoList) {
                        grantUriPermission(resolveInfo.activityInfo.packageName, photoUri,
                                Intent.FLAG_GRANT_WRITE_URI_PERMISSION | Intent.FLAG_GRANT_READ_URI_PERMISSION);
                    }

                    nativeCameraLauncher.launch(camIntent);
                } catch (Exception e) {
                    Toast.makeText(MainActivity.this, "Camera failed: " + e.getMessage(), Toast.LENGTH_LONG).show();
                }
            });
        }

        @JavascriptInterface
        public String saveToGallery(String dataUrl, String fileName) {
            try {
                String base64 = dataUrl.contains(",") ? dataUrl.split(",", 2)[1] : dataUrl;
                byte[] bytes = Base64.decode(base64, Base64.DEFAULT);

                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    ContentValues values = new ContentValues();
                    values.put(MediaStore.Images.Media.DISPLAY_NAME, fileName);
                    values.put(MediaStore.Images.Media.MIME_TYPE, "image/jpeg");
                    values.put(MediaStore.Images.Media.RELATIVE_PATH, Environment.DIRECTORY_PICTURES + "/PassportPhotos");

                    Uri uri = getContentResolver().insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values);
                    if (uri == null) return "ERROR: Could not create MediaStore entry";
                    try (OutputStream out = getContentResolver().openOutputStream(uri)) {
                        if (out == null) return "ERROR: Could not open output stream";
                        out.write(bytes);
                    }
                } else {
                    File dir = new File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_PICTURES), "PassportPhotos");
                    if (!dir.exists()) dir.mkdirs();
                    File outFile = new File(dir, fileName);
                    try (FileOutputStream fos = new FileOutputStream(outFile)) {
                        fos.write(bytes);
                    }
                    MediaScannerConnection.scanFile(MainActivity.this, new String[]{outFile.getAbsolutePath()}, new String[]{"image/jpeg"}, null);
                }

                runOnUiThread(() -> Toast.makeText(MainActivity.this, "Saved to Gallery -> Pictures/PassportPhotos!", Toast.LENGTH_LONG).show());
                return "OK";
            } catch (Exception e) {
                runOnUiThread(() -> Toast.makeText(MainActivity.this, "Save failed: " + e.getMessage(), Toast.LENGTH_LONG).show());
                return "ERROR: " + e.getMessage();
            }
        }

        @JavascriptInterface
        public String shareImage(String dataUrl, String fileName) {
            try {
                String base64 = dataUrl.contains(",") ? dataUrl.split(",", 2)[1] : dataUrl;
                byte[] bytes = Base64.decode(base64, Base64.DEFAULT);

                File shareDir = new File(getCacheDir(), "shared");
                if (!shareDir.exists()) shareDir.mkdirs();
                File outFile = new File(shareDir, fileName);
                try (FileOutputStream fos = new FileOutputStream(outFile)) {
                    fos.write(bytes);
                }

                Uri contentUri = FileProvider.getUriForFile(
                        MainActivity.this,
                        getPackageName() + ".fileprovider",
                        outFile
                );

                Intent shareIntent = new Intent(Intent.ACTION_SEND);
                shareIntent.setType("image/jpeg");
                shareIntent.putExtra(Intent.EXTRA_STREAM, contentUri);
                shareIntent.setClipData(ClipData.newRawUri("Passport Sheet", contentUri));
                shareIntent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);

                Intent chooser = Intent.createChooser(shareIntent, "Share 4x6 Passport Sheet");
                chooser.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);

                runOnUiThread(() -> startActivity(chooser));
                return "OK";
            } catch (Exception e) {
                runOnUiThread(() -> Toast.makeText(MainActivity.this, "Share failed: " + e.getMessage(), Toast.LENGTH_LONG).show());
                return "ERROR: " + e.getMessage();
            }
        }
    }
}
