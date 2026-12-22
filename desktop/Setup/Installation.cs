using System.Diagnostics;
using System.IO.Compression;
using System.Reflection;
using System.Security.Cryptography;
using System.Text.Json;

namespace AlAin.Setup;

internal sealed record Releases(string Current, string? Previous);

internal sealed class Installation(string root, bool isolated)
{
    public readonly string Root = Path.GetFullPath(root);
    public static readonly string Exe = Environment.ProcessPath!;
    private static readonly string Package = Path.GetDirectoryName(Exe)!;
    private static readonly string Python = Path.Combine(".toolchain", "python", "cpython-3.12-windows-x86_64-none");
    private static readonly Assembly Assembly = typeof(Installation).Assembly;
    public static bool DriveD => Assembly.GetCustomAttributes<AssemblyMetadataAttribute>()
        .Any(a => a.Key == "DriveD" && a.Value == "true");
    public static readonly string Version = Assembly.GetName().Version!.ToString(3);
    private string Versions => Path.Combine(Root, "versions");
    private string Active => Path.Combine(Root, "active.json");
    private string Launcher => Path.Combine(Root, "AlAin.Workstation.exe");
    public string Data => Path.Combine(Root, "data");
    public Releases? State => File.Exists(Active) ? JsonSerializer.Deserialize<Releases>(File.ReadAllText(Active))
        ?? throw new InvalidDataException("Invalid installation record.") : null;
    public string Current => Release(State?.Current ?? throw new InvalidOperationException("Install the workstation first."));

    private static string Metadata(string key) =>
        Assembly.GetCustomAttributes<AssemblyMetadataAttribute>().Single(a => a.Key == key).Value ?? "";

    private static void Local(string path)
    {
        if (path.StartsWith(@"\\") || new DriveInfo(Path.GetPathRoot(path)!).DriveType == DriveType.Network)
            throw new IOException("Choose a local disk.");
        for (var d = new DirectoryInfo(path); d != null; d = d.Parent)
            if (d.Exists && d.Attributes.HasFlag(FileAttributes.ReparsePoint))
                throw new IOException("Select a folder without links or redirected directories.");
    }

    private string Release(string name)
    {
        if (string.IsNullOrWhiteSpace(name) || Path.GetFileName(name) != name || name.Contains("..") || name.Contains(':'))
            throw new IOException("Invalid release name.");
        string folder = Path.Combine(Versions, name);
        Local(folder);
        if (!File.Exists(Path.Combine(folder, ".workstation"))) throw new IOException("Release incomplete. Run setup to repair it.");
        return folder;
    }

