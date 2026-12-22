using System;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Threading;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.Wpf;
using Microsoft.Win32;
using Screen = System.Windows.Forms.Screen;

namespace AlAin.Operator;

internal partial class OperatorWindow : Window
{
    private readonly Program app;
    private Workspace role;
    private string? project;
    private readonly DisplayLayout layout;
    private readonly DispatcherTimer timer = new() { Interval = TimeSpan.FromSeconds(3) };
    private bool closed;
    private OwnerGateway? connecting;
    private WebView2? view;
    public bool LoadedPage { get; private set; }
    public string Status => Reason.Text;
    public CoreWebView2? Browser => view?.CoreWebView2;

    public OperatorWindow(Program app, Workspace role)
    {
        this.app = app;
        project = app.Config.Project;
        InitializeComponent();
        SelectPane(role);
        layout = new(this, role, app.Profile);
        MoveDisplay.Visibility = Screen.AllScreens.Length > 1 ? Visibility.Visible : Visibility.Collapsed;
        if (app.Config.Smoke is not null) ShowActivated = false;
        SourceInitialized += (_, _) => layout.Restore(app.Config.Smoke != null);
        SizeChanged += (_, _) =>
        {
            Panes.Tag = ActualWidth < 845 ? "Compact" : "Wide";
            Connection.Visibility = ActualWidth < 1000 ? Visibility.Collapsed : Visibility.Visible;
            layout.Remember();
        };
        LocationChanged += (_, _) => layout.Remember();
        PreviewKeyDown += OnKey;
        timer.Tick += (_, _) => Connect();
        Loaded += (_, _) =>
        {
            SystemEvents.DisplaySettingsChanged += DisplayChanged;
            timer.Start();
            Connect();
        };
        Closing += (_, _) =>
        {
            closed = true;
            timer.Stop();
            SystemEvents.DisplaySettingsChanged -= DisplayChanged;
            if (app.Config.Smoke is null) layout.Save();
            DropView();
        };
    }

    private void DisplayChanged(object? sender, EventArgs args) => Dispatcher.InvokeAsync(() =>
    {
        if (closed) return;
        MoveDisplay.Visibility = Screen.AllScreens.Length > 1 ? Visibility.Visible : Visibility.Collapsed;
        layout.SwitchDisplay(false);
    });

    private void OnKey(object sender, KeyEventArgs e)
    {
        if (e.Key == Key.F11 || (layout.Fullscreen && e.Key == Key.Escape))
        {
            if (!e.IsRepeat) ToggleFull();
            e.Handled = true;
        }
        else if (e.Key == Key.W && Keyboard.Modifiers == (ModifierKeys.Control | ModifierKeys.Shift))
        {
            if (!e.IsRepeat) ShowOther();
            e.Handled = true;
        }
    }

    internal void ChangeProject(Workspace target, string? label)
    {
        // Changing projects is the one intentional break in navigation history.
        // Destroy the previous document and its in-memory state before showing
        // the new project. The independent recorder is untouched.
        DropView();
        project = label;
        SelectPane(target);
        Connect();
    }

    private void SelectPane(Workspace pane)
    {
        role = pane;
        Title = "Al Ain Traffic Study   /   " + (role switch
        {
            Workspace.Wall => "Camera wall", Workspace.Field => "Field controls",
            Workspace.Review => "Review Studio", Workspace.Access => "Access and audit",
            _ => "Projects"
        }) + (project is null ? "" : "   /   " + project);
        foreach (Button button in Panes.Children)
        {
            bool selected = button.Tag as string == role.ToString();
            Selector.SetIsSelected(button, selected);
            AutomationProperties.SetItemStatus(button, selected ? "Current page" : "");
        }
    }

    private void SyncNavigation(WebView2 candidate)
    {
        if (candidate != view || closed) return;
        var browser = candidate.CoreWebView2;
        if (app.Gateway.Route(browser.Source) is { } page && role != page) SelectPane(page);
        Back.IsEnabled = browser.CanGoBack;
        Forward.IsEnabled = browser.CanGoForward;
    }

    internal void History(bool forward)
    {
        if (!LoadedPage || !app.Gateway.Verified || Browser is not { } browser) return;
        if (forward && browser.CanGoForward) browser.GoForward();
        if (!forward && browser.CanGoBack) browser.GoBack();
    }

    private void FollowHistory(object sender, RoutedEventArgs e) => History(sender == Forward);

    internal async void Navigate(Workspace target)
    {
        var candidate = view;
        var gateway = app.Gateway;
        if (closed || !LoadedPage || candidate is null || !gateway.Verified) return;
        if (IsActive) candidate.Focus();
        if (target == role) return;
        try
        {
            // The installed SPA cancels this event to handle navigation without
            // reloading the document. Only a native enum name goes into script.
            string name = target.ToString().ToLowerInvariant();
            string unhandled = await candidate.CoreWebView2.ExecuteScriptAsync(
                "window.dispatchEvent(new CustomEvent('al-ain:navigate',{cancelable:true,detail:'" + name + "'}))");
            if (candidate != view || closed || !gateway.Verified) return;
            if (unhandled == "true") candidate.CoreWebView2.Navigate(gateway.Page(target));
        }
        catch (Exception) { Recover(candidate); }
    }

