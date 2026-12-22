using System;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Windows;
using System.Windows.Forms;
using System.Windows.Interop;

namespace AlAin.Operator;

// Save physical desktop coordinates rather than mixing WPF units and screen pixels.
// PMv2 lets Windows re-scale the window when it crosses a DPI boundary.
internal sealed class DisplayLayout
{
    internal sealed record Placement(int X, int Y, int Width, int Height, bool Maximized);

    [StructLayout(LayoutKind.Sequential)]
    private struct Bounds { public int Left, Top, Right, Bottom; }

    [DllImport("user32.dll")]
    private static extern bool GetWindowRect(IntPtr handle, out Bounds bounds);

    [DllImport("user32.dll")]
    private static extern bool SetWindowPos(IntPtr handle, IntPtr after, int left, int top,
        int width, int height, uint flags);

    private readonly Window window;
    private readonly Workspace role;
    private readonly string file, legacyFile;
    private Placement? normal;
    private bool adjusting;
    private bool previousMaximized;
    public bool Fullscreen { get; private set; }
    private IntPtr Handle => new WindowInteropHelper(window).Handle;

    public DisplayLayout(Window window, Workspace role, string profile)
    {
        this.window = window;
        this.role = role;
        file = Path.Combine(profile, "Workspace.json");
        legacyFile = Path.Combine(profile, role + ".json");
    }

    internal static Placement Fit(Placement p, Rectangle area)
    {
        int w = Math.Clamp(p.Width, Math.Min(800, area.Width), area.Width);
        int h = Math.Clamp(p.Height, Math.Min(520, area.Height), area.Height);
        return new(Math.Clamp(p.X, area.Left, area.Right - w), Math.Clamp(p.Y, area.Top, area.Bottom - h),
            w, h, p.Maximized);
    }

    private void Position(Placement p)
    {
        // SWP_NOZORDER | SWP_NOACTIVATE. Moving displays never steals keyboard focus.
        SetWindowPos(Handle, IntPtr.Zero, p.X, p.Y, p.Width, p.Height, 0x14);
    }

    public void Restore(bool forTest)
    {
        adjusting = true;
        var saved = File.Exists(file) ? file : legacyFile;
        if (!forTest && File.Exists(saved))
        {
            try { normal = JsonSerializer.Deserialize<Placement>(File.ReadAllBytes(saved)); }
            catch (Exception e) when (e is IOException or UnauthorizedAccessException or JsonException) { }
        }
        Screen? secondary = Screen.AllScreens.FirstOrDefault(s => !s.Primary);
        var area = normal is not null ? Screen.FromPoint(new System.Drawing.Point(normal.X, normal.Y)).WorkingArea
            : (Screen.PrimaryScreen ?? Screen.AllScreens[0]).WorkingArea;
        int width = Math.Min(1600, area.Width);
        int height = Math.Min(940, area.Height);
        normal = Fit(normal ?? new(area.X + (area.Width-width)/2, area.Y + (area.Height-height)/2,
            width, height, !forTest && (role == Workspace.Wall || secondary != null)), area);
        Position(normal);
        if (normal.Maximized) window.WindowState = WindowState.Maximized;
        adjusting = false;
    }

    public void Remember()
    {
        if (adjusting || Fullscreen || normal is null || window.WindowState != WindowState.Normal) return;
        if (GetWindowRect(Handle, out var box) && box.Right > box.Left && box.Bottom > box.Top)
            normal = new(box.Left, box.Top, box.Right - box.Left, box.Bottom - box.Top, false);
    }

    public void Save()
    {
        if (normal is null) return;
        Remember();
        bool maximized = Fullscreen ? previousMaximized :
            window.WindowState == WindowState.Maximized || (window.WindowState == WindowState.Minimized && normal.Maximized);
        string temp = file + "." + Guid.NewGuid().ToString("N");
        try
        {
            File.WriteAllText(temp, JsonSerializer.Serialize(normal with { Maximized = maximized }));
            File.Move(temp, file, overwrite:true);
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException) { }
    }

    public void SwitchDisplay(bool next)
    {
        if (normal is null) return;
        Screen[] screens = Screen.AllScreens;
        int current = Array.FindIndex(screens, s => s.DeviceName == Screen.FromHandle(Handle).DeviceName);
        var target = screens[current < 0 ? 0 : (current + (next ? 1 : 0)) % screens.Length];
        var area = target.WorkingArea;
        bool maximize = window.WindowState == WindowState.Maximized;
        adjusting = true;
        if (maximize) window.WindowState = WindowState.Normal;
        normal = Fit(next ? normal with { X = area.X + 20, Y = area.Y + 20 } : normal, area);
        var b = target.Bounds;
        Position(Fullscreen ? new(b.X, b.Y, b.Width, b.Height, false) : normal);
        if (maximize && !Fullscreen) window.WindowState = WindowState.Maximized;
        adjusting = false;
    }

    public void ToggleFullscreen()
    {
        if (normal is null) return;
        Remember();
        adjusting = true;
        if (!Fullscreen)
        {
            previousMaximized = window.WindowState == WindowState.Maximized;
            var b = Screen.FromHandle(Handle).Bounds;
            window.WindowState = WindowState.Normal;
            window.WindowStyle = WindowStyle.None;
            window.ResizeMode = ResizeMode.NoResize;
            Fullscreen = true;
            Position(new(b.X, b.Y, b.Width, b.Height, false));
        }
        else
        {
            window.WindowStyle = WindowStyle.SingleBorderWindow;
            window.ResizeMode = ResizeMode.CanResize;
            Fullscreen = false;
            Position(normal);
            if (previousMaximized) window.WindowState = WindowState.Maximized;
        }
        adjusting = false;
    }
}
