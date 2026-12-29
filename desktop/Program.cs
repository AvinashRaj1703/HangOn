using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace SajagPoliceCAD;

internal static class Program
{
    private const string DefaultServerUrl = "http://127.0.0.1:8000";
    private const int SessionMaxMinutes = 480; // 8 hours
    private const int IdleTimeoutMinutes = 15;

    private static string AppDataDir => Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
        "SajagPoliceCAD");

    private static string ExeConfigPath => Path.Combine(AppContext.BaseDirectory, "config.json");
    private static string UserConfigPath => Path.Combine(AppDataDir, "config.json");
    private static string EncryptedSessionPath => Path.Combine(AppDataDir, "session.dpapi");

    // Cryptographically random per-process token protecting the 127.0.0.1 loopback bridge
    private static readonly string SessionProxyToken = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));

    private static CadDashboardForm? _mainForm;

    [STAThread]
    private static void Main()
    {
        ApplicationConfiguration.Initialize();

        string serverUrl = LoadServerUrl();
        _ = Task.Run(() => CheckForUpdatesAsync(serverUrl));

        int port = FindFreeTcpPort();
        using var cts = new CancellationTokenSource();
        var serverTask = Task.Run(() => RunLocalDashboardServer(port, serverUrl, cts.Token));

        string localDashboardUrl = $"http://127.0.0.1:{port}/";

        if (IsWebView2Available())
        {
            using var form = new CadDashboardForm(localDashboardUrl, serverUrl);
            _mainForm = form;
            Application.Run(form);
            _mainForm = null;
        }
        else
        {
            LaunchBrowserAppFallback(localDashboardUrl);
            MessageBox.Show(
                "Sajag Police CAD is running in Microsoft Edge/Chrome app mode.\n" +
                "Click OK when you want to shut down the local CAD workstation service.",
                "Sajag Police CAD Command",
                MessageBoxButtons.OK,
                MessageBoxIcon.Information);
        }

        cts.Cancel();
        try { serverTask.Wait(1000); } catch { }
    }

    // --- Windows DPAPI Session Storage (Zero secrets stored in plain text or binary) ---

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct DATA_BLOB
    {
        public int cbData;
        public IntPtr pbData;
    }

    [DllImport("crypt32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern bool CryptProtectData(
        ref DATA_BLOB pDataIn,
        string? szDataDescr,
        IntPtr pOptionalEntropy,
        IntPtr pvReserved,
        IntPtr pPromptStruct,
        int dwFlags,
        ref DATA_BLOB pDataOut);

    [DllImport("crypt32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern bool CryptUnprotectData(
        ref DATA_BLOB pDataIn,
        IntPtr ppszDataDescr,
        IntPtr pOptionalEntropy,
        IntPtr pvReserved,
        IntPtr pPromptStruct,
        int dwFlags,
        ref DATA_BLOB pDataOut);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern IntPtr LocalFree(IntPtr hMem);

    // --- Taskbar Flash for Incoming SOS Alerts (Even When Minimized) ---

    [StructLayout(LayoutKind.Sequential)]
    private struct FLASHWINFO
    {
        public uint cbSize;
        public IntPtr hwnd;
        public uint dwFlags;
        public uint uCount;
        public uint dwTimeout;
    }

    [DllImport("user32.dll")]
    private static extern bool FlashWindowEx(ref FLASHWINFO pwfi);

    private const uint FLASHW_ALL = 3;
    private const uint FLASHW_TIMERNOFG = 12;

    private static void FlashMainWindowTaskbar()
    {
        var form = _mainForm;
        if (form == null || form.IsDisposed) return;
        try
        {
            form.BeginInvoke(() =>
            {
                var info = new FLASHWINFO
                {
                    cbSize = (uint)Marshal.SizeOf<FLASHWINFO>(),
                    hwnd = form.Handle,
                    dwFlags = FLASHW_ALL | FLASHW_TIMERNOFG,
                    uCount = 12,
                    dwTimeout = 0
                };
                FlashWindowEx(ref info);
            });
        }
        catch { }
    }

    private static byte[] ProtectDpapi(byte[] plainBytes)
    {
        if (!OperatingSystem.IsWindows()) return plainBytes;
        DATA_BLOB inBlob = default;
        DATA_BLOB outBlob = default;
        try
        {
            inBlob.pbData = Marshal.AllocHGlobal(plainBytes.Length);
            inBlob.cbData = plainBytes.Length;
            Marshal.Copy(plainBytes, 0, inBlob.pbData, plainBytes.Length);
            if (!CryptProtectData(ref inBlob, "SajagPoliceCADSession", IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, 1, ref outBlob))
            {
                throw new InvalidOperationException("DPAPI CryptProtectData failed");
            }
            byte[] cipher = new byte[outBlob.cbData];
            Marshal.Copy(outBlob.pbData, cipher, 0, outBlob.cbData);
            return cipher;
        }
        finally
        {
            if (inBlob.pbData != IntPtr.Zero) Marshal.FreeHGlobal(inBlob.pbData);
            if (outBlob.pbData != IntPtr.Zero) LocalFree(outBlob.pbData);
        }
    }

    private static byte[] UnprotectDpapi(byte[] cipherBytes)
    {
        if (!OperatingSystem.IsWindows()) return cipherBytes;
        DATA_BLOB inBlob = default;
        DATA_BLOB outBlob = default;
        try
        {
            inBlob.pbData = Marshal.AllocHGlobal(cipherBytes.Length);
            inBlob.cbData = cipherBytes.Length;
            Marshal.Copy(cipherBytes, 0, inBlob.pbData, cipherBytes.Length);
            if (!CryptUnprotectData(ref inBlob, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, 1, ref outBlob))
            {
                throw new InvalidOperationException("DPAPI CryptUnprotectData failed");
            }
            byte[] plain = new byte[outBlob.cbData];
            Marshal.Copy(outBlob.pbData, plain, 0, outBlob.cbData);
            return plain;
        }
        finally
        {
            if (inBlob.pbData != IntPtr.Zero) Marshal.FreeHGlobal(inBlob.pbData);
            if (outBlob.pbData != IntPtr.Zero) LocalFree(outBlob.pbData);
        }
    }

    private static void SaveDpapiSessionJson(string json)
    {
        Directory.CreateDirectory(AppDataDir);
        byte[] encrypted = ProtectDpapi(Encoding.UTF8.GetBytes(json));
        File.WriteAllBytes(EncryptedSessionPath, encrypted);
    }

    private static string? LoadDpapiSessionJson()
    {
        try
        {
            if (!File.Exists(EncryptedSessionPath)) return null;
            byte[] cipher = File.ReadAllBytes(EncryptedSessionPath);
            string plain = Encoding.UTF8.GetString(UnprotectDpapi(cipher));
            using var doc = JsonDocument.Parse(plain);
            if (doc.RootElement.TryGetProperty("loginEpoch", out var tsProp))
            {
                long loginEpoch = tsProp.GetInt64();
                long ageMinutes = (DateTimeOffset.UtcNow.ToUnixTimeSeconds() - loginEpoch) / 60;
                if (ageMinutes > SessionMaxMinutes)
                {
                    ClearDpapiSession();
                    return null;
                }
            }
            return plain;
        }
        catch
        {
            ClearDpapiSession();
            return null;
        }
    }

    private static void ClearDpapiSession()
    {
        try
        {
            if (File.Exists(EncryptedSessionPath)) File.Delete(EncryptedSessionPath);
        }
        catch { }
    }

    // --- Signed-Ready SHA-256 Verified Auto-Update Check ---

    private static async Task CheckForUpdatesAsync(string serverUrl)
    {
        try
        {
            if (string.IsNullOrWhiteSpace(serverUrl) || !Uri.TryCreate(serverUrl, UriKind.Absolute, out _)) return;
            using var http = new HttpClient { Timeout = TimeSpan.FromSeconds(10) };
            string manifestUrl = $"{serverUrl.TrimEnd('/')}/api/desktop/version.json";
            string raw = await http.GetStringAsync(manifestUrl);
            using var doc = JsonDocument.Parse(raw);
            var root = doc.RootElement;

            string? latestStr = root.TryGetProperty("version", out var vEl) ? vEl.GetString() : null;
            string? expectedSha = root.TryGetProperty("sha256", out var sEl) ? sEl.GetString() : null;
            string? downloadUrl = root.TryGetProperty("download_url", out var dEl) ? dEl.GetString() : null;

            Version? currentVer = Assembly.GetExecutingAssembly().GetName().Version;
            if (latestStr == null || !Version.TryParse(latestStr, out var latestVer) || currentVer == null) return;
            if (latestVer <= currentVer) return;
            if (string.IsNullOrWhiteSpace(expectedSha) || string.IsNullOrWhiteSpace(downloadUrl)) return;

            var choice = MessageBox.Show(
                $"A verified update for Sajag Police CAD ({latestStr}) is available.\nDownload, verify SHA-256, and install now?",
                "Sajag Update Available",
                MessageBoxButtons.YesNo,
                MessageBoxIcon.Information);
            if (choice != DialogResult.Yes) return;

            byte[] installerBytes = await http.GetByteArrayAsync(downloadUrl);
            string actualSha = Convert.ToHexString(SHA256.HashData(installerBytes)).ToLowerInvariant();
            if (!string.Equals(actualSha, expectedSha.Trim().ToLowerInvariant(), StringComparison.Ordinal))
            {
                MessageBox.Show(
                    "Update rejected: installer SHA-256 checksum mismatch!",
                    "Security Error",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
                return;
            }

            string tempInstaller = Path.Combine(Path.GetTempPath(), $"SajagPoliceCAD-Setup-{latestStr}.exe");
            File.WriteAllBytes(tempInstaller, installerBytes);
            Process.Start(new ProcessStartInfo { FileName = tempInstaller, UseShellExecute = true });
            Application.Exit();
        }
        catch { }
    }

    private static bool IsWebView2Available()
    {
        try
        {
            string version = CoreWebView2Environment.GetAvailableBrowserVersionString();
            return !string.IsNullOrWhiteSpace(version);
        }
        catch
        {
            return false;
        }
    }

    private static void LaunchBrowserAppFallback(string url)
    {
        string[] candidates =
        {
            @"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            @"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            @"C:\Program Files\Google\Chrome\Application\chrome.exe",
            @"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
        };

        foreach (string exe in candidates)
        {
            if (File.Exists(exe))
            {
                Process.Start(new ProcessStartInfo
                {
                    FileName = exe,
                    Arguments = $"--app=\"{url}\" --window-size=1366,840",
                    UseShellExecute = true
                });
                return;
            }
        }

        Process.Start(new ProcessStartInfo
        {
            FileName = url,
            UseShellExecute = true
        });
    }

    private static int FindFreeTcpPort()
    {
        var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        int port = ((IPEndPoint)listener.LocalEndpoint).Port;
        listener.Stop();
        return port;
    }

    private static string LoadServerUrl()
    {
        string? envUrl = Environment.GetEnvironmentVariable("SAJAG_SERVER_URL");
        if (!string.IsNullOrWhiteSpace(envUrl))
        {
            return envUrl.Trim().TrimEnd('/');
        }
        foreach (string path in new[] { UserConfigPath, ExeConfigPath })
        {
            try
            {
                if (!File.Exists(path)) continue;
                using var doc = JsonDocument.Parse(File.ReadAllText(path, Encoding.UTF8));
                if (doc.RootElement.TryGetProperty("serverUrl", out var val))
                {
                    string? url = val.GetString();
                    if (!string.IsNullOrWhiteSpace(url))
                    {
                        return url.Trim().TrimEnd('/');
                    }
                }
            }
            catch { }
        }
        return DefaultServerUrl;
    }

    private static void SaveServerUrl(string serverUrl)
    {
        try
        {
            Directory.CreateDirectory(AppDataDir);
            string json = JsonSerializer.Serialize(new { serverUrl = serverUrl.Trim().TrimEnd('/') },
                new JsonSerializerOptions { WriteIndented = true });
            File.WriteAllText(UserConfigPath, json, Encoding.UTF8);
        }
        catch { }
    }

    private static string LoadEmbeddedResourceText(string resourceName)
    {
        var asm = Assembly.GetExecutingAssembly();
        using Stream? stream = asm.GetManifestResourceStream(resourceName);
        if (stream == null) return "";
        using var reader = new StreamReader(stream, Encoding.UTF8);
        return reader.ReadToEnd();
    }

    private static string LoadEmbeddedDashboardHtml()
    {
        string html = LoadEmbeddedResourceText("dashboard.html");
        return string.IsNullOrEmpty(html)
            ? "<html><body><h2>Sajag Police CAD</h2><p>Embedded dashboard resource missing.</p></body></html>"
            : html;
    }

    private static bool ValidateLocalToken(HttpListenerRequest req)
    {
        string? provided = req.Headers["X-Sajag-Local-Token"];
        if (string.IsNullOrEmpty(provided)) return false;
        byte[] a = Encoding.UTF8.GetBytes(provided);
        byte[] b = Encoding.UTF8.GetBytes(SessionProxyToken);
        return CryptographicOperations.FixedTimeEquals(a, b);
    }

    private static async Task WriteJsonResponse(HttpListenerResponse res, int statusCode, string json, CancellationToken token)
    {
        byte[] bytes = Encoding.UTF8.GetBytes(json);
        res.StatusCode = statusCode;
        res.ContentType = "application/json; charset=utf-8";
        res.Headers["Cache-Control"] = "no-store";
        res.ContentLength64 = bytes.Length;
        await res.OutputStream.WriteAsync(bytes, token);
        res.Close();
    }

    private static async Task RunLocalDashboardServer(int port, string initialServerUrl, CancellationToken token)
    {
        string currentServerUrl = initialServerUrl;
        string rawHtml = LoadEmbeddedDashboardHtml();

        using var listener = new HttpListener();
        listener.Prefixes.Add($"http://127.0.0.1:{port}/");
        listener.Start();

        token.Register(() =>
        {
            try { listener.Stop(); } catch { }
        });

        while (!token.IsCancellationRequested)
        {
            HttpListenerContext ctx;
            try
            {
                ctx = await listener.GetContextAsync();
            }
            catch
            {
                break;
            }

            _ = Task.Run(async () =>
            {
                try
                {
                    string path = ctx.Request.Url?.AbsolutePath ?? "/";

                    if (path == "/vendor/leaflet/leaflet.css" || path == "/vendor/leaflet/leaflet.js")
                    {
                        string resName = path.EndsWith(".css", StringComparison.Ordinal) ? "leaflet.css" : "leaflet.js";
                        string contentType = resName == "leaflet.css" ? "text/css; charset=utf-8" : "application/javascript; charset=utf-8";
                        byte[] assetBytes = Encoding.UTF8.GetBytes(LoadEmbeddedResourceText(resName));
                        ctx.Response.StatusCode = 200;
                        ctx.Response.ContentType = contentType;
                        ctx.Response.Headers["Cache-Control"] = "public, max-age=86400";
                        ctx.Response.ContentLength64 = assetBytes.Length;
                        await ctx.Response.OutputStream.WriteAsync(assetBytes, token);
                        ctx.Response.Close();
                        return;
                    }

                    if (path.StartsWith("/__local/", StringComparison.Ordinal))
                    {
                        if (!ValidateLocalToken(ctx.Request))
                        {
                            await WriteJsonResponse(ctx.Response, 403, "{\"error\":\"Forbidden\"}", token);
                            return;
                        }

                        if (path == "/__local/config" && ctx.Request.HttpMethod == "POST")
                        {
                            using var sr = new StreamReader(ctx.Request.InputStream, Encoding.UTF8);
                            string body = await sr.ReadToEndAsync();
                            using var doc = JsonDocument.Parse(body);
                            if (doc.RootElement.TryGetProperty("serverUrl", out var urlProp))
                            {
                                string? updated = urlProp.GetString();
                                if (!string.IsNullOrWhiteSpace(updated))
                                {
                                    currentServerUrl = updated.Trim().TrimEnd('/');
                                    SaveServerUrl(currentServerUrl);
                                    _mainForm?.UpdateAllowedServerUrl(currentServerUrl);
                                }
                            }
                            await WriteJsonResponse(ctx.Response, 200, "{\"ok\":true}", token);
                            return;
                        }

                        if (path == "/__local/session")
                        {
                            if (ctx.Request.HttpMethod == "GET")
                            {
                                string? sJson = LoadDpapiSessionJson();
                                await WriteJsonResponse(ctx.Response, 200, sJson ?? "{}", token);
                                return;
                            }
                            if (ctx.Request.HttpMethod == "POST")
                            {
                                using var sr = new StreamReader(ctx.Request.InputStream, Encoding.UTF8);
                                string body = await sr.ReadToEndAsync();
                                SaveDpapiSessionJson(body);
                                await WriteJsonResponse(ctx.Response, 200, "{\"ok\":true}", token);
                                return;
                            }
                            if (ctx.Request.HttpMethod == "DELETE")
                            {
                                ClearDpapiSession();
                                await WriteJsonResponse(ctx.Response, 200, "{\"ok\":true}", token);
                                return;
                            }
                        }

                        if (path == "/__local/notify-sos" && ctx.Request.HttpMethod == "POST")
                        {
                            FlashMainWindowTaskbar();
                            await WriteJsonResponse(ctx.Response, 200, "{\"ok\":true}", token);
                            return;
                        }
                        if (path == "/__local/recording" && ctx.Request.HttpMethod == "POST")
                        {
                            string rawName = (ctx.Request.QueryString["file"] ?? "").Trim();
                            string safeName = Path.GetFileName(rawName);
                            if (string.IsNullOrEmpty(safeName) ||
                                safeName != rawName ||
                                safeName.Length > 120 ||
                                !(safeName.EndsWith(".webm", StringComparison.OrdinalIgnoreCase) || safeName.EndsWith(".mp4", StringComparison.OrdinalIgnoreCase)))
                            {
                                await WriteJsonResponse(ctx.Response, 400, "{\"error\":\"invalid_filename\"}", token);
                                return;
                            }
                            foreach (char ch in safeName)
                            {
                                if (!(char.IsLetterOrDigit(ch) || ch == '_' || ch == '-' || ch == '.'))
                                {
                                    await WriteJsonResponse(ctx.Response, 400, "{\"error\":\"invalid_filename\"}", token);
                                    return;
                                }
                            }
                            const int maxChunkBytes = 25 * 1024 * 1024;
                            if (ctx.Request.ContentLength64 > maxChunkBytes)
                            {
                                await WriteJsonResponse(ctx.Response, 413, "{\"error\":\"chunk_too_large\"}", token);
                                return;
                            }
                            bool resetFile = string.Equals(ctx.Request.QueryString["reset"], "1", StringComparison.Ordinal);
                            string recordingsDir = Path.Combine(
                                Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments),
                                "SajagRecordings");
                            Directory.CreateDirectory(recordingsDir);
                            string targetPath = Path.Combine(recordingsDir, safeName);

                            using var ms = new MemoryStream();
                            byte[] buf = new byte[65536];
                            int totalRead = 0;
                            int read;
                            while ((read = await ctx.Request.InputStream.ReadAsync(buf, 0, buf.Length)) > 0)
                            {
                                totalRead += read;
                                if (totalRead > maxChunkBytes)
                                {
                                    await WriteJsonResponse(ctx.Response, 413, "{\"error\":\"chunk_too_large\"}", token);
                                    return;
                                }
                                ms.Write(buf, 0, read);
                            }

                            FileMode mode = resetFile ? FileMode.Create : FileMode.Append;
                            using (var fs = new FileStream(targetPath, mode, FileAccess.Write, FileShare.Read))
                            {
                                ms.Position = 0;
                                await ms.CopyToAsync(fs);
                                await fs.FlushAsync();
                            }

                            string respJson = JsonSerializer.Serialize(new { ok = true, file = safeName, bytes = totalRead, path = targetPath });
                            await WriteJsonResponse(ctx.Response, 200, respJson, token);
                            return;
                        }
                    }

                    string configScript =
                        $"<script>" +
                        $"window.__SAJAG_DESKTOP_MODE__=true;" +
                        $"window.__SAJAG_SERVER_URL__={JsonSerializer.Serialize(currentServerUrl)};" +
                        $"window.__SAJAG_LOCAL_TOKEN__={JsonSerializer.Serialize(SessionProxyToken)};" +
                        $"window.__SAJAG_SESSION_MAX_MIN__={SessionMaxMinutes};" +
                        $"window.__SAJAG_IDLE_MAX_MIN__={IdleTimeoutMinutes};" +
                        $"</script></head>";
                    string servedHtml = rawHtml.Replace("</head>", configScript, StringComparison.OrdinalIgnoreCase);

                    byte[] htmlBytes = Encoding.UTF8.GetBytes(servedHtml);
                    ctx.Response.ContentType = "text/html; charset=utf-8";
                    ctx.Response.Headers["Cache-Control"] = "no-store";
                    ctx.Response.ContentLength64 = htmlBytes.Length;
                    await ctx.Response.OutputStream.WriteAsync(htmlBytes, token);
                    ctx.Response.Close();
                }
                catch
                {
                    try { ctx.Response.Abort(); } catch { }
                }
            }, token);
        }
    }

    private sealed class CadDashboardForm : Form
    {
        private readonly WebView2 _webView;
        private readonly string _url;
        private string _allowedServerOrigin;

        public CadDashboardForm(string url, string serverUrl)
        {
            _url = url;
            _allowedServerOrigin = ExtractOrigin(serverUrl);
            Text = "Sajag Police CAD Command & Control";
            WindowState = FormWindowState.Maximized;
            MinimumSize = new Size(1024, 680);
            BackColor = Color.FromArgb(240, 244, 249);

            try
            {
                using Stream? icoStream = Assembly.GetExecutingAssembly().GetManifestResourceStream("sajag_police.ico");
                if (icoStream != null)
                {
                    Icon = new Icon(icoStream);
                }
            }
            catch { }

            _webView = new WebView2
            {
                Dock = DockStyle.Fill
            };
            Controls.Add(_webView);

            Shown += async (_, _) => await InitWebViewAsync();
        }

        public void UpdateAllowedServerUrl(string newServerUrl)
        {
            _allowedServerOrigin = ExtractOrigin(newServerUrl);
        }

        private static string ExtractOrigin(string url)
        {
            if (Uri.TryCreate(url, UriKind.Absolute, out var u))
            {
                return $"{u.Scheme}://{u.Authority}".ToLowerInvariant();
            }
            return "";
        }

        private bool IsAllowedNavigationUri(string rawUri)
        {
            if (rawUri.StartsWith("about:", StringComparison.OrdinalIgnoreCase) ||
                rawUri.StartsWith("blob:", StringComparison.OrdinalIgnoreCase) ||
                rawUri.StartsWith("data:", StringComparison.OrdinalIgnoreCase))
            {
                return true;
            }
            if (!Uri.TryCreate(rawUri, UriKind.Absolute, out var u)) return false;
            string origin = $"{u.Scheme}://{u.Authority}".ToLowerInvariant();
            string localOrigin = ExtractOrigin(_url);
            return origin == localOrigin || (!string.IsNullOrEmpty(_allowedServerOrigin) && origin == _allowedServerOrigin);
        }

        private async Task InitWebViewAsync()
        {
            try
            {
                string userDataDir = Path.Combine(AppDataDir, "WebView2Cache");
                Directory.CreateDirectory(userDataDir);
                var env = await CoreWebView2Environment.CreateAsync(null, userDataDir);
                await _webView.EnsureCoreWebView2Async(env);

                _webView.CoreWebView2.Settings.IsStatusBarEnabled = false;
                _webView.CoreWebView2.Settings.AreDefaultContextMenusEnabled = false;

                // Enforce strict navigation allowlist: block arbitrary external websites in WebView2
                _webView.CoreWebView2.NavigationStarting += (_, args) =>
                {
                    if (!IsAllowedNavigationUri(args.Uri))
                    {
                        args.Cancel = true;
                    }
                };

                _webView.CoreWebView2.PermissionRequested += (_, args) =>
                {
                    if (args.PermissionKind == CoreWebView2PermissionKind.Notifications ||
                        args.PermissionKind == CoreWebView2PermissionKind.Geolocation ||
                        args.PermissionKind == CoreWebView2PermissionKind.ClipboardRead)
                    {
                        args.State = CoreWebView2PermissionState.Allow;
                    }
                };

                _webView.CoreWebView2.NewWindowRequested += (_, args) =>
                {
                    args.Handled = true;
                    if (!Uri.TryCreate(args.Uri, UriKind.Absolute, out var extUri)) return;
                    // Only permit explicitly triggered external map links outside WebView2
                    if (extUri.Scheme == Uri.UriSchemeHttps &&
                        (extUri.Host.EndsWith("openstreetmap.org", StringComparison.OrdinalIgnoreCase) ||
                         extUri.Host.EndsWith("google.com", StringComparison.OrdinalIgnoreCase)))
                    {
                        try
                        {
                            Process.Start(new ProcessStartInfo { FileName = args.Uri, UseShellExecute = true });
                        }
                        catch { }
                    }
                };

                _webView.CoreWebView2.Navigate(_url);
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    $"Could not initialize embedded WebView2 ({ex.Message}). Launching browser mode instead.",
                    "Sajag Police CAD",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Warning);
                LaunchBrowserAppFallback(_url);
                Close();
            }
        }
    }
}
