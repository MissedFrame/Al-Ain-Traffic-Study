# Produce a single Windows GUI launcher bound to this checkout. No runtime files are copied.
[CmdletBinding()]
param([switch]$Replace)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$desktop = [Environment]::GetFolderPath('DesktopDirectory')
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$filename = 'Al Ain Traffic Study.exe'
$target = Join-Path $desktop $filename
if ((Test-Path -LiteralPath $target) -and !$Replace) {
    throw "An existing file is already on the desktop. Check it before rebuilding with -Replace."
}
$build = Join-Path $root ('output\desktop-launcher\' + [guid]::NewGuid().ToString('N'))
New-Item -Path $build -ItemType Directory | Out-Null
$source = Join-Path $build 'Launcher.cs'
$icon = Join-Path $build 'Road.ico'
$exe = Join-Path $build $filename

# Draw the lane markings at several sizes for Explorer and high-DPI desktops.
Add-Type -AssemblyName System.Drawing
$sizes = @(16, 24, 32, 48, 64, 128, 256)
$images = foreach ($size in $sizes) {
    $bmp = [Drawing.Bitmap]::new($size, $size)
    $g = [Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = 'AntiAlias'
    $g.ScaleTransform($size / 256.0, $size / 256.0)
    $shape = [Drawing.Drawing2D.GraphicsPath]::new()
    $shape.AddArc(4,4,104,104,180,90)
    $shape.AddArc(148,4,104,104,270,90)
    $shape.AddArc(148,148,104,104,0,90)
    $shape.AddArc(4,148,104,104,90,90)
    $shape.CloseFigure()
    $fill = [Drawing.Drawing2D.LinearGradientBrush]::new([Drawing.Point]::new(0,0),[Drawing.Point]::new(256,256),
        [Drawing.Color]::FromArgb(23,72,88),[Drawing.Color]::FromArgb(9,20,37))
    $mint = [Drawing.SolidBrush]::new([Drawing.Color]::FromArgb(78,230,195))
    $stream = [IO.MemoryStream]::new()
    try {
        $g.FillPath($fill,$shape)
        $g.FillPolygon($mint,[Drawing.Point[]]@('92,93','108,93','65,216','31,216'))
        $g.FillPolygon($mint,[Drawing.Point[]]@('148,93','164,93','225,216','191,216'))
        $g.FillRectangle([Drawing.Brushes]::White,123,94,10,22)
        $g.FillRectangle([Drawing.Brushes]::White,121,132,14,29)
        $g.FillRectangle([Drawing.Brushes]::White,118,179,20,37)
        $g.FillEllipse([Drawing.Brushes]::Coral,67,38,30,30)
        $g.FillEllipse([Drawing.Brushes]::Gold,113,38,30,30)
        $g.FillEllipse($mint,159,38,30,30)
        $bmp.Save($stream,[Drawing.Imaging.ImageFormat]::Png)
        ,$stream.ToArray()
    } finally {
        $stream.Dispose(); $mint.Dispose(); $fill.Dispose(); $shape.Dispose(); $g.Dispose(); $bmp.Dispose()
    }
}
$writer = [IO.BinaryWriter]::new([IO.File]::Create($icon))
try {
    $writer.Write([uint16]0); $writer.Write([uint16]1); $writer.Write([uint16]$sizes.Count)
    $offset = 6 + 16 * $sizes.Count
    for ($i = 0; $i -lt $sizes.Count; $i++) {
        $side = [byte]($sizes[$i] % 256)
        $writer.Write($side); $writer.Write($side); $writer.Write([uint16]0)
        $writer.Write([uint16]1); $writer.Write([uint16]32)
        $writer.Write([int]$images[$i].Length); $writer.Write([int]$offset)
        $offset += $images[$i].Length
    }
    foreach ($png in $images) { $writer.Write([byte[]]$png) }
} finally { $writer.Dispose() }

$code = @'
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Windows.Forms;
[assembly: AssemblyTitle("Al Ain Traffic Study")]
[assembly: AssemblyProduct("Al Ain Traffic Study")]
[assembly: AssemblyDescription("Windows operator workspace launcher")]
internal static class Launcher {
    private const string Root = @"__CHECKOUT__";
    [STAThread]
    private static int Main(string[] args) {
        bool check = args.Length == 1 && args[0] == "--self-test";
        try {
            string python = Path.Combine(Root, @".toolchain\python\cpython-3.12-windows-x86_64-none\pythonw.exe");
            foreach (string path in new[] { python, @"scripts\run-python.py", @"scripts\start-desktop.py",
                    @"backend\.venv\pyvenv.cfg", @"output\desktop\ui\index.html",
                    @"output\desktop\Operator\AlAin.Operator.exe" }) {
                if (!File.Exists(Path.Combine(Root, path))) {
                    throw new FileNotFoundException("Missing file " + path +
                        "\n\nCheck the project folder and run Build Windows Workstation in VS Code.");
                }
            }
            var job = new ProcessStartInfo {
                FileName = python, WorkingDirectory = Root, UseShellExecute = false, CreateNoWindow = true,
                Arguments = "-I -S scripts/run-python.py --venv backend/.venv -- scripts/start-desktop.py" +
                    (check ? " --launcher-check" : "")
            };
            using (Process app = Process.Start(job)) {
                if (app == null) throw new InvalidOperationException("Windows could not start the operator.");
                if (check) { app.WaitForExit(); return app.ExitCode; }
            }
            return 0;
        } catch (Exception e) {
            if (!check) MessageBox.Show(e.Message + "\n\nProject folder\n" + Root,
                "Al Ain Traffic Study", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
'@
[IO.File]::WriteAllText($source, $code.Replace('__CHECKOUT__', $root), [Text.UTF8Encoding]::new($true))
& $compiler /nologo /target:winexe /platform:x64 /optimize+ /reference:System.Windows.Forms.dll "/win32icon:$icon" "/out:$exe" $source
if ($LASTEXITCODE) { throw 'Windows launcher compilation failed.' }
[IO.File]::Copy($exe, $target, [bool]$Replace)
Write-Output $target
