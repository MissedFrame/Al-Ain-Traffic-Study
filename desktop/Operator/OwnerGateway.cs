using System;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;
using Microsoft.Web.WebView2.Core;

namespace AlAin.Operator;

// One launcher, one ephemeral loopback origin. The first unauthenticated probe must
// match the launcher's proof before the view can receive a route or sign requests.
internal sealed class OwnerGateway : IDisposable
{
    private readonly HttpClient client;
    private readonly Uri origin;
    private readonly string secret;
    private readonly byte[] expected;
    public bool Verified { get; private set; }

    public OwnerGateway(int port, string secret)
    {
        this.secret = secret;
        origin = new Uri($"http://127.0.0.1:{port}/");
        expected = SHA256.HashData(Encoding.ASCII.GetBytes(secret));
        client = new HttpClient(new SocketsHttpHandler {
            AllowAutoRedirect = false, UseProxy = false, UseCookies = false
        }) {
            BaseAddress = origin, Timeout = TimeSpan.FromSeconds(3), MaxResponseContentBufferSize = 2048
        };
    }

    public string Page(Workspace workspace) =>
        new Uri(origin, "?workspace=" + workspace.ToString().ToLowerInvariant()).AbsoluteUri;

    public bool Owns(string candidate) =>
        Uri.TryCreate(candidate, UriKind.Absolute, out var uri)
        && uri.Scheme == origin.Scheme && uri.Host == origin.Host && uri.Port == origin.Port
        && uri.UserInfo.Length == 0 && candidate.StartsWith(origin.AbsoluteUri, StringComparison.Ordinal);

    public Workspace? Route(string uri)
    {
        foreach (var role in Enum.GetValues<Workspace>())
            if (uri == Page(role) || uri.StartsWith(Page(role) + "#", StringComparison.Ordinal)) return role;
        return null;
    }

    public async Task<bool> ProbeAsync()
    {
        try
        {
            using var response = await client.GetAsync("api/desktop/ready");
            if (response.StatusCode == HttpStatusCode.OK)
            {
                using var doc = JsonDocument.Parse(await response.Content.ReadAsByteArrayAsync());
                var root = doc.RootElement;
                if (root.GetProperty("protocol").GetInt32() == 1
                    && root.GetProperty("proof").GetString() is { Length: 64 } proof
                    && CryptographicOperations.FixedTimeEquals(Convert.FromHexString(proof), expected))
                    return Verified = true;
            }
        }
        catch (Exception e) when (e is HttpRequestException or TaskCanceledException or JsonException
            or FormatException or System.Collections.Generic.KeyNotFoundException or InvalidOperationException) { }
        return Verified = false;
    }

    public void Restrict(CoreWebView2 core)
    {
        var settings = core.Settings;
        settings.AreDevToolsEnabled = false;
        settings.AreHostObjectsAllowed = false;
        settings.IsWebMessageEnabled = false;
        settings.AreDefaultContextMenusEnabled = false;
        settings.AreBrowserAcceleratorKeysEnabled = false;
        settings.IsStatusBarEnabled = false;
        settings.IsPasswordAutosaveEnabled = false;
        settings.IsGeneralAutofillEnabled = false;
        settings.IsBuiltInErrorPageEnabled = false;
        core.AddWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All,
            CoreWebView2WebResourceRequestSourceKinds.All);
        core.WebResourceRequested += (_, args) =>
        {
            string uri = args.Request.Uri;
            if (Verified && Owns(uri))
                args.Request.Headers.SetHeader("X-AlAin-Desktop", secret);
            else if (!uri.StartsWith("blob:" + origin.AbsoluteUri, StringComparison.Ordinal)
                    && !uri.StartsWith("data:", StringComparison.Ordinal))
                args.Response = core.Environment.CreateWebResourceResponse(
                    Stream.Null, 403, "Blocked", "Cache-Control: no-store");
        };
        core.FrameNavigationStarting += (_, args) => args.Cancel = true;
        core.LaunchingExternalUriScheme += (_, args) => args.Cancel = true;
        core.PermissionRequested += (_, args) =>
        {
            args.SavesInProfile = false;
            args.State = CoreWebView2PermissionState.Deny;
        };
        core.DownloadStarting += (_, args) =>
        {
            string uri = args.DownloadOperation.Uri;
            if (!Verified || !(Owns(uri) || uri.StartsWith("blob:" + origin.AbsoluteUri, StringComparison.Ordinal)))
                args.Cancel = true;
        };
    }

    public void Dispose() => client.Dispose();
}
