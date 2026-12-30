# Copyright (C) 2026 chatvault-mcp contributors
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Reference desktop adapter for the opt-in group-join workflow on Windows.
# WeChat 4.x (4.2.2 tested) is driven through its official UI:
#   File Transfer staging -> image menu -> image viewer -> Extract QR code
#   -> WeChat join page/dialog -> fill reason -> optionally submit once.
#
# Protocol: one JSON request on stdin (wechat.core.group_join.request.v1),
# exactly one JSON result on stdout (wechat.core.group_join.result.v1).
# Diagnostics go to stderr. ASCII-only source so Windows PowerShell 5.1
# reads it correctly without a BOM.

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

try {
    [Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
} catch { }

$script:Submitted = $false
$script:Debug = $false
if ($env:CHATVAULT_GROUP_JOIN_ADAPTER_DEBUG) { $script:Debug = $true }

function Write-DebugLog([string]$message) {
    if ($script:Debug) { [Console]::Error.WriteLine("[group-join-adapter] " + $message) }
}

function U([string]$escaped) {
    return [regex]::Unescape($escaped)
}

function Write-Result([string]$status, [bool]$submitted, [string]$groupName = "", [string]$message = "", [bool]$retryable = $false) {
    $payload = [ordered]@{
        schema = "wechat.core.group_join.result.v1"
        status = $status
        submitted = $submitted
        group_name = $groupName
        message = $message
        retryable = $retryable
    }
    $json = $payload | ConvertTo-Json -Compress -Depth 4
    [Console]::Out.Write($json)
    [Console]::Out.Flush()
    exit 0
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName System.Runtime.WindowsRuntime

$src = @"
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
using System.Text;

public static class GroupJoinWin {
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT r);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetClassName(IntPtr hWnd, StringBuilder sb, int n);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, StringBuilder sb, int n);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int n);
    [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr hWnd, uint msg, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] public static extern void mouse_event(uint flags, uint dx, uint dy, uint data, UIntPtr extra);
    [DllImport("user32.dll")] public static extern bool GetCursorPos(out POINT p);
    [DllImport("user32.dll")] public static extern uint GetDpiForWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr hWnd, IntPtr hdc, uint flags);

    [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X, Y; }

    static string ProcName(uint pid) {
        try { return Process.GetProcessById((int)pid).ProcessName; } catch { return ""; }
    }
    static string ClassOf(IntPtr h) {
        var sb = new StringBuilder(256); GetClassName(h, sb, 256); return sb.ToString();
    }
    static string TitleOf(IntPtr h) {
        var sb = new StringBuilder(512); GetWindowText(h, sb, 512); return sb.ToString();
    }
    static int Area(IntPtr h) {
        RECT r; if (!GetWindowRect(h, out r)) return 0;
        int w = r.Right - r.Left, ht = r.Bottom - r.Top;
        return w > 0 && ht > 0 ? w * ht : 0;
    }

    public static void Init() { SetProcessDPIAware(); }

    public static Bitmap Capture(IntPtr hwnd, int w, int h) {
        var bmp = new Bitmap(w, h);
        using (var g = Graphics.FromImage(bmp)) {
            IntPtr hdc = g.GetHdc();
            PrintWindow(hwnd, hdc, 2);
            g.ReleaseHdc(hdc);
        }
        return bmp;
    }

    public static void Click(int x, int y) {
        SetCursorPos(x, y);
        System.Threading.Thread.Sleep(90);
        mouse_event(0x0002, 0, 0, 0, UIntPtr.Zero);
        System.Threading.Thread.Sleep(55);
        mouse_event(0x0004, 0, 0, 0, UIntPtr.Zero);
    }

    public static void RightClick(int x, int y) {
        SetCursorPos(x, y);
        System.Threading.Thread.Sleep(110);
        mouse_event(0x0008, 0, 0, 0, UIntPtr.Zero);
        System.Threading.Thread.Sleep(60);
        mouse_event(0x0010, 0, 0, 0, UIntPtr.Zero);
    }

    public static int[] RectOf(IntPtr h) {
        RECT r; GetWindowRect(h, out r);
        return new int[] { r.Left, r.Top, r.Right - r.Left, r.Bottom - r.Top };
    }

    public static uint PidOf(IntPtr h) {
        uint pid; GetWindowThreadProcessId(h, out pid); return pid;
    }

    public static IntPtr FindWeixinMain() {
        IntPtr best = IntPtr.Zero; int bestArea = 0;
        EnumWindows((h, l) => {
            uint pid; GetWindowThreadProcessId(h, out pid);
            if (ProcName(pid) != "Weixin") return true;
            string cls = ClassOf(h), title = TitleOf(h);
            if (cls.IndexOf("QWindowIcon", StringComparison.OrdinalIgnoreCase) < 0) return true;
            if (title != "Weixin") return true;
            int a = Area(h);
            if (a > bestArea) { bestArea = a; best = h; }
            return true;
        }, IntPtr.Zero);
        return best;
    }

    public static bool HasLoginWindow() {
        bool found = false;
        EnumWindows((h, l) => {
            if (!IsWindowVisible(h)) return true;
            uint pid; GetWindowThreadProcessId(h, out pid);
            if (ProcName(pid) != "Weixin") return true;
            if (ClassOf(h).IndexOf("LoginWindow", StringComparison.OrdinalIgnoreCase) >= 0) { found = true; return false; }
            return true;
        }, IntPtr.Zero);
        return found;
    }

    public static IntPtr FindWeixinPopup(uint pid) {
        IntPtr best = IntPtr.Zero; int bestArea = 0;
        EnumWindows((h, l) => {
            if (!IsWindowVisible(h)) return true;
            uint p; GetWindowThreadProcessId(h, out p);
            if (p != pid) return true;
            if (ClassOf(h).IndexOf("ToolSaveBits", StringComparison.OrdinalIgnoreCase) < 0) return true;
            int a = Area(h);
            if (a > bestArea && a > 2000) { bestArea = a; best = h; }
            return true;
        }, IntPtr.Zero);
        return best;
    }

    public static IntPtr FindOtherWeixinWindow(uint pid, IntPtr mainHwnd, bool visibleOnly) {
        IntPtr best = IntPtr.Zero; int bestArea = 0;
        EnumWindows((h, l) => {
            if (h == mainHwnd) return true;
            if (visibleOnly && !IsWindowVisible(h)) return true;
            uint p; GetWindowThreadProcessId(h, out p);
            if (p != pid) return true;
            string cls = ClassOf(h);
            if (cls.IndexOf("QWindowIcon", StringComparison.OrdinalIgnoreCase) < 0 && cls.IndexOf("mmui::", StringComparison.OrdinalIgnoreCase) < 0) return true;
            int a = Area(h);
            RECT r; GetWindowRect(h, out r);
            int w = r.Right - r.Left, ht = r.Bottom - r.Top;
            if (a > bestArea && w >= 400 && ht >= 300) { bestArea = a; best = h; }
            return true;
        }, IntPtr.Zero);
        return best;
    }

    public static IntPtr FindViewerWindow(uint pid, IntPtr mainHwnd) {
        IntPtr best = IntPtr.Zero; int bestArea = 0;
        EnumWindows((h, l) => {
            if (!IsWindowVisible(h)) return true;
            if (h == mainHwnd) return true;
            uint p; GetWindowThreadProcessId(h, out p);
            if (p != pid) return true;
            if (ClassOf(h).IndexOf("QWindowIcon", StringComparison.OrdinalIgnoreCase) < 0) return true;
            string title = TitleOf(h);
            if (title == "Weixin" || title == "") return true;
            int a = Area(h);
            if (a > bestArea) { bestArea = a; best = h; }
            return true;
        }, IntPtr.Zero);
        return best;
    }

    public static IntPtr FindAppExWindow() {
        IntPtr best = IntPtr.Zero; int bestArea = 0;
        EnumWindows((h, l) => {
            if (!IsWindowVisible(h)) return true;
            uint pid; GetWindowThreadProcessId(h, out pid);
            if (ProcName(pid) != "WeChatAppEx") return true;
            if (ClassOf(h).IndexOf("Chrome_WidgetWin", StringComparison.OrdinalIgnoreCase) < 0) return true;
            RECT r; GetWindowRect(h, out r);
            int w = r.Right - r.Left, ht = r.Bottom - r.Top;
            if (w < 200 || ht < 200) return true;
            int a = Area(h);
            if (a > bestArea) { bestArea = a; best = h; }
            return true;
        }, IntPtr.Zero);
        return best;
    }

    public static void CloseWindow(IntPtr h) {
        if (h != IntPtr.Zero) PostMessage(h, 0x0010, IntPtr.Zero, IntPtr.Zero);
    }

    // Locate the densest square-ish dark cluster in a chat screenshot (the QR image).
    public static int[] FindDenseQrCenter(Bitmap bmp, int xMin, int yMin) {
        int w = bmp.Width, h = bmp.Height;
        if (xMin < 0) xMin = 0; if (yMin < 0) yMin = 0;
        int cell = 8;
        int gx = (w + cell - 1) / cell, gy = (h + cell - 1) / cell;
        bool[] dense = new bool[gx * gy];
        BitmapData data = bmp.LockBits(new Rectangle(0, 0, w, h), ImageLockMode.ReadOnly, PixelFormat.Format32bppArgb);
        try {
            int stride = data.Stride;
            byte[] buf = new byte[stride * h];
            Marshal.Copy(data.Scan0, buf, 0, buf.Length);
            for (int cy = 0; cy < gy; cy++) {
                for (int cx = 0; cx < gx; cx++) {
                    int px = cx * cell, py = cy * cell;
                    if (px + cell > w || py + cell > h || px < xMin || py < yMin) continue;
                    int dark = 0;
                    for (int yy = 0; yy < cell; yy++) {
                        int row = (py + yy) * stride + px * 4;
                        for (int xx = 0; xx < cell; xx++) {
                            int b = buf[row + xx * 4], g = buf[row + xx * 4 + 1], r = buf[row + xx * 4 + 2];
                            if (r < 120 && g < 120 && b < 120) dark++;
                        }
                    }
                    if (dark >= 10) dense[cy * gx + cx] = true;
                }
            }
        } finally { bmp.UnlockBits(data); }

        // Dilate once to bridge white QR modules between dark modules.
        bool[] dil = new bool[gx * gy];
        for (int y = 0; y < gy; y++) {
            for (int x = 0; x < gx; x++) {
                if (!dense[y * gx + x]) continue;
                for (int dy = -1; dy <= 1; dy++) {
                    int ny = y + dy; if (ny < 0 || ny >= gy) continue;
                    for (int dx = -1; dx <= 1; dx++) {
                        int nx = x + dx; if (nx < 0 || nx >= gx) continue;
                        dil[ny * gx + nx] = true;
                    }
                }
            }
        }
        bool[] seen = new bool[gx * gy];
        int bestScore = -1; int bestX = -1, bestY = -1;
        int[] stackX = new int[gx * gy]; int[] stackY = new int[gx * gy];
        for (int y = yMin / cell; y < gy; y++) {
            for (int x = xMin / cell; x < gx; x++) {
                int idx = y * gx + x;
                if (!dil[idx] || seen[idx]) continue;
                int sp = 0; stackX[sp] = x; stackY[sp] = y; sp++;
                seen[idx] = true;
                int minX = x, maxX = x, minY = y, maxY = y, count = 0;
                while (sp > 0) {
                    sp--; int cx = stackX[sp], cy = stackY[sp];
                    count++;
                    if (cx < minX) minX = cx; if (cx > maxX) maxX = cx;
                    if (cy < minY) minY = cy; if (cy > maxY) maxY = cy;
                    for (int dy = -1; dy <= 1; dy++) {
                        for (int dx = -1; dx <= 1; dx++) {
                            int nx = cx + dx, ny = cy + dy;
                            if (nx < 0 || nx >= gx || ny < 0 || ny >= gy) continue;
                            int ni = ny * gx + nx;
                            if (dil[ni] && !seen[ni]) { seen[ni] = true; stackX[sp] = nx; stackY[sp] = ny; sp++; }
                        }
                    }
                }
                int pw = (maxX - minX + 1) * cell, ph = (maxY - minY + 1) * cell;
                if (pw < 64 || ph < 64) continue;
                if (pw > 520 || ph > 520) continue;
                double aspect = (double)pw / (double)ph;
                if (aspect < 0.45 || aspect > 2.2) continue;
                if (count < 18) continue;
                int score = count * 10 - Math.Abs(pw - ph) + maxY * cell;
                if (score > bestScore) {
                    bestScore = score;
                    bestX = ((minX + maxX + 1) * cell) / 2;
                    bestY = ((minY + maxY + 1) * cell) / 2;
                }
            }
        }
        if (bestScore < 0) return new int[] { -1, -1, -1 };
        return new int[] { bestX, bestY, bestScore };
    }
}
"@
Add-Type -TypeDefinition $src -ReferencedAssemblies System.Drawing

