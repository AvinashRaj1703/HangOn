using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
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

    private static string AppDataDir => Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
        "SajagPoliceCAD");

    private static string ExeConfigPath => Path.Combine(AppContext.BaseDirectory, "config.json");
    private static string UserConfigPath => Path.Combine(AppDataDir, "config.json");

    [STAThread]
    private static void Main()
    {
        ApplicationConfiguration.Initialize();

        string serverUrl = LoadServerUrl();
        int port = FindFreeTcpPort();
        using var cts = new CancellationTokenSource();
        var serverTask = Task.Run(() => RunLocalDashboardServer(port, serverUrl, cts.Token));

        string localDashboardUrl = $"http://127.0.0.1:{port}/";

        if (IsWebView2Available())
        {
            using var form = new CadDashboardForm(localDashboardUrl);
            Application.Run(form);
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

    private static string LoadEmbeddedDashboardHtml()
    {
        var asm = Assembly.GetExecutingAssembly();
        using Stream? stream = asm.GetManifestResourceStream("dashboard.html");
        if (stream == null)
        {
            return "<html><body><h2>Sajag Police CAD</h2><p>Embedded dashboard resource missing.</p></body></html>";
        }
        using var reader = new StreamReader(stream, Encoding.UTF8);
        return reader.ReadToEnd();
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
                            }
                        }
                        byte[] okBytes = Encoding.UTF8.GetBytes("{\"ok\":true}");
                        ctx.Response.ContentType = "application/json; charset=utf-8";
                        ctx.Response.ContentLength64 = okBytes.Length;
                        await ctx.Response.OutputStream.WriteAsync(okBytes, token);
                        ctx.Response.Close();
                        return;
                    }

                    string configScript =
                        $"<script>window.__SAJAG_DESKTOP_MODE__=true;window.__SAJAG_SERVER_URL__={JsonSerializer.Serialize(currentServerUrl)};</script></head>";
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

        public CadDashboardForm(string url)
        {
            _url = url;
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

        private async Task InitWebViewAsync()
        {
            try
            {
                string userDataDir = Path.Combine(AppDataDir, "WebView2Cache");
                Directory.CreateDirectory(userDataDir);
                var env = await CoreWebView2Environment.CreateAsync(null, userDataDir);
                await _webView.EnsureCoreWebView2Async(env);

                _webView.CoreWebView2.Settings.IsStatusBarEnabled = false;
                _webView.CoreWebView2.Settings.AreDefaultContextMenusEnabled = true;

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
                    try
                    {
                        Process.Start(new ProcessStartInfo
                        {
                            FileName = args.Uri,
                            UseShellExecute = true
                        });
                    }
                    catch { }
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
