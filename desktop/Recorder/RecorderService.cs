using System.ServiceProcess;

namespace AlAin.Recorder;

internal sealed class RecorderService : ServiceBase
{
    public const string Name = "AlAinTrafficRecorder";
    private readonly string _root, _home;
    private readonly CancellationTokenSource _stop = new();
    private Task<int>? _host;

    public RecorderService(string root, string home)
    {
        ServiceName = Name;
        CanStop = CanShutdown = true;
        AutoLog = false;
        _root = root;
        _home = home;
    }

    protected override void OnStart(string[] args)
    {
        var ready = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        _host = Task.Run(() => Program.Supervise(_root, _home, true, _stop.Token, () => ready.TrySetResult()));
        while (Task.WaitAny([ready.Task, _host], 4_000) < 0)
            RequestAdditionalTime(15_000);
        if (!ready.Task.IsCompletedSuccessfully || _host.IsCompleted)
        {
            ExitCode = 1067; // ERROR_PROCESS_ABORTED
            throw new InvalidOperationException("Recorder failed to start.");
        }
        // A failed child must never leave SCM reporting a running service.
        _ = _host.ContinueWith(result =>
        {
            if (_stop.IsCancellationRequested) return;
            if (!result.IsCompletedSuccessfully || result.Result != 0) ExitCode = 1067;
            Stop();
        }, TaskScheduler.Default);
    }

    protected override void OnShutdown() => Drain(shutdown: true);
    protected override void OnStop() => Drain(shutdown: false);

    private void Drain(bool shutdown)
    {
        _stop.Cancel();
        if (_host is null) return;
        // Shutdown callbacks have no pending SCM status for RequestAdditionalTime.
        while (!_host.IsCompleted)
        {
            if (!shutdown) RequestAdditionalTime(15_000);
            Task.WaitAny([_host], 5_000);
        }
        if (!_host.IsCompletedSuccessfully || _host.Result != 0) ExitCode = 1067;
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing)
        {
            _stop.Cancel();
            _stop.Dispose();
        }
        base.Dispose(disposing);
    }
}