[void][GroupJoinWin]::Init()

# WinRT OCR setup (Windows 10/11 built-in, en-US and zh-Hans when installed).
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
$script:AsTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-WinRt($op, $type) {
    $asTask = $script:AsTaskGeneric.MakeGenericMethod($type)
    $task = $asTask.Invoke($null, @($op))
    $task.Wait(-1) | Out-Null
    return $task.Result
}

function Get-WindowBitmap([IntPtr]$hwnd, [string]$method = "print") {
    $rect = [GroupJoinWin]::RectOf($hwnd)
    $w = [int]$rect[2]; $h = [int]$rect[3]
    if ($w -lt 10 -or $h -lt 10) { throw "Window has no usable bounds" }
    if ($method -eq "screen") {
        $bmp = New-Object System.Drawing.Bitmap($w, $h)
        $gfx = [System.Drawing.Graphics]::FromImage($bmp)
        try {
            $gfx.CopyFromScreen([int]$rect[0], [int]$rect[1], 0, 0, (New-Object System.Drawing.Size($w, $h)))
        } finally {
            $gfx.Dispose()
        }
    } else {
        $bmp = [GroupJoinWin]::Capture($hwnd, $w, $h)
    }
    return @{ Bitmap = $bmp; Rect = $rect }
}

function Invoke-BitmapOcr($bmp, $rect) {
    $path = [IO.Path]::Combine([IO.Path]::GetTempPath(), "chatvault-gj-" + [guid]::NewGuid().ToString("N") + ".png")
    try {
        $bmp.Save($path, [System.Drawing.Imaging.ImageFormat]::Png)
    } finally {
        $bmp.Dispose()
    }
    try {
        $file = Await-WinRt ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
        $stream = Await-WinRt ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $decoder = Await-WinRt ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $software = Await-WinRt ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
        if ($null -eq $engine) { throw "Windows OCR engine is unavailable" }
        $result = Await-WinRt ($engine.RecognizeAsync($software)) ([Windows.Media.Ocr.OcrResult])
        $lines = @()
        $words = @()
        foreach ($line in $result.Lines) {
            $lineWords = @()
            $minX = [double]::MaxValue; $minY = [double]::MaxValue
            $maxX = 0.0; $maxY = 0.0
            foreach ($word in $line.Words) {
                $r = $word.BoundingRect
                $item = [pscustomobject]@{
                    Text = [string]$word.Text
                    X = [double]$r.X; Y = [double]$r.Y
                    W = [double]$r.Width; H = [double]$r.Height
                }
                $lineWords += $item
                $words += $item
                if ($item.X -lt $minX) { $minX = $item.X }
                if ($item.Y -lt $minY) { $minY = $item.Y }
                if (($item.X + $item.W) -gt $maxX) { $maxX = $item.X + $item.W }
                if (($item.Y + $item.H) -gt $maxY) { $maxY = $item.Y + $item.H }
            }
            if ($lineWords.Count -gt 0) {
                $text = (($lineWords | ForEach-Object { $_.Text }) -join " ").Trim()
                $lines += [pscustomobject]@{
                    Text = $text
                    X = $minX; Y = $minY
                    W = ($maxX - $minX); H = ($maxY - $minY)
                    Words = $lineWords
                }
            }
        }
        $textAll = (($lines | ForEach-Object { $_.Text }) -join "`n").Trim()
        return [pscustomobject]@{
            Text = $textAll
            Lines = $lines
            Words = $words
            Rect = $rect
        }
    } finally {
        try { Remove-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue } catch { }
    }
}

