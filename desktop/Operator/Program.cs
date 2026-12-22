using System;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Threading.Tasks;
using System.Windows;

namespace AlAin.Operator;

internal enum Workspace { Wall, Field, Review, Projects, Access }

internal sealed class Options
{
    public int Port { get; private set; }
    public Workspace Start { get; private set; } = Workspace.Wall;
    public string? Project { get; private set; }
    public bool ExerciseOverlays { get; private set; }
    public bool ExerciseStudio { get; private set; }
    public string? Smoke { get; private set; }
    public int Timeout { get; private set; } = 60;
    public int Cameras { get; private set; }
    public int Previews { get; private set; }
    public bool ExerciseFocus { get; private set; }
    public bool ExerciseWindows { get; private set; }
    public bool Switchable { get; private set; }

    public static Options Parse(string[] args)
    {
        var config = new Options();
        for (int i = 0; i < args.Length; i++)
        {
            string Next() => ++i < args.Length ? args[i] : throw new ArgumentException();
            int Number(int min, int max) => int.TryParse(Next(), out int n) && n >= min && n <= max ? n : throw new ArgumentException();
            switch (args[i])
            {
                case "--port": config.Port = Number(1, 65535); break;
                case "--dashboard":
                case "--field": config.Start = Workspace.Field; break;
                case "--review": config.Start = Workspace.Review; break;
                case "--projects": config.Start = Workspace.Projects; break;
                case "--access": config.Start = Workspace.Access; break;
                case "--project": config.Project = Next(); break;
                case "--exercise-overlays": config.ExerciseOverlays = true; break;
                case "--exercise-studio": config.ExerciseStudio = true; break;
                case "--smoke": config.Smoke = Path.GetFullPath(Next()); break;
                case "--timeout": config.Timeout = Number(1, 600); break;
                case "--expect-cameras": config.Cameras = Number(0, 100); break;
                case "--expect-previews": config.Previews = Number(0, 100); break;
                case "--exercise-focus": config.ExerciseFocus = true; break;
                case "--exercise-windows": config.ExerciseWindows = true; break;
                case "--switchable": config.Switchable = true; break;
                default: throw new ArgumentException();
            }
        }
        if (config.Port == 0 || (config.ExerciseOverlays && !config.ExerciseStudio)
            || (config.ExerciseStudio && (config.Start != Workspace.Review || config.Smoke is null))
            || ((config.ExerciseFocus || config.ExerciseWindows)
                && (config.Start != Workspace.Wall || config.Smoke is null))
            || (config.Smoke != null && (!config.Smoke.EndsWith(".json", StringComparison.OrdinalIgnoreCase)
                || File.Exists(config.Smoke)))) throw new ArgumentException();
        return config;
    }
}

internal sealed class Program : Application
{
    public OwnerGateway Gateway { get; private set; }
    public readonly Options Config;
    public readonly string Profile;

    [STAThread]
    public static int Main(string[] args)
    {
        try
        {
            if (args.Length == 1 && args[0] == "--self-test") return Checks.Run();
            var config = Options.Parse(args);
            // Never accept owner credentials on the command line, in a URL or from the environment.
            if (!Console.IsInputRedirected || config.Switchable && !Console.IsOutputRedirected)
                throw new ArgumentException();
            string? token = Console.ReadLine();
            if (token is not { Length: 64 } || !token.All(char.IsAsciiHexDigit)) throw new ArgumentException();
            return new Program(config, token).Run();
        }
        catch (Exception)
        {
            if (!args.Contains("--smoke"))
                MessageBox.Show("Start the operator workspace from the Windows desktop launcher. " +
                    "It creates a private connection to the local dashboard.", "Al Ain Traffic Study",
                    MessageBoxButton.OK, MessageBoxImage.Warning);
            return 2;
        }
    }

