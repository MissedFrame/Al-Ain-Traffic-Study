using System.Diagnostics;
using System.Text.Json;

namespace AlAin.Setup;

internal static class Program
{
    [STAThread]
    static int Main(string[] args)
    {
        bool silent = args.Contains("--isolated-root");
        try
        {
            if (!Environment.Is64BitOperatingSystem) throw new PlatformNotSupportedException("Windows x64 required.");
            if (silent && (args.Length != 3 || args[1] != "--isolated-root" || !Path.IsPathFullyQualified(args[2])))
                throw new ArgumentException("Supply one action and an absolute isolated destination.");
            bool installed = Path.GetFileName(Installation.Exe).Equals("AlAin.Workstation.exe", StringComparison.OrdinalIgnoreCase);
            string location = silent ? args[2] : installed ? AppContext.BaseDirectory :
                Installation.DriveD ? @"D:\AlAinStudy" :
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"AlAinStudy");
            if (Installation.DriveD && !string.Equals(Path.GetPathRoot(location), @"D:\", StringComparison.OrdinalIgnoreCase))
                throw new IOException("This release requires a local installation on drive D.");
            var setup = new Installation(location, silent || Installation.DriveD);
            if (silent)
            {
                switch (args[0])
                {
                    case "--install": setup.Install(new Progress<string>(Console.WriteLine)); break;
                    case "--rollback": setup.Rollback(); break;
                    default: throw new ArgumentException("Expected --install or --rollback.");
                }
                return 0;
            }
            if (args is ["--launch", var pane]) { setup.Launch(pane); return 0; }
            ApplicationConfiguration.Initialize();
            Application.Run(new SetupForm(setup, installed));
            return 0;
        }
        catch (Exception e)
        {
            if (silent) Console.Error.WriteLine(e.ToString());
            else MessageBox.Show(e.Message,"Al Ain Traffic Study",MessageBoxButtons.OK,MessageBoxIcon.Warning);
            return 1;
        }
    }
}

internal sealed class SetupForm : Form
{
    private readonly Installation setup;
    private readonly Label status, current;
    private readonly FlowLayoutPanel actions;
    private readonly ProgressBar progress;
    private bool busy;

    public SetupForm(Installation installation, bool maintenance)
    {
        setup = installation;
        Text = "Al Ain Traffic Study  /  " + (maintenance ? "Maintenance" : "Windows setup");
        StartPosition = FormStartPosition.CenterScreen;
        BackColor = Color.FromArgb(13,26,40);
        ForeColor = Color.WhiteSmoke;
        Font = new Font("Segoe UI", 10);
        int extra = maintenance ? 52 : 0;
        ClientSize = new Size(676,526 + extra);
        MinimumSize = new Size(660,540 + extra);
        AutoScroll = true;
        var title = LabelAt("Al Ain Traffic Study",24,42);
        title.Font = new Font("Segoe UI",22,FontStyle.Bold);
        current = LabelAt("",78,54);
        current.ForeColor = Color.Turquoise;
        LabelAt(maintenance ?
            "Keep backups private. Check both streams before recording. Start recording separately, run the monitor and assess both reports together." :
            "The offline installer checks both packages and stages a new version before switching. Your projects and recordings stay in the shared data folder.",142,70);
        actions = new FlowLayoutPanel { Left=22, Top=218, Size=new Size(628,150 + extra), AutoScroll=true };
        Controls.Add(actions);
        if (!maintenance)
            Add("Install, update or repair", () => Execute(() => setup.Install(new Progress<string>(s =>
                BeginInvoke(() => status!.Text=s))), "Installation complete. Open Accounts and audit first on a new workstation."));
        Add("Open workstation", () => { setup.Launch("wall"); return Task.CompletedTask; });
        Add("Accounts and audit", () => { setup.Launch("access"); return Task.CompletedTask; });
        if (maintenance)
        {
            Add("Create backup", () => Tool("create"));
            Add("Verify backup", () => Tool("verify"));
            Add("Restore a copy", () => Tool("restore"));
            Add("Camera preflight", () => Tool("preflight"));
            Add("Dual-stream check", () => Tool("probe"));
            Add("24-hour monitor", () => Tool("watch"));
            Add("Assess reports", () => Tool("assess"));
        }
        Add("Roll back", async () => {
            if (MessageBox.Show("Switch to the previous program files? The data folder will stay as it is.",
                Text, MessageBoxButtons.YesNo, MessageBoxIcon.Question) == DialogResult.Yes)
                await Execute(setup.Rollback, "Previous version activated.");
        });
        progress = new ProgressBar { Left=26,Top=382 + extra,Width=616,Height=6, Visible=false,Style=ProgressBarStyle.Marquee };
        Controls.Add(progress);
        status = LabelAt("Close installed windows and stop active recorders before updating or rolling back.",404 + extra,110);
        UpdateInfo();
        FormClosing += (_,e) => { if (busy) e.Cancel = true; };
    }

    private Label LabelAt(string text,int top,int height)
    {
        var item = new Label { Left=26, Top=top, Width=616, Height=height, Text=text, UseMnemonic=false };
        Controls.Add(item);
        return item;
    }

    private void UpdateInfo() => current.Text =
        $"Setup {Installation.Version}     •     Active build   {setup.State?.Current ?? "None"}\n{setup.Root}";

    private void Add(string text, Func<Task> action)
    {
        var button = new Button { Text=text, Height=40, Width=196, FlatStyle=FlatStyle.Flat,
            BackColor=Color.FromArgb(28,53,72), ForeColor=Color.White, Margin=new Padding(4) };
        button.FlatAppearance.BorderColor = Color.FromArgb(65,102,123);
        button.Click += async (_,_) =>
        {
            try { await action(); }
            catch(Exception e) { status.Text=e.Message; }
        };
        actions.Controls.Add(button);
    }