function Invoke-WindowOcr([IntPtr]$hwnd) {
    $shot = Get-WindowBitmap $hwnd "print"
    $ocr = $null
    try {
        $ocr = Invoke-BitmapOcr $shot.Bitmap $shot.Rect
    } finally {
        $shot.Bitmap.Dispose()
    }
    if (([string]$ocr.Text).Trim().Length -eq 0) {
        $shot2 = Get-WindowBitmap $hwnd "screen"
        try {
            $ocr2 = Invoke-BitmapOcr $shot2.Bitmap $shot2.Rect
            if (([string]$ocr2.Text).Trim().Length -gt 0) { $ocr = $ocr2 }
        } finally {
            $shot2.Bitmap.Dispose()
        }
    }
    return $ocr
}

function Find-OcrLine($ocr, [string[]]$needles) {
    foreach ($line in $ocr.Lines) {
        $t = ([string]$line.Text).ToLowerInvariant()
        foreach ($needle in $needles) {
            if ($needle -and $t.Contains(([string]$needle).ToLowerInvariant())) {
                return $line
            }
        }
    }
    return $null
}

function Get-LineScreenPoint($ocr, $line) {
    $rect = $ocr.Rect
    $x = [int]($rect[0] + $line.X + $line.W / 2)
    $y = [int]($rect[1] + $line.Y + $line.H / 2)
    return @($x, $y)
}