    private Program(Options config, string token)
    {
        Config = config;
        Gateway = new OwnerGateway(config.Port, token);
        var marker = Path.Combine(AppContext.BaseDirectory, ".portable");
        bool portable = config.Smoke is null && File.Exists(marker)
            && (File.GetAttributes(marker) & (FileAttributes.Directory | FileAttributes.ReparsePoint | FileAttributes.Device)) == 0;
        Profile = config.Smoke is not null
            ? Path.Combine(Path.GetDirectoryName(config.Smoke)!, "smoke-profile-" + Guid.NewGuid().ToString("N"))
            : portable ? Path.Combine(AppContext.BaseDirectory, "UserData")
                : Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "AlAinTrafficStudy", "Operator");
        Directory.CreateDirectory(Profile);
        if (portable)
        {
            var web = Path.Combine(Profile, "WebView2");
            if ((File.GetAttributes(Profile) & FileAttributes.ReparsePoint) != 0
                || Directory.Exists(web) && (File.GetAttributes(web) & FileAttributes.ReparsePoint) != 0)
                throw new IOException("The portable profile must be local.");
        }
        ShutdownMode = ShutdownMode.OnMainWindowClose;
    }

    protected override void OnStartup(StartupEventArgs e)
    {
        base.OnStartup(e);
        var first = new OperatorWindow(this, Config.Start);
        MainWindow = first;
        first.Show();
        if (Config.Switchable) ListenForProjects(first);
        if (Config.Smoke is not null) RunSmoke(first);
    }

    private async void RunSmoke(OperatorWindow first)
    {
        var check = new SmokeCheck(this, first);
        int code;
        try { code = await check.RunAsync().WaitAsync(TimeSpan.FromSeconds(Config.Timeout)); }
        catch (TimeoutException) { code = check.Connected ? 1 : 3; }
        catch (Exception) { code = 1; }
        try { check.Report(code); }
        catch (Exception) { code = 1; }
        Shutdown(code);
    }

    // This is the launcher's private, inherited standard-input pipe. The
    // browser never sees the token, makes a switch request here or names a port.
    private async void ListenForProjects(OperatorWindow window)
    {
        try
        {
            // Console.In.ReadLineAsync can block synchronously. Never tie the
            // UI thread or application shutdown to the launcher's next line.
            while (await Task.Run(Console.ReadLine) is { } line)
            {
                int port = 0;
                bool ready = false;
                if (ReadSelection(line, out port, out var token, out var role, out var project))
                {
                    var candidate = new OwnerGateway(port, token);
                    if (await candidate.ProbeAsync() && !Dispatcher.HasShutdownStarted && window.IsLoaded)
                    {
                        var previous = Gateway;
                        Gateway = candidate;
                        window.ChangeProject(role, project);
                        previous.Dispose();
                        ready = true;
                    }
                    else candidate.Dispose();
                }
                Console.WriteLine((ready ? "ready:" : "failed:") + port);
                Console.Out.Flush();
            }
        }
        catch (IOException) { /* The launcher closed its pipe. The readiness probe still gates access. */ }
    }

    internal static bool ReadSelection(string line, out int port, out string token, out Workspace role, out string? project)
    {
        port = 0;
        token = "";
        role = default;
        project = null;
        try
        {
            if (line.Length > 4096) return false;
            using var message = JsonDocument.Parse(line);
            var data = message.RootElement;
            if (!data.TryGetProperty("port", out var value) || !value.TryGetInt32(out port)
                || port is < 1 or > 65535 || !data.TryGetProperty("token", out value)
                || value.GetString() is not { Length: 64 } key || !key.All(char.IsAsciiHexDigit)
                || !data.TryGetProperty("workspace", out value) || value.GetString() is not { } route
                || !Enum.TryParse(route, true, out role) || role.ToString().ToLowerInvariant() != route
                || !Enum.IsDefined(role)) return false;
            if (data.TryGetProperty("project", out value))
            {
                project = value.GetString();
                if (project is { Length: > 128 } || project?.Any(char.IsControl) == true) return false;
            }
            token = key;
            return true;
        }
        catch (Exception e) when (e is JsonException or InvalidOperationException or FormatException)
        {
            return false;
        }
    }

    protected override void OnExit(ExitEventArgs e)
    {
        Gateway.Dispose();
        base.OnExit(e);
    }
}
