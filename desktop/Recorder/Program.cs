using System.Diagnostics;
using ServiceBase = System.ServiceProcess.ServiceBase;

namespace AlAin.Recorder;

internal static class Program
{
    private const string Usage = """
        AlAin.Recorder run|service|check|status|stop --root <project directory> --home <field directory>
        Use absolute local paths. Running starts the field manager. Recording requires operator control.
        """;

    public static int Main(string[] args)
    {
        if (args.Length != 5 || args[1] != "--root" || args[3] != "--home")
        {
            Console.Error.WriteLine(Usage);
            return 2;
        }

        try
        {
            var root = LocalDirectory(args[2]);
            var home = LocalDirectory(args[4]);
            switch (args[0])
            {
                case "status":
                case "stop":
                    return Readiness.Query(home, args[0] == "stop");
                case "check":
                    using (var check = Python(root, home, check: true))
                    {
                        check.WaitForExit();
                        return check.ExitCode;
                    }
                case "service":
                    using (var service = new RecorderService(root, home))
                    {
                        ServiceBase.Run(service);
                        return service.ExitCode;
                    }
                case "run":
                    using (var stop = new CancellationTokenSource())
                    {
                        Console.CancelKeyPress += (_, e) => { e.Cancel = true; stop.Cancel(); };
                        return Supervise(root, home, false, stop.Token, () => Console.WriteLine(
                            "Field service ready. Recording and schedules require explicit operator control."));
                    }
                default:
                    Console.Error.WriteLine(Usage);
                    return 2;
            }
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine($"Recorder unavailable ({ex.GetType().Name}). Check paths, ownership and access.");
            return 1;
        }
    }

    private static string LocalDirectory(string path)
    {
        if (!Path.IsPathFullyQualified(path) || path.StartsWith(@"\\") || path.StartsWith("//"))
            throw new ArgumentException("A local absolute directory is required.");
        var dir = new DirectoryInfo(path);
        if (dir.Parent == null || !dir.Exists || dir.FullName.StartsWith(@"\\"))
            throw new DirectoryNotFoundException();
        for (var parent = dir; parent != null; parent = parent.Parent)
            if (parent.Attributes.HasFlag(FileAttributes.ReparsePoint))
                throw new ArgumentException("Choose an unlinked directory.");
        return dir.FullName;
    }

    private static Process Python(string root, string home, bool check)
    {
        var info = new ProcessStartInfo
        {
            FileName = Path.Combine(root, @".toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"),
            WorkingDirectory = root,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = !check,
            RedirectStandardOutput = !check,
            RedirectStandardError = !check,
            ArgumentList =
            {
                "-I", "-S", "-u", Path.Combine(root, @"scripts\run-python.py"),
                "--venv", Path.Combine(root, @"backend\.venv"), "--",
                Path.Combine(root, @"scripts\field-cameras.py"), check ? "--check" : "--supervised"
            }
        };
        info.Environment["ALAIN_FIELD_HOME"] = home;
        return Process.Start(info) ?? throw new InvalidOperationException("Could not start recorder.");
    }

    internal static int Supervise(string root, string home, bool scm, CancellationToken stop, Action ready)
    {
        // This lock only coordinates supervisors. field_service retains its own
        // owner.lock for compatibility with the standalone VS Code task.
        using var lease = new FileStream(Path.Combine(home, "desktop-recorder.lock"),
            FileMode.OpenOrCreate, FileAccess.Read, FileShare.None);
        using var state = new Readiness(home, scm);
        using var started = new ManualResetEventSlim();
        using var child = Python(root, home, check: false);
        var draining = false;
        var announced = false;
        var elapsed = Stopwatch.StartNew();
        try
        {
            child.OutputDataReceived += (_, e) =>
            {
                if (e.Data?.StartsWith("Field service ready.", StringComparison.Ordinal) == true)
                    started.Set();
            };
            // Keep camera URLs, command lines and arbitrary exception text out of host logs.
            child.ErrorDataReceived += (_, e) =>
            {
                if (e.Data != null && !scm)
                    Console.Error.WriteLine("Recorder reported a diagnostic. Check Field cameras and archive health.");
            };
            child.BeginOutputReadLine();
            child.BeginErrorReadLine();
            while (!child.WaitForExit(150))
            {
                if (stop.IsCancellationRequested || state.StopRequested)
                {
                    draining = true;
                    break;
                }
                if (!announced && started.IsSet)
                {
                    state.Publish();
                    ready();
                    announced = true;
                }
                if (!announced && elapsed.Elapsed > TimeSpan.FromMinutes(2))
                    throw new TimeoutException("Recorder did not finish initializing.");
            }
        }
        finally
        {
            // Closing this individual pipe cannot stop a replacement or a manually
            // launched recorder. The OS closes it on supervisor failure too.
            child.StandardInput.Close();
            if (!child.WaitForExit(90_000))
            {
                // An explicit stop has been pending for 90s. Contain only this child tree.
                if (!child.HasExited) child.Kill(entireProcessTree: true);
                child.WaitForExit();
                throw new TimeoutException("Recorder did not finish draining. Review archive continuity.");
            }
            child.WaitForExit(); // Wait for asynchronous stdout/stderr callbacks.
        }
        if (child.ExitCode != 0 || (!announced && !draining))
        {
            if (!scm) Console.Error.WriteLine("Recorder stopped unexpectedly. Check configuration and ownership.");
            return 1;
        }
        return 0;
    }
}