function Set-ClipboardText([string]$text) {
    [System.Windows.Forms.Clipboard]::SetText($text)
}

function Set-ClipboardImage([string]$path) {
    $img = [System.Drawing.Image]::FromFile($path)
    try {
        [System.Windows.Forms.Clipboard]::SetImage($img)
    } finally {
        $img.Dispose()
    }
}

function Send-Keys([IntPtr]$hwnd, [string]$keys) {
    Assert-Foreground $hwnd
    [System.Windows.Forms.SendKeys]::SendWait($keys)
}

function Focus-Window([IntPtr]$hwnd) {
    [void][GroupJoinWin]::ShowWindow($hwnd, 9)
    [void][GroupJoinWin]::BringWindowToTop($hwnd)
    [void][GroupJoinWin]::SetForegroundWindow($hwnd)
    Start-Sleep -Milliseconds 350
}

function Close-StaleUi([uint32]$wxPid, [IntPtr]$mainHwnd) {
    # Close only leftover image viewers and WeChat's embedded web view from a
    # previous run; the main WeChat window stays untouched.
    $viewer = [GroupJoinWin]::FindViewerWindow($wxPid, $mainHwnd)
    if ($viewer -ne [IntPtr]::Zero) {
        [GroupJoinWin]::CloseWindow($viewer)
        Start-Sleep -Milliseconds 300
    }
    $appex = [GroupJoinWin]::FindAppExWindow()
    if ($appex -ne [IntPtr]::Zero) {
        [GroupJoinWin]::CloseWindow($appex)
        Start-Sleep -Milliseconds 300
    }
}

function Assert-Foreground([IntPtr]$hwnd) {
    if ($hwnd -eq [IntPtr]::Zero -or [GroupJoinWin]::GetForegroundWindow() -ne $hwnd) {
        throw "Expected window lost focus"
    }
}

function Find-TransferLabel($ocr, [bool]$header) {
    $names = @("FileTransfer", (U "\u6587\u4ef6\u4f20\u8f93\u52a9\u624b"))
    $sidebar = $null
    $title = $null
    foreach ($line in $ocr.Lines) {
        if ($names -notcontains (([string]$line.Text) -replace '\s', '')) { continue }
        # The left pane may stay fixed when maximized. Require a separate
        # title above and to the right of the sidebar label, even on wide screens.
        if ($line.Y -lt [Math]::Min($ocr.Rect[3] * 0.1, $line.H * 4.0)) {
            if ($null -ne $title) { throw "Ambiguous File Transfer label" }
            $title = $line
        } elseif ($line.X -lt $ocr.Rect[2] * 0.28) {
            if ($null -ne $sidebar) { throw "Ambiguous File Transfer label" }
            $sidebar = $line
        }
    }
    if (-not $header) { return $sidebar }
    if ($null -ne $sidebar -and $null -ne $title -and $title.X -gt ($sidebar.X + $sidebar.W)) {
        return $title
    }
    return $null
}

function Assert-FileTransfer([IntPtr]$mainHwnd, [int]$attempts = 1) {
    for ($i = 0; $i -lt $attempts; $i++) {
        if ($i -gt 0) { Start-Sleep -Milliseconds 300 }
        Assert-Foreground $mainHwnd
        $ocr = Invoke-WindowOcr $mainHwnd
        Assert-Foreground $mainHwnd
        if ($null -ne (Find-TransferLabel $ocr $true)) { return }
    }
    throw "Cannot confirm File Transfer header"
}

function Open-FileTransfer([IntPtr]$mainHwnd, [uint32]$wxPid) {
    Focus-Window $mainHwnd
    $ocr = Invoke-WindowOcr $mainHwnd
    $line = Find-TransferLabel $ocr $false
    if ($null -eq $line) { throw "Cannot locate File Transfer in sidebar" }
    $pt = Get-LineScreenPoint $ocr $line
    Assert-Foreground $mainHwnd
    [GroupJoinWin]::Click($pt[0], $pt[1])
    Start-Sleep -Milliseconds 350
    Assert-FileTransfer $mainHwnd 4
}

