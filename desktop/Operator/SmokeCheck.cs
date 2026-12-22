using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using Microsoft.Web.WebView2.Core;

namespace AlAin.Operator;

// Exercise the real WebView2 surface on a disposable pilot. No camera commands.
internal sealed class SmokeCheck(Program app, OperatorWindow window)
{
    private int cameras, previews, width, height;
    private double playback;
    private bool focused, returned, field, singleWindow, fullscreen;
    private int navigationChecks;
    private int archives;
    private string stage = "connecting";
    private string? runtime;
    private readonly Stopwatch timer = Stopwatch.StartNew();
    private readonly string result = app.Config.Smoke!;
    public bool Connected { get; private set; }

    private async Task<JsonElement> Read(string script)
    {
        // A lost readiness probe temporarily clears the surface. Wait for a
        // verified replacement until the overall test deadline.
        while (!window.LoadedPage) await Task.Delay(150);
        var core = window.Browser!;
        using var doc = JsonDocument.Parse(await core.ExecuteScriptAsync(script));
        return doc.RootElement.Clone();
    }

    private async Task Capture(string name)
    {
        var path = Path.ChangeExtension(result, null) + "-" + name + ".png";
        using var image = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None);
        await window.Browser!.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, image);
    }

    private async Task<bool> ExportShift()
    {
        stage = "shift download";
        var file = Path.ChangeExtension(result, ".zip");
        if (File.Exists(file)) return false;
        var core = window.Browser!;
        CoreWebView2DownloadOperation? transfer = null;
        void Save(object? sender, CoreWebView2DownloadStartingEventArgs args)
        {
            if (args.Cancel || !app.Gateway.Owns(args.DownloadOperation.Uri)) { args.Cancel = true; return; }
            args.Handled = true;
            args.ResultFilePath = file;
            transfer = args.DownloadOperation;
        }
        core.DownloadStarting += Save;
        try
        {
            if (!(await Read("(() => { const link = document.querySelector('a[download]'); if(!link) return false; link.click(); return true })()")).GetBoolean())
                return false;
            while (transfer is null || transfer.State == CoreWebView2DownloadState.InProgress)
                await Task.Delay(150);
            return transfer.State == CoreWebView2DownloadState.Completed && File.Exists(file);
        }
        finally { core.DownloadStarting -= Save; }
    }

    private int overlays;
    private readonly System.Collections.Generic.List<JsonElement> mediaStarts = [];

    // Check the canvas alongside WebView2's actual video and a decoded still.
    // No recording, live camera or review decision is changed by this exercise.
    private async Task ExerciseOverlay(int camera)
    {
        async Task Wait(string phase, string predicate)
        {
            stage = $"overlay {camera} {phase}";
            while (!(await Read("(() => {const canvas=document.querySelector('.dr-track-canvas');" +
                   "const d=canvas?.dataset,v=document.querySelector('.dr-screen video');" +
                   "return !!(d && v && canvas.width && (" + predicate + "));})()")).GetBoolean())
                await Task.Delay(70);
        }
        async Task Click(string name)
        {
            var ok = await Read($"(() => {{const el=document.querySelector('button[aria-label=\"{name}\"]');" +
                "if(!el || el.disabled) return false; el.click(); return true;})()");
            if (!ok.GetBoolean()) throw new InvalidOperationException(name);
        }
        const string drawn = "d.mode==='full' && +d.trackCount>0 && +d.sampleTrack>0 && d.sampleClass";
        await Wait("loaded", "d.mode==='full' && !v.seeking");
        // Start from the beginning to allow testing tracks which finish at the end of the clip.
        await Read("document.querySelector('.dr-screen video').currentTime=0");
        await Wait("seek", "!v.seeking && v.readyState>=2");
        await Wait("first frame", "+d.frameIndex>=0 && +d.frameIndex<=1");
        mediaStarts.Add(await Read("""
            (() => {
              const v = document.querySelector('.dr-screen video');
              return { first:v.currentTime, frame:+document.querySelector('.dr-track-canvas').dataset.frameIndex,
                       buffered:v.buffered.length?v.buffered.start(0):null, end:v.duration };
            })()
            """));
        await Click("Play");
        await Wait("playing", drawn + " && d.playback==='playing' && +d.frameIndex>2 && !v.paused");
        await Click("Pause");
        await Wait("paused", drawn + " && d.playback==='paused' && v.paused");
        await Task.Delay(150);
        await Capture("overlay-" + camera);
        var start = (await Read("+document.querySelector('.dr-track-canvas').dataset.frameIndex")).GetInt32();
        foreach (var name in new[] { "Boxes", "Track IDs", "Vehicle classes" }) await Click(name);
        await Wait("hidden", "d.trackCount==='0' && !d.sampleTrack && !d.sampleClass");
        foreach (var name in new[] { "Boxes", "Track IDs", "Vehicle classes" }) await Click(name);
        await Wait("visible", drawn);
        await Click("Previous frame");
        await Wait("back", $"d.playback==='step' && +d.frameIndex==={start-1} && document.querySelector('.dr-screen img')?.naturalWidth");
        await Click("Next frame");
        await Wait("forward", drawn + $" && d.playback==='step' && +d.frameIndex==={start}");
        await Click("Play");
        await Wait("resume", $"d.playback==='playing' && +d.frameIndex>{start} && !v.paused");
        await Click("Pause");
        if ((await Read("""!!document.querySelector('button[aria-label="Locate selected track"]')""")).GetBoolean())
        {
            await Click("Locate selected track");
            await Wait("located", drawn + " && d.playback==='step' && d.selectedVisible==='true'" +
                " && d.sampleTrack===document.querySelector('[data-track-id][aria-pressed=true]').dataset.trackId");
            await Click("Selected only");
            await Wait("isolated", "d.trackCount==='1' && d.selectedVisible==='true'");
            await Click("Selected only");
            await Wait("all tracks", "document.querySelector('button[aria-label=\"Selected only\"]').ariaPressed==='false'");
            if (camera == 0) await Capture("located");
        }
        ++overlays;
        stage = "review";
    }

    private async Task ExerciseNavigation()
    {
        var browser = window.Browser!;
        var document = (await Read("performance.timeOrigin")).GetDouble();
        async Task WaitFor(Workspace target)
        {
            string pane = target.ToString().ToLowerInvariant();
            var button = window.Panes.Children.OfType<Button>().Single(b => (string)b.Tag == target.ToString());
            while (!Selector.GetIsSelected(button) || !(await Read(
                $"!!document.querySelector('[data-desktop-active=true] [data-workspace={pane}]')?.getClientRects().length"
                )).GetBoolean()) await Task.Delay(100);
            if (browser != window.Browser || app.Windows.Count != 1 || app.MainWindow != window
                || app.Gateway.Route(browser.Source) != target || (await Read("performance.timeOrigin")).GetDouble() != document)
                throw new InvalidOperationException();
            ++navigationChecks;
        }
        async Task Click(Workspace target)
        {
            stage = "toolbar " + target;
            var button = window.Panes.Children.OfType<Button>().Single(b => (string)b.Tag == target.ToString());
            button.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
            await WaitFor(target);
        }

        stage = "internal link";
        // The empty wall leads to project setup. A configured fleet links to recording controls.
        var first = (await Read("!!document.querySelector('[data-desktop-active=true] a[href=\"/?workspace=projects\"]')")).GetBoolean()
            ? Workspace.Projects : Workspace.Field;
        var target = first.ToString().ToLowerInvariant();
        await Read($"document.querySelector('[data-desktop-active=true] a[href=\"/?workspace={target}\"]').click()");
        await WaitFor(first);
        stage = "back";
        window.Back.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
        await WaitFor(Workspace.Wall);
        stage = "forward";
        window.Forward.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
        await WaitFor(first);
        if (first != Workspace.Field) await Click(Workspace.Field);
        field = true;
        await Task.Delay(350);
        await Capture("field");
        await Click(Workspace.Review);
        await Click(Workspace.Access);
        if (first != Workspace.Projects) await Click(Workspace.Projects);
        await Click(Workspace.Wall);
        singleWindow = true;
    }

    public async Task<int> RunAsync()
    {
        while (!window.LoadedPage) await Task.Delay(150);
        Connected = true;
        runtime = window.Browser!.Environment.BrowserVersionString;
        var options = app.Config;
        if (options.Start is Workspace.Review or Workspace.Projects or Workspace.Access)
        {
            stage = options.Start.ToString().ToLowerInvariant();
            while (!(await Read($"!!document.querySelector('[data-workspace={stage}]')")).GetBoolean())
                await Task.Delay(150);
            if (options.ExerciseStudio)
            {
                while ((cameras = (await Read("document.querySelector('#review-camera')?.options.length || 0")).GetInt32()) == 0)
                    await Task.Delay(150);
                if (options.Cameras > 0 && cameras != options.Cameras) return 1;
                for (int i = 0; i < cameras; ++i)
                {
                    if (i > 0)
                    {
                        await Read($"(() => {{const s=document.querySelector('#review-camera');s.selectedIndex={i};s.dispatchEvent(new Event('change',{{bubbles:true}}));return true;}})()");
                        await Task.Delay(250);
                    }
                    while (true)
                    {
                        var evidence = await Read("""
                            (() => {
                              const v=document.querySelector('video[aria-label="Recorded evidence"]');
                              const s=document.querySelector('#review-camera');
                              if (!v || !s || s.disabled || !document.querySelector('[data-track-id]') ||
                                  !v.currentSrc.includes('/'+s.value+'/studio/')) return null;
                              return [s.selectedIndex,v.videoWidth,v.videoHeight,v.readyState,v.error?.code||0];
                            })()
                            """);
                        if (evidence.ValueKind == JsonValueKind.Array && evidence[0].GetInt32() == i
                            && evidence[3].GetInt32() >= 2 && evidence[4].GetInt32() == 0)
                        {
                            width = evidence[1].GetInt32();
                            height = evidence[2].GetInt32();
                            if (width == 0 || height == 0) return 1;
                            ++archives;
                            break;
                        }
                        await Task.Delay(160);
                    }
                    if (options.ExerciseOverlays) await ExerciseOverlay(i);
                    if (i == 0)
                    {
                        await Task.Delay(1200);
                        await Capture(stage);
                        if (!await ExportShift()) return 1;
                        stage = "review";
                    }
                }
            }
            else
            {
                await Task.Delay(1100);
                await Capture(stage);
            }
            stage = "complete";
            return 0;
        }
        if (options.Start == Workspace.Field)
        {
            stage = "field";
            while (!(await Read("!!document.querySelector('[data-workspace=field]')")).GetBoolean())
                await Task.Delay(150);
            field = true;
            await Capture(stage);
            stage = "complete";
            return 0;
        }

        stage = "wall";
        while (true)
        {
            var wall = await Read("""
                (() => {
                    const wall = document.querySelector('[data-workspace=wall]');
                    const tiles = [...(wall?.querySelectorAll('button[data-camera-id]') || [])];
                    const feeds = new Set(tiles.map(t=>t.dataset.cameraId));
                    const ok = tiles.filter(t=>[...t.querySelectorAll("img")].some(i=>i.complete && i.naturalWidth>0));
                    return [!!wall && wall.getAttribute('aria-busy') !== 'true', feeds.size, ok.length];
                })()
                """);
            cameras = wall[1].GetInt32();
            previews = wall[2].GetInt32();
            if (wall[0].GetBoolean() && (options.Cameras == 0 || options.Cameras == cameras)
                && previews >= options.Previews) break;
            await Task.Delay(200);
        }
        await Capture("wall");
        if (options.ExerciseFocus)
        {
            stage = "focus";
            await Read("""
                document.querySelector('[data-workspace=wall] button[data-camera-id]')
                    ?.dispatchEvent(new MouseEvent('dblclick',{bubbles:true}))
                """);
            while (!focused)
            {
                await Task.Delay(150);
                var video = await Read("""
                    (() => {
                        const v = document.querySelector('[data-workspace=focus] video');
                        if (!v) return null;
                        return [v.videoWidth,v.videoHeight,v.currentTime,v.readyState,v.paused,v.error?.code||0];
                    })()
                    """);
                if (video.ValueKind != JsonValueKind.Array) continue;
                width = video[0].GetInt32();
                height = video[1].GetInt32();
                playback = video[2].GetDouble();
                focused = width > 0 && height > 0 && playback > .4 && video[3].GetInt32() >= 2
                    && !video[4].GetBoolean() && video[5].GetInt32() == 0;
            }
            await Capture("focus");
            stage = "return";
            await Read("document.body.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}))");
            while (!(await Read("!!document.querySelector('[data-workspace=wall]')")).GetBoolean())
                await Task.Delay(100);
            returned = true;
        }
        if (options.ExerciseWindows)
        {
            stage = "fullscreen";
            window.ToggleFull();
            await Task.Delay(250);
            if (!window.IsFullscreen) return 1;
            window.ToggleFull();
            await Task.Delay(250);
            if (window.IsFullscreen) return 1;
            fullscreen = true;
            await ExerciseNavigation();
        }
        stage = "complete";
        return 0;
    }

    public void Report(int code)
    {
        using var file = new FileStream(result, FileMode.CreateNew, FileAccess.Write);
        JsonSerializer.Serialize(file, new {
            passed = code == 0, code, stage, status = window.Status, runtime, cameras, previews,
            focused, width, height, playback, returned, field, singleWindow, navigationChecks, fullscreen, archives, overlays, mediaStarts,
            monitors = System.Windows.Forms.Screen.AllScreens.Length, seconds = timer.Elapsed.TotalSeconds
        }, new JsonSerializerOptions { WriteIndented = true });
    }
}