    private void ShowOther() => Navigate(role == Workspace.Wall ? Workspace.Field : Workspace.Wall);
    private void OpenPane(object sender, RoutedEventArgs e)
    {
        if (sender is System.Windows.Controls.Button { Tag: string name }
            && Enum.TryParse<Workspace>(name, out var target)) Navigate(target);
    }
    private void NextDisplay(object sender, RoutedEventArgs e) => layout.SwitchDisplay(true);
    private void FullScreen(object sender, RoutedEventArgs e) => ToggleFull();
    private void Reconnect(object sender, RoutedEventArgs e) => Connect();

    internal bool IsFullscreen => layout.Fullscreen;

    internal void ToggleFull()
    {
        layout.ToggleFullscreen();
        Toolbar.Visibility = layout.Fullscreen ? Visibility.Collapsed : Visibility.Visible;
    }

    private void DropView()
    {
        LoadedPage = false;
        Panes.IsEnabled = Back.IsEnabled = Forward.IsEnabled = false;
        Surface.Visibility = Visibility.Hidden;
        var old = view;
        view = null;
        Surface.Children.Clear();
        old?.Dispose();
    }

    private void Unavailable(string reason, string details)
    {
        DropView();
        Reason.Text = reason;
        Details.Text = details;
        Retry.Visibility = Visibility.Visible;
        Connection.Text = "Disconnected";
        Connection.Foreground = Signal.Fill = Brushes.Wheat;
    }

    private async void Connect()
    {
        var gateway = app.Gateway;
        if (closed || connecting == gateway) return;
        connecting = gateway;
        try
        {
            bool ok = await gateway.ProbeAsync();
            if (closed || gateway != app.Gateway) return;
            if (!ok)
            {
                Unavailable("Lost connection to the workspace",
                    "Recording status is unknown. Retrying automatically. If this persists, close the app and reopen the desktop launcher. Verify field status before issuing commands.");
                return;
            }
            if (view is not null) return;
            Retry.Visibility = Visibility.Collapsed;
            Connection.Text = "Loading";
            Connection.Foreground = Signal.Fill = Brushes.LightSteelBlue;
            Reason.Text = "Opening the local workspace";
            Details.Text = "Connecting to the display engine.";
            var candidate = new WebView2
            {
                CreationProperties = new CoreWebView2CreationProperties
                {
                    UserDataFolder = System.IO.Path.Combine(app.Profile, "WebView2"),
                    AreBrowserExtensionsEnabled = false,
                    IsInPrivateModeEnabled = true
                },
                DefaultBackgroundColor = System.Drawing.Color.FromArgb(13, 21, 32)
            };
            view = candidate;
            Surface.Children.Add(candidate);
            await candidate.EnsureCoreWebView2Async();
            if (closed || candidate != view) return;
            candidate.AllowExternalDrop = false;
            var core = candidate.CoreWebView2;
            gateway.Restrict(core);
            core.NavigationStarting += (_, args) =>
            {
                if (!gateway.Verified || candidate != view || gateway.Route(args.Uri) is null)
                    args.Cancel = true;
            };
            core.SourceChanged += (_, _) => SyncNavigation(candidate);
            core.HistoryChanged += (_, _) => SyncNavigation(candidate);
            core.NewWindowRequested += (_, args) =>
            {
                args.Handled = true;
                if (gateway.Verified && candidate == view && gateway.Route(args.Uri) is { } target)
                    Dispatcher.InvokeAsync(() => { if (candidate == view) Navigate(target); });
            };
            core.ProcessFailed += (_, args) =>
            {
                if (args.ProcessFailedKind is CoreWebView2ProcessFailedKind.BrowserProcessExited
                    or CoreWebView2ProcessFailedKind.RenderProcessExited)
                    Recover(candidate);
            };
            core.NavigationCompleted += (_, args) =>
            {
                if (candidate != view || closed) return;
                if (!args.IsSuccess || args.HttpStatusCode >= 400)
                {
                    if (args.WebErrorStatus != CoreWebView2WebErrorStatus.OperationCanceled) Recover(candidate);
                    return;
                }
                LoadedPage = Panes.IsEnabled = true;
                SyncNavigation(candidate);
                Surface.Visibility = Visibility.Visible;
                Connection.Text = "Connected";
                Connection.Foreground = Signal.Fill = Brushes.Turquoise;
                Reason.Text = "Connected";
                if (IsActive) candidate.Focus();
            };
            core.Navigate(gateway.Page(role));
        }
        catch (WebView2RuntimeNotFoundException)
        {
            if (closed || gateway != app.Gateway) return;
            Unavailable("WebView2 runtime unavailable", "Install Microsoft Edge WebView2 Evergreen Runtime, then retry.");
            timer.Stop();
        }
        catch (Exception)
        {
            if (!closed && gateway == app.Gateway)
                Unavailable("Could not open the display", "Check WebView2 and the local launcher's status. Retrying automatically.");
        }
        finally { if (connecting == gateway) connecting = null; }
    }

    private void Recover(WebView2 previous)
    {
        // Leave the WebView2 callback before releasing COM resources.
        Dispatcher.InvokeAsync(() =>
        {
            if (!closed && previous == view)
                Unavailable("Reconnecting the display", "The recorder runs independently. Check each camera when the workspace returns.");
        });
    }
}