function Send-StagingImage([IntPtr]$mainHwnd, [uint32]$wxPid, [string]$imagePath) {
    Open-FileTransfer $mainHwnd $wxPid
    $rect = [GroupJoinWin]::RectOf($mainHwnd)
    Set-ClipboardImage $imagePath
    $x = [int]($rect[0] + 0.55 * $rect[2])
    $y = [int]($rect[1] + 0.92 * $rect[3])
    Assert-Foreground $mainHwnd
    [GroupJoinWin]::Click($x, $y)
    Start-Sleep -Milliseconds 350
    Assert-FileTransfer $mainHwnd
    Send-Keys $mainHwnd "^v"
    Start-Sleep -Milliseconds 1400
    Assert-FileTransfer $mainHwnd
    Send-Keys $mainHwnd "{ENTER}"
    Start-Sleep -Milliseconds 2200
    # Re-select File Transfer so the chat pane is rendered and scrolled to the new image.
    Open-FileTransfer $mainHwnd $wxPid
    Start-Sleep -Milliseconds 600
}

function Find-StagedQrPoint([IntPtr]$mainHwnd) {
    $mainPid = [GroupJoinWin]::PidOf($mainHwnd)
    for ($attempt = 0; $attempt -lt 6; $attempt++) {
        Open-FileTransfer $mainHwnd $mainPid
        Start-Sleep -Milliseconds 500
        foreach ($method in @("print", "screen")) {
            $shot = Get-WindowBitmap $mainHwnd $method
            $bmp = $shot.Bitmap
            $rect = $shot.Rect
            if ($script:Debug -and $env:WINLAB_OUT) {
                try { $bmp.Save((Join-Path $env:WINLAB_OUT ("qrscan-" + $method + "-" + $attempt + "-" + [guid]::NewGuid().ToString("N").Substring(0,5) + ".png")), [System.Drawing.Imaging.ImageFormat]::Png) } catch { }
            }
            try {
                $xMin = [int]([double]$bmp.Width * 0.18)
                $yMin = [int]([double]$bmp.Height * 0.12)
                $hit = [GroupJoinWin]::FindDenseQrCenter($bmp, $xMin, $yMin)
            } finally {
                $bmp.Dispose()
            }
            Write-DebugLog ("qr scan method=" + $method + " attempt=" + $attempt + " hit=" + $hit[0] + "," + $hit[1] + " score=" + $hit[2])
            if ($hit[0] -ge 0) {
                $gx = [int]$rect[0] + [int]$hit[0]
                $gy = [int]$rect[1] + [int]$hit[1]
                return @($gx, $gy)
            }
        }
        Start-Sleep -Milliseconds 900
    }
    return $null
}

function Assert-ImageMenu([IntPtr]$owner, [IntPtr]$popup, [uint32]$wxPid) {
    # A non-activating menu can leave its owner in the foreground.
    if ([GroupJoinWin]::FindWeixinPopup($wxPid) -ne $popup -or
        [GroupJoinWin]::GetForegroundWindow() -notin @($owner, $popup)) {
        throw "Expected image menu lost focus"
    }
}

function Open-ViewerFromImage([IntPtr]$mainHwnd, [uint32]$wxPid, [int[]]$qrPoint) {
    Focus-Window $mainHwnd
    Assert-Foreground $mainHwnd
    [GroupJoinWin]::RightClick($qrPoint[0], $qrPoint[1])
    Start-Sleep -Milliseconds 800
    $popup = [GroupJoinWin]::FindWeixinPopup($wxPid)
    if ($popup -eq [IntPtr]::Zero) { throw "Image context menu did not open" }
    $popOcr = Invoke-WindowOcr $popup
    $needles = @("Open in new window", (U "\u5728\u65b0\u7a97\u53e3\u6253\u5f00"), (U "\u65b0\u7a97\u53e3\u6253\u5f00"))
    $line = Find-OcrLine $popOcr $needles
    if ($line -ne $null) {
        $pt = Get-LineScreenPoint $popOcr $line
        Assert-ImageMenu $mainHwnd $popup $wxPid
        [GroupJoinWin]::Click($pt[0], $pt[1])
    } else {
        throw "Required image menu action not recognized"
    }
    Start-Sleep -Milliseconds 1500
    $viewer = [GroupJoinWin]::FindViewerWindow($wxPid, $mainHwnd)
    if ($viewer -eq [IntPtr]::Zero) {
        Start-Sleep -Milliseconds 1200
        $viewer = [GroupJoinWin]::FindViewerWindow($wxPid, $mainHwnd)
    }
    if ($viewer -eq [IntPtr]::Zero) { throw "Image viewer window did not open" }
    return $viewer
}

function Request-ExtractQr([uint32]$wxPid, [IntPtr]$viewer) {
    Focus-Window $viewer
    $vr = [GroupJoinWin]::RectOf($viewer)
    Assert-Foreground $viewer
    [GroupJoinWin]::RightClick([int]($vr[0] + $vr[2] * 0.5), [int]($vr[1] + $vr[3] * 0.5))
    Start-Sleep -Milliseconds 800
    $popup = [GroupJoinWin]::FindWeixinPopup($wxPid)
    if ($popup -eq [IntPtr]::Zero) { throw "Viewer context menu did not open" }
    $popOcr = Invoke-WindowOcr $popup
    $needles = @("Extract QR", "Recognize QR", (U "\u8bc6\u522b\u56fe\u4e2d\u4e8c\u7ef4\u7801"), (U "\u63d0\u53d6\u4e8c\u7ef4\u7801"), (U "\u8bc6\u522b\u4e8c\u7ef4\u7801"))
    $line = Find-OcrLine $popOcr $needles
    if ($line -ne $null) {
        $pt = Get-LineScreenPoint $popOcr $line
        Assert-ImageMenu $viewer $popup $wxPid
        [GroupJoinWin]::Click($pt[0], $pt[1])
    } else {
        throw "Required image menu action not recognized"
    }
}