    private async Task Execute(Action action,string done)
    {
        busy = progress.Visible = true;
        actions.Enabled = false;
        status.Text = "Working…";
        try { await Task.Run(action); UpdateInfo(); status.Text = done; }
        finally { busy = progress.Visible = false; actions.Enabled = true; }
    }

    private string? Folder(string description)
    {
        using var dialog = new FolderBrowserDialog { Description=description, UseDescriptionForTitle=true,
            InitialDirectory=setup.Data, ShowNewFolderButton=true };
        return dialog.ShowDialog(this) == DialogResult.OK ? dialog.SelectedPath : null;
    }

    private string? Evidence(string description, string directory)
    {
        using var dialog = new OpenFileDialog { Title=description, Filter="JSON report (*.json)|*.json",
            InitialDirectory=directory, CheckFileExists=true, RestoreDirectory=true };
        return dialog.ShowDialog(this) == DialogResult.OK ? dialog.FileName : null;
    }

    private static string Summary(string action, string report)
    {
        using var data = JsonDocument.Parse(File.ReadAllBytes(report));
        var result = data.RootElement;
        string Label(string key) => result.GetProperty(key).GetBoolean() ? "passed" : "failed";
        string scope = result.GetProperty("physical_confirmed").GetBoolean() ? "Confirmed field cameras" :
            result.GetProperty("source").GetString() == "simulation" ? "Simulation" : "Unconfirmed sources";
        if (action == "probe")
            return $"{scope}. Stream check {Label("streams_passed")}. Readiness check {Label("ready_for_watch")}.";
        if (action == "watch")
            return $"{scope}. Capture {Label("capture_passed")}. Live analysis {Label("live_analysis_passed")}. Select Assess reports for the final result.";
        string day = result.GetProperty("qualified_24h_live").GetBoolean() ? "24-hour live check passed." :
            result.GetProperty("qualified_24h_capture").GetBoolean() ? "24-hour capture only." :
            "No physical 24-hour pass.";
        return $"{scope}. Capture {Label("capture_passed")}. Live analysis {Label("live_analysis_passed")}. {day}";
    }

    private async Task Tool(string action)
    {
        string? source = action switch
        {
            "create" => setup.Data,
            "verify" or "restore" => Folder("Select the backup folder"),
            _ => Folder("Select the campaign folder containing cameras.json")
        };
        if (source == null) return;
        var options = new List<string> { action, source };
        if (action == "assess")
        {
            string? probe = Evidence("Select the dual-stream check report",setup.Data);
            if (probe == null) return;
            string? watch = Evidence("Select the completed monitor report",Path.GetDirectoryName(probe)!);
            if (watch == null || watch.Equals(probe,StringComparison.OrdinalIgnoreCase)) return;
            options.AddRange([probe,watch]);
        }
        string? parent = action=="verify" ? setup.Root : Folder("Select a private local destination folder");
        if (parent == null) return;
        string target = Path.Combine(parent,action + "-" + DateTime.Now.ToString("yyyyMMdd-HHmmss") +
            (action is "preflight" or "watch" or "probe" or "assess" ? ".json" : ""));
        options.Insert(2,target);
        if (action is "probe" or "watch" or "assess" or "preflight")
        {
            if (options.Skip(1).Any(path => path.StartsWith(@"\\") ||
                new DriveInfo(Path.GetPathRoot(path)!).DriveType == DriveType.Network))
                throw new IOException("Choose local campaign and report files.");
            if (File.Exists(target)) throw new IOException("Report already exists. Choose a fresh destination.");
        }
        if (action is "probe" or "watch")
        {
            string mode = action == "probe" ?
                "This opens both video streams on each configured camera. Choose No for a loopback simulation only." :
                "This observes an existing recording for 24 hours. Choose No for an unconfirmed observation.";
            var choice = MessageBox.Show(this, mode + "\n\n" + source +
                "\n\nChoose Yes only if you have verified that every configured stream is an authorized physical camera on site.",
                Text, MessageBoxButtons.YesNoCancel, MessageBoxIcon.Question, MessageBoxDefaultButton.Button3);
            if (choice == DialogResult.Cancel) return;
            if (choice == DialogResult.Yes) options.Add("--physical-confirmed");
            if (action == "probe" && choice == DialogResult.No &&
                MessageBox.Show(this,"Connect to the configured loopback simulator now?",Text,
                    MessageBoxButtons.YesNo,MessageBoxIcon.Question,MessageBoxDefaultButton.Button2) != DialogResult.Yes)
                return;
        }
        string release = setup.Current;
        string? summary = null;
        await Execute(() => {
            var info = Installation.Command(release,false,"workstation-tools.py",options.ToArray());
            info.RedirectStandardError = true;
            info.RedirectStandardOutput = true;
            using var child = Process.Start(info)!;
            var error = child.StandardError.ReadToEndAsync();
            var output = child.StandardOutput.ReadToEndAsync();
            child.WaitForExit();
            Task.WaitAll(error,output);
            if ((action is "probe" or "watch" or "assess") && child.ExitCode is 0 or 1 && File.Exists(target))
                summary = Summary(action,target);
            if (child.ExitCode != 0)
                throw new InvalidOperationException(summary != null ? summary + "\n" + target :
                    child.ExitCode == 1 && File.Exists(target) ? "Checks did not pass. See " + target :
                    "Action failed. " + error.Result.Trim());
        }, action == "verify" ? "Backup integrity verified." : "Completed. See " + target);
        if (summary != null) status.Text = summary + "\n" + target;
    }
}
