using System.Diagnostics;

namespace AlAin.Recorder;

/// <summary>
/// A short-lived file advertises one host generation. Status probes require
/// a live writer, so even a marker left on disk after power loss is inert.
/// User-session stop commands go to an unnamed-by-path, owner-only event.
/// </summary>
internal sealed class Readiness : IDisposable
{
    private const string Prefix = "desktop-ready-";
    private static readonly NamedWaitHandleOptions Options = new() { CurrentUserOnly = true, CurrentSessionOnly = true };
    private readonly string _path;
    private readonly EventWaitHandle? _stop;
    private FileStream? _marker;
    internal bool StopRequested => _stop?.WaitOne(0) == true;

    public Readiness(string home, bool scm)
    {
        var id = Guid.NewGuid().ToString("N");
        _path = Path.Combine(home, $"{Prefix}{id}.{(scm ? "service" : "run")}");
        if (!scm)
        {
            _stop = new EventWaitHandle(false, EventResetMode.ManualReset, EventName(id), Options);
        }
    }

    private static string EventName(string id) => "AlAin.Recorder.Stop." + id;

    internal void Publish()
    {
        _marker = new FileStream(_path, FileMode.CreateNew, FileAccess.Write,
            FileShare.Read | FileShare.Delete, 1, FileOptions.DeleteOnClose);
    }

    private static bool IsLive(string path)
    {
        if (!File.Exists(path) || File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint)) return false;
        try
        {
            // A running host holds the file open for writing.
            using var probe = File.Open(path, FileMode.Open, FileAccess.Read, FileShare.Read | FileShare.Delete);
            return false;
        }
        catch (IOException ex) when ((ex.HResult & 0xffff) == 32) // ERROR_SHARING_VIOLATION
        {
            return true;
        }
        catch (FileNotFoundException) { return false; }
    }

    internal static int Query(string home, bool stop)
    {
        foreach (var path in Directory.EnumerateFiles(home, $"{Prefix}*.*"))
        {
            var id = Path.GetFileNameWithoutExtension(path)[Prefix.Length..];
            var mode = Path.GetExtension(path);
            if (!Guid.TryParseExact(id, "N", out _) || mode is not (".run" or ".service") || !IsLive(path))
                continue;
            if (!stop)
            {
                Console.WriteLine($"Recorder ready ({mode[1..]}). Check individual camera health in the workspace.");
                return 0;
            }
            if (mode == ".service")
            {
                Console.Error.WriteLine($"Use Stop-Service {RecorderService.Name} to stop the Windows service.");
                return 1;
            }

            if (!EventWaitHandle.TryOpenExisting(EventName(id), Options, out var handle))
            {
                Console.Error.WriteLine("Stop the recorder from its original Windows user session.");
                return 1;
            }
            using (handle) handle.Set();
            var elapsed = Stopwatch.StartNew();
            while (IsLive(path))
            {
                if (elapsed.Elapsed > TimeSpan.FromSeconds(95)) return 1;
                Thread.Sleep(200);
            }
            Console.WriteLine("Recorder host exited. Verify archive and camera status in the workspace.");
            return 0;
        }
        Console.Error.WriteLine("No ready desktop recorder for this field directory.");
        return 1;
    }

    public void Dispose()
    {
        _marker?.Dispose();
        _stop?.Dispose();
    }
}