function Wait-JoinSurface([uint32]$wxPid, [IntPtr]$mainHwnd, [IntPtr]$viewer, [int]$timeoutMs) {
    $deadline = [DateTime]::UtcNow.AddMilliseconds($timeoutMs)
    while ([DateTime]::UtcNow -lt $deadline) {
        $appex = [GroupJoinWin]::FindAppExWindow()
        if ($appex -ne [IntPtr]::Zero) { return @{ Kind = "appex"; Hwnd = $appex } }
        $other = [GroupJoinWin]::FindOtherWeixinWindow($wxPid, $mainHwnd, $true)
        if ($other -ne [IntPtr]::Zero -and $other -ne $viewer) { return @{ Kind = "weixin"; Hwnd = $other } }
        if ($viewer -ne [IntPtr]::Zero -and [GroupJoinWin]::FindViewerWindow($wxPid, $mainHwnd) -eq [IntPtr]::Zero) {
            # Viewer closed without an AppEx window: the join UI may be a native dialog.
            Start-Sleep -Milliseconds 400
            $appex = [GroupJoinWin]::FindAppExWindow()
            if ($appex -ne [IntPtr]::Zero) { return @{ Kind = "appex"; Hwnd = $appex } }
            $other = [GroupJoinWin]::FindOtherWeixinWindow($wxPid, $mainHwnd, $true)
            if ($other -ne [IntPtr]::Zero) { return @{ Kind = "weixin"; Hwnd = $other } }
            return @{ Kind = "main"; Hwnd = $mainHwnd }
        }
        Start-Sleep -Milliseconds 350
    }
    return @{ Kind = "main"; Hwnd = $mainHwnd }
}

function Get-OcrTextLower($ocr) {
    return ([string]$ocr.Text).ToLowerInvariant()
}

function Test-AnyText([string]$text, [string[]]$needles) {
    foreach ($n in $needles) {
        if ($n -and $text.Contains(([string]$n).ToLowerInvariant())) { return $true }
    }
    return $false
}

function Get-GroupNameGuess($ocr) {
    $skip = @("join", "group", "apply", "send", "cancel", "got it", "system busy", "message", "enter", "request", "chat", "add", "confirm", "ok")
    $best = $null; $bestH = 0.0
    foreach ($line in $ocr.Lines) {
        $t = ([string]$line.Text).Trim()
        if ($t.Length -lt 2 -or $t.Length -gt 80) { continue }
        $low = $t.ToLowerInvariant()
        $isSkip = $false
        foreach ($s in $skip) { if ($low -eq $s -or $low.Contains($s)) { $isSkip = $true; break } }
        if ($isSkip) { continue }
        if ($line.H -gt $bestH) { $bestH = $line.H; $best = $t }
    }
    if ($best -eq $null) { return "" }
    return $best
}

function Set-PreviewReason([IntPtr]$hwnd, [string]$reason) {
    # Never click an OCR coordinate or simulate keystrokes in a preview.
    $root = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
    $condition = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
        [System.Windows.Automation.ControlType]::Edit)
    $edits = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $condition)
    if ($edits.Count -ne 1) { return $false }
    $edit = $edits[0]
    $info = $edit.Current
    if ($info.IsOffscreen -or $info.IsPassword -or -not $info.IsEnabled) { return $false }
    $names = @("Reason", "Enter a message", "Leave a message", "Apply message",
               (U "\u7533\u8bf7\u7406\u7531"), (U "\u9a8c\u8bc1\u4fe1\u606f"), (U "\u7559\u8a00"))
    if ($names -notcontains $info.Name.Trim()) { return $false }
    $value = $null
    if (-not $edit.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$value)) { return $false }
    if ($value.Current.IsReadOnly -or $value.Current.Value -ne "") { return $false }
    Assert-Foreground $hwnd
    $value.SetValue($reason)
    return ($value.Current.Value -ceq $reason)
}