internal static class Checks
{
    public static int Run()
    {
        static void Require(bool condition)
        {
            if (!condition) throw new InvalidOperationException();
        }
        try
        {
            Require(CoreWebView2Environment.GetAvailableBrowserVersionString().Length > 0);
            using var gateway = new OwnerGateway(24103, new string('a', 64));
            Require(!gateway.Verified);
            string site = "http://127.0.0.1:24103/";
            foreach (var role in Enum.GetValues<Workspace>())
            {
                Require(gateway.Route(gateway.Page(role)) == role);
                Require(gateway.Owns(gateway.Page(role)));
            }
            foreach (string other in new[] { "http://localhost:24103/", "http://127.0.0.1:24104/",
                "https://127.0.0.1:24103/", "file:///index.html", "http://127.0.0.1:24103@other.test/",
                "http://user@127.0.0.1:24103/", "http://127.0.0.1:24103.evil.test/", "about:blank" })
                Require(!gateway.Owns(other) && gateway.Route(other) is null);
            Require(gateway.Owns(site+"api/field/"));
            Require(gateway.Route(site+"?workspace=wall&redirect=other") is null);
            string message = JsonSerializer.Serialize(new { port = 24103, token = new string('a', 64),
                workspace = "projects", project = "Survey 01" });
            Require(Program.ReadSelection(message, out int port, out var token, out Workspace workspace, out string? project)
                && port == 24103 && token.Length == 64 && workspace == Workspace.Projects && project == "Survey 01");
            foreach (string invalid in new[] { "{}", "[]", message.Replace("24103", "123456"),
                message.Replace("projects", "3"), message.Replace("projects", "projects&redirect=other"),
                message.Replace("projects", "Projects"), message.Replace("aaaa", "----") })
                Require(!Program.ReadSelection(invalid, out _, out _, out _, out _));
            Require(Options.Parse(["--port", "19919", "--switchable"]).Switchable);
            foreach (var area in new[] { new Rectangle(-1920,-100,1920,1080), new Rectangle(0,0,1280,720),
                new Rectangle(1920, 200, 3840, 2100) })
            foreach (int origin in new[] { -7000, 300, 5000 })
            foreach (int dimension in new[] { -1, 1, 900, 16000 })
            {
                var p = DisplayLayout.Fit(new(origin, origin, dimension, dimension, false), area);
                Require(area.Contains(new Rectangle(p.X, p.Y, p.Width, p.Height)));
            }
            Require(Options.Parse(["--port","19919","--field"]).Start == Workspace.Field);
            foreach (string[] args in new[] { Array.Empty<string>(), new[]{"--url","https://example.org"},
                new[]{"--port","90","--exercise-overlays"}, new[]{"--port","0"}, new[]{"--port","65536"}, new[]{"--port","90","--smoke","file.exe"} })
            {
                try { Options.Parse(args); return 1; } catch (ArgumentException) { }
            }
            return 0;
        }
        catch { return 1; }
    }
}