    private FileStream Acquire()
    {
        Local(Root);
        if (Directory.Exists(Root) && !File.Exists(Path.Combine(Root, ".alain-install"))
            && Directory.EnumerateFileSystemEntries(Root).Any())
            throw new IOException("Destination contains unrelated files. Choose a new folder.");
        Directory.CreateDirectory(Root);
        var lease = new FileStream(Path.Combine(Root, ".alain-install"), FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
        try
        {
            Local(Versions);
            Local(Data);
            foreach (var name in new[] { "AlAin.Recorder", "AlAin.Operator" })
            foreach (var process in Process.GetProcessesByName(name))
            using (process)
            {
                if (process.MainModule?.FileName?.StartsWith(Versions + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase) == true)
                    throw new IOException("Close the installed windows and gracefully stop its recorders before updating.");
            }
            return lease;
        }
        catch { lease.Dispose(); throw; }
    }

    private static FileStream Checked(string file, string expected)
    {
        var stream = File.Open(Path.Combine(Package,file),FileMode.Open,FileAccess.Read,FileShare.Read);
        try
        {
            if (expected.Length != 64 || !Convert.ToHexString(SHA256.HashData(stream)).Equals(expected, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException(file + " does not match this installer. Keep the release files together.");
            stream.Position = 0;
            return stream;
        }
        catch { stream.Dispose(); throw; }
    }

    private static void Extract(ZipArchive zip, string path, IProgress<string> progress)
    {
        int i = 0;
        foreach (var entry in zip.Entries)
        {
            if (entry.FullName.Contains(':') || entry.FullName.Contains('\\') ||
                entry.FullName.Split('/').Any(x => x is "" or "." or ".."))
                throw new InvalidDataException("Unexpected package entry.");
            string file = Path.GetFullPath(Path.Combine(path,entry.FullName));
            if (!file.StartsWith(path + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("Invalid package path.");
            Directory.CreateDirectory(Path.GetDirectoryName(file)!);
            using (var input = entry.Open())
            using (var output = new FileStream(file,FileMode.CreateNew,FileAccess.Write,FileShare.None))
                input.CopyTo(output);
            if (++i % 500 == 0) progress.Report($"Installing files   {i:N0} / {zip.Entries.Count:N0}");
        }
    }

    private void Activate(Releases state)
    {
        string temp = Active + "." + Guid.NewGuid().ToString("N");
        File.WriteAllText(temp, JsonSerializer.Serialize(state));
        File.Move(temp, Active, true);
    }

    public static ProcessStartInfo Command(string release, bool window, string script, params string[] args)
    {
        var info = new ProcessStartInfo(Path.Combine(release,Python, window ? "pythonw.exe" : "python.exe"))
            { WorkingDirectory = release, UseShellExecute = false, CreateNoWindow = true };
        foreach (var value in new[]{"-I","-S","scripts/run-python.py","--venv","backend/.venv","--","scripts/"+script}.Concat(args))
            info.ArgumentList.Add(value);
        info.Environment.Remove("ALAIN_FIELD_HOME");
        if (DriveD)
        {
            // Keep writable runtime state outside versioned files and survey backups.
            string root = Directory.GetParent(release)!.Parent!.FullName;
            if (!string.Equals(Path.GetPathRoot(root), @"D:\", StringComparison.OrdinalIgnoreCase))
                throw new IOException("The application requires a local D-drive release.");
            string Folder(string name)
            {
                string path = Path.Combine(root, "runtime-state", name);
                Local(path);
                Directory.CreateDirectory(path);
                return path;
            }
            info.Environment["TEMP"] = info.Environment["TMP"] = info.Environment["TMPDIR"] = Folder("temp");
            info.Environment["LOCALAPPDATA"] = Folder("local");
            info.Environment["APPDATA"] = Folder("roaming");
            info.Environment["XDG_CACHE_HOME"] = Folder("cache");
            info.Environment["CUDA_CACHE_PATH"] = Folder("cuda");
            info.Environment["TORCH_HOME"] = Folder("torch");
            info.Environment["YOLO_CONFIG_DIR"] = Folder("yolo");
            info.Environment["HF_HOME"] = Folder("hf");
            info.Environment["NUMBA_CACHE_DIR"] = Folder("numba");
            info.Environment["DOTNET_BUNDLE_EXTRACT_BASE_DIR"] = Folder("dotnet");
            info.Environment["PYTHONDONTWRITEBYTECODE"] = "1";
            info.Environment["PYTHON_DOTENV_DISABLED"] = "1";
        }
        return info;
    }

    private static void Check(string folder)
    {
        var check = Command(folder,false,"workstation-tools.py","check");
        check.RedirectStandardError = true;
        using var child = Process.Start(check)!;
        string error = child.StandardError.ReadToEnd();
        child.WaitForExit();
        if (child.ExitCode != 0) throw new InvalidOperationException("The staged runtime could not start.\n" + error);
        using var test = Process.Start(new ProcessStartInfo(Path.Combine(folder,"output/desktop/Operator/AlAin.Operator.exe"),"--self-test")
            { WorkingDirectory=folder, UseShellExecute=false, CreateNoWindow=true })!;
        if (!test.WaitForExit(30000) || test.ExitCode != 0)
            throw new InvalidOperationException("Check Windows x64 and Microsoft Edge WebView2 Runtime.");
    }

    public void Install(IProgress<string> progress)
    {
        using var lease = Acquire();
        var old = State;
        progress.Report("Checking package integrity…");
        using var main = Checked("Workstation.zip", Metadata("ProgramDigest"));
        using var runtime = Checked("Runtime.zip", Metadata("RuntimeDigest"));
        using var app = new ZipArchive(main);
        using var libs = new ZipArchive(runtime);
        long need = app.Entries.Concat(libs.Entries).Sum(e=>e.Length) + (1L<<30);
        if (new DriveInfo(Path.GetPathRoot(Root)!).AvailableFreeSpace < need)
            throw new IOException($"Free at least {need / 1073741824.0:F1} GiB on the program drive.");
        string name = Version + "-" + Guid.NewGuid().ToString("N")[..8];
        string folder = Path.Combine(Versions,name);
        if (Directory.Exists(folder)) throw new IOException("Choose a new release directory.");
        Directory.CreateDirectory(folder);
        progress.Report("Installing the offline analysis runtime…");
        Extract(libs,folder,progress);
        Extract(app,folder,progress);
        // Create a fresh opt-in marker only for this edition. Never ship a profile.
        if (DriveD)
            File.WriteAllText(Path.Combine(folder, "output/desktop/Operator/.portable"), "1");
        foreach (var env in new[] { "backend", "vision-openvino", ".toolchain/uvh26" })
        {
            var file = Path.Combine(folder,env,".venv","pyvenv.cfg");
            File.WriteAllText(file,File.ReadAllText(file).Replace("@RUNTIME@",Path.Combine(folder,Python)));
        }
        progress.Report("Checking the staged operator, analysis runtime and WebView2…");
        Check(folder);
        var temp = Launcher + "." + Guid.NewGuid().ToString("N");
        File.Copy(Exe,temp);
        File.Move(temp, Launcher, true);
        Directory.CreateDirectory(Data);
        CreateLinks();
        Activate(new Releases(name, old?.Current));
        progress.Report("Installed " + name + ". The workstation is ready.");
    }

    public void Rollback()
    {
        using var lease = Acquire();
        var state = State;
        if (state?.Previous == null) throw new IOException("No earlier installation is available.");
        Check(Release(state.Previous));
        Activate(new Releases(state.Previous,state.Current));
    }

    public void Launch(string pane)
    {
        if (!new[]{"wall","projects","review","field","access"}.Contains(pane))
            throw new ArgumentException("Unknown workspace.");
        Process.Start(Command(Current,true,"start-desktop.py",pane=="wall" ? [] : ["--"+pane]));
    }

    private void CreateLinks()
    {
        WriteLinks(Path.Combine(Root, "Shortcuts"));
        if (!isolated)
            WriteLinks(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs),"Al Ain Traffic Study"));
    }

    private void WriteLinks(string path)
    {
        Directory.CreateDirectory(path);
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell")!)!;
        foreach (var (label, mode) in new[] { ("Camera wall","wall"),("Review Studio","review"),
            ("Projects","projects"),("Accounts and audit","access"),("Maintenance","tools") })
        {
            dynamic link = shell.CreateShortcut(Path.Combine(path,label+".lnk"));
            link.TargetPath = Launcher;
            link.Arguments = mode == "tools" ? "--tools" : "--launch " + mode;
            link.WorkingDirectory = Root;
            link.Save();
        }
    }
}