function Handle-JoinSurface([hashtable]$surface, [string]$reason, [bool]$autoSubmit) {
    $hwnd = [IntPtr]$surface.Hwnd
    Focus-Window $hwnd
    $ocr = $null
    for ($i = 0; $i -lt 4; $i++) {
        $ocr = Invoke-WindowOcr $hwnd
        if (([string]$ocr.Text).Trim().Length -gt 0) { break }
        Start-Sleep -Milliseconds 700
    }
    $text = ([string]$ocr.Text)
    $low = Get-OcrTextLower $ocr
    Write-DebugLog ("surface=" + $surface.Kind + " ocr=[" + ($text -replace "`r?`n", " | ") + "]")

    $group = Get-GroupNameGuess $ocr

    $expired = @("expired", (U "\u8fc7\u671f"), (U "\u5931\u6548"), "invalid qr")
    $full = @("is full", (U "\u5df2\u6ee1"), (U "\u6210\u5458\u5df2\u6ee1"), "member limit")
    $already = @("already in", "already a member", (U "\u5df2\u5728\u8be5\u7fa4"), (U "\u5df2\u52a0\u5165\u8be5\u7fa4"), (U "\u4f60\u5df2\u5728"))
    $pending = @("waiting for approval", "request sent", "application sent", "pending approval", (U "\u7b49\u5f85"), (U "\u7533\u8bf7\u5df2\u53d1\u9001"), (U "\u5df2\u53d1\u9001\u7533\u8bf7"), (U "\u5f85\u786e\u8ba4"), (U "\u7b49\u5f85\u9a8c\u8bc1"))
    $joined = @("joined the group", (U "\u5df2\u52a0\u5165\u7fa4\u804a"), (U "\u52a0\u5165\u6210\u529f"), "welcome to the group")
    $busy = @("system busy", (U "\u7cfb\u7edf\u7e41\u5fd9"), (U "\u7a0d\u540e\u518d\u8bd5"))
    $failedWords = @("failed", (U "\u5931\u8d25"), "network error", (U "\u7f51\u7edc\u5f02\u5e38"))

    if (Test-AnyText $low $expired) { return @{ Status = "expired"; Submitted = $false; Group = $group; Message = "group QR code expired"; Retryable = $false } }
    if (Test-AnyText $low $full) { return @{ Status = "full"; Submitted = $false; Group = $group; Message = "group is full"; Retryable = $false } }
    if (Test-AnyText $low $already) { return @{ Status = "already_member"; Submitted = $false; Group = $group; Message = "already a member"; Retryable = $false } }
    if (Test-AnyText $low $joined) { return @{ Status = "joined"; Submitted = $false; Group = $group; Message = "already joined"; Retryable = $false } }
    if (Test-AnyText $low $pending) { return @{ Status = "pending"; Submitted = $false; Group = $group; Message = "request already pending"; Retryable = $false } }
    if (Test-AnyText $low $busy) { return @{ Status = "failed"; Submitted = $false; Group = $group; Message = "WeChat returned System busy (invalid, expired or unreachable group code)"; Retryable = $true } }
    if (Test-AnyText $low $failedWords) { return @{ Status = "failed"; Submitted = $false; Group = $group; Message = "WeChat join page reported a failure"; Retryable = $true } }

    if (-not $autoSubmit) {
        $actions = @("Apply to join", "Request to join", "Join group", "Join chat",
                     (U "\u7533\u8bf7\u52a0\u5165"), (U "\u52a0\u5165\u7fa4\u804a"))
        $confirmed = @($ocr.Lines | Where-Object { $actions -contains ([string]$_.Text).Trim() })
        $verified = $false
        if ($surface.Kind -in @("appex", "weixin") -and $confirmed.Count -eq 1 -and
            -not [string]::IsNullOrWhiteSpace($reason)) {
            try { $verified = Set-PreviewReason $hwnd $reason } catch { $verified = $false }
        }
        if ($verified) {
            return @{ Status = "pending"; Submitted = $false; Group = $group; Message = "join form ready; auto_submit=false"; Retryable = $false }
        }
        return @{ Status = "unclear"; Submitted = $false; Group = ""; Message = "join form or reason field not verified"; Retryable = $false }
    }

    # Join form: optional reason input plus a join/apply button.
    $inputNeedles = @("enter a message", "message", "reason", "say something", "leave a message", "apply message", "input", "please enter", (U "\u7533\u8bf7\u7406\u7531"), (U "\u7559\u8a00"), (U "\u5907\u6ce8"), (U "\u9a8c\u8bc1\u4fe1\u606f"), (U "\u9a8c\u8bc1"), (U "\u8bf4\u4e00\u53e5"), (U "\u8bf7\u8f93\u5165"))
    $buttonNeedles = @("join group", "join chat", "apply to join", "send request", "request to join", "join now", "join", "apply", "send", "confirm", "done", "ok", (U "\u52a0\u5165\u7fa4\u804a"), (U "\u7533\u8bf7\u52a0\u5165"), (U "\u52a0\u5165"), (U "\u7533\u8bf7"), (U "\u53d1\u9001"), (U "\u786e\u5b9a"), (U "\u5b8c\u6210"))

    $inputLine = $null
    foreach ($line in $ocr.Lines) {
        $t = ([string]$line.Text).ToLowerInvariant()
        if ($t.Length -gt 40 -and -not ($t -match "message|reason|say|enter|apply")) { continue }
        foreach ($n in $inputNeedles) {
            if ($n -and $t.Contains(([string]$n).ToLowerInvariant())) { $inputLine = $line; break }
        }
        if ($inputLine -ne $null) { break }
    }
    if ($inputLine -ne $null) {
        $pt = Get-LineScreenPoint $ocr $inputLine
        Assert-Foreground $hwnd
        [GroupJoinWin]::Click($pt[0], $pt[1])
        Start-Sleep -Milliseconds 300
        Set-ClipboardText $reason
        Send-Keys $hwnd "^a"
        Send-Keys $hwnd "^v"
        Start-Sleep -Milliseconds 350
        Write-DebugLog "filled reason"
    } else {
        Write-DebugLog "no reason input placeholder found"
    }

    if ($inputLine -ne $null) {
        $ocr = Invoke-WindowOcr $hwnd
        $group = Get-GroupNameGuess $ocr
    }
    $buttonLine = $null
    $buttonExact = $null
    foreach ($line in $ocr.Lines) {
        $t = ([string]$line.Text).Trim()
        $tl = $t.ToLowerInvariant()
        if ($tl.Length -gt 36) { continue }
        foreach ($n in $buttonNeedles) {
            $nl = ([string]$n).ToLowerInvariant()
            if ($tl -eq $nl) {
                if ($buttonExact -eq $null -or $line.Y -gt $buttonExact.Y) { $buttonExact = $line }
            } elseif ($tl.Contains($nl)) {
                if ($buttonLine -eq $null -or $line.Y -gt $buttonLine.Y) { $buttonLine = $line }
            }
        }
    }
    if ($buttonExact -ne $null) { $buttonLine = $buttonExact }
    if ($buttonLine -eq $null) {
        return @{ Status = "unclear"; Submitted = $false; Group = $group; Message = "join page opened but no join button was recognized"; Retryable = $false }
    }

    $pt = Get-LineScreenPoint $ocr $buttonLine
    Write-DebugLog ("click join button=[" + $buttonLine.Text + "]")
    Assert-Foreground $hwnd
    [GroupJoinWin]::Click($pt[0], $pt[1])
    $script:Submitted = $true
    Start-Sleep -Milliseconds 2200
    $after = Invoke-WindowOcr $hwnd
    $afterText = ([string]$after.Text)
    $afterLow = Get-OcrTextLower $after
    Write-DebugLog ("after=[" + ($afterText -replace "`r?`n", " | ") + "]")
    $group2 = Get-GroupNameGuess $after
    if ($group2 -and $group2.Length -le 80) { $group = $group2 }
    if (Test-AnyText $afterLow $already) { return @{ Status = "already_member"; Submitted = $true; Group = $group; Message = "already a member"; Retryable = $false } }
    if (Test-AnyText $afterLow $joined) { return @{ Status = "joined"; Submitted = $true; Group = $group; Message = "joined group"; Retryable = $false } }
    if (Test-AnyText $afterLow $pending) { return @{ Status = "pending"; Submitted = $true; Group = $group; Message = "join request submitted; waiting for approval"; Retryable = $false } }
    if (Test-AnyText $afterLow $expired) { return @{ Status = "expired"; Submitted = $true; Group = $group; Message = "group QR code expired"; Retryable = $false } }
    if (Test-AnyText $afterLow $full) { return @{ Status = "full"; Submitted = $true; Group = $group; Message = "group is full"; Retryable = $false } }
    if (Test-AnyText $afterLow $failedWords) { return @{ Status = "failed"; Submitted = $true; Group = $group; Message = "WeChat reported a failure after submit"; Retryable = $false } }
    return @{ Status = "unclear"; Submitted = $true; Group = $group; Message = "join button clicked; outcome not confirmed"; Retryable = $false }
}

try {
    $raw = [Console]::In.ReadToEnd()
    if ([string]::IsNullOrWhiteSpace($raw)) { Write-Result "failed" $false "" "Adapter received empty stdin" $true }
    $req = $raw | ConvertFrom-Json
    if ([string]$req.schema -ne "wechat.core.group_join.request.v1") { Write-Result "failed" $false "" "Unsupported request schema" $true }
    if ([string]$req.action -ne "join_group") { Write-Result "failed" $false "" "Unsupported action" $true }

    if ($req.auto_submit -isnot [bool]) { Write-Result "failed" $false "" "auto_submit must be a JSON boolean" $false }
    $autoSubmit = $req.auto_submit

    $main = [GroupJoinWin]::FindWeixinMain()
    if ($main -eq [IntPtr]::Zero) {
        if ([GroupJoinWin]::HasLoginWindow()) { Write-Result "failed" $false "" "WeChat is not logged in" $true }
        Write-Result "failed" $false "" "WeChat main window was not found" $true
    }
    $wxPid = [GroupJoinWin]::PidOf($main)
    Close-StaleUi $wxPid $main
    Focus-Window $main
    $ocr = Invoke-WindowOcr $main
    if (([string]$ocr.Text).Trim().Length -eq 0) { Write-Result "failed" $false "" "WeChat main window is not accessible on the interactive desktop" $true }

    $imagePath = [string]$req.image_path
    if (-not ($imagePath -and (Test-Path -LiteralPath $imagePath -PathType Leaf))) {
        Write-Result "failed" $false "" "image_path is missing or not a file; a Windows adapter needs the decoded source image" $true
    }

    Send-StagingImage $main $wxPid $imagePath
    $qrp = Find-StagedQrPoint $main
    if ($null -eq $qrp) {
        Write-Result "failed" $false "" "could not locate the staged QR image in File Transfer" $true
    }
    $viewer = Open-ViewerFromImage $main $wxPid $qrp
    Request-ExtractQr $wxPid $viewer
    $surface = Wait-JoinSurface $wxPid $main $viewer 9000
    Write-DebugLog ("join surface kind=" + $surface.Kind + " hwnd=" + $surface.Hwnd)
    $reason = [string]$req.reason
    if ($null -eq $reason) { $reason = "" }
    $result = Handle-JoinSurface $surface $reason $autoSubmit
    Write-Result ([string]$result.Status) ([bool]$result.Submitted) ([string]$result.Group) ([string]$result.Message) ([bool]$result.Retryable)
} catch {
    $msg = $_.Exception.Message
    if ([string]::IsNullOrWhiteSpace($msg)) { $msg = "adapter error" }
    if ($msg.Length -gt 220) { $msg = $msg.Substring(0, 220) }
    Write-DebugLog ("exception: " + $msg + " at line " + $_.InvocationInfo.ScriptLineNumber + ": " + $_.InvocationInfo.Line.Trim())
    if ($script:Submitted) {
        Write-Result "unclear" $true "" ("Adapter error after submit: " + $msg) $false
    } else {
        Write-Result "failed" $false "" ("Adapter error before submit: " + $msg) $true
    }
}
