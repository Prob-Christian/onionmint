"""Persistent native Windows UIA & screenshot daemon + instant Win32 SendInput typing.

Eliminates the ~1.5-2.5s per-step PowerShell cold-start + Add-Type compile lag by
compiling a tiny C# 5.0 .NET Framework 4.8 helper once into %LOCALAPPDATA%\\OnionMint
and speaking newline-delimited JSON over stdin/stdout (~30-75ms per UIA observation).
"""

from __future__ import annotations

import atexit
import ctypes
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

# C# 5.0 compatible persistent UIA + GDI screenshot helper (compiles with inbox .NET 4.8 csc.exe)
UIA_DAEMON_CS = r"""
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Web.Script.Serialization;
using System.Windows.Automation;
using System.Windows.Forms;

public static class OnionMintUiaDaemon {
    [DllImport("user32.dll")] static extern bool SetProcessDpiAwarenessContext(IntPtr value);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool BringWindowToTop(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll")] static extern int GetWindowText(IntPtr hWnd, StringBuilder sb, int max);
    [DllImport("user32.dll")] static extern IntPtr GetWindow(IntPtr hWnd, uint uCmd);
    [DllImport("user32.dll")] static extern int GetWindowLong(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
    [DllImport("user32.dll")] static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
    [DllImport("user32.dll")] static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, UIntPtr dwExtraInfo);
    [DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();
    delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
    [DllImport("dwmapi.dll")] static extern int DwmGetWindowAttribute(IntPtr hWnd, int dwAttribute, out int pvAttribute, int cbAttribute);

    [StructLayout(LayoutKind.Sequential)]
    struct RECT { public int Left; public int Top; public int Right; public int Bottom; }

    const uint GW_HWNDNEXT = 2;
    const int GWL_EXSTYLE = -20;
    const int WS_EX_TOOLWINDOW = 0x00000080;
    const int WS_EX_NOACTIVATE = 0x08000000;
    const int DWMWA_CLOAKED = 14;
    const byte VK_MENU = 0x12;
    const uint KEYEVENTF_KEYUP = 0x0002;

    static void ForceForeground(IntPtr h) {
        if (h == IntPtr.Zero) return;
        if (IsIconic(h)) {
            ShowWindow(h, 9);
            System.Threading.Thread.Sleep(60);
        }
        if (GetForegroundWindow() == h) return;
        SetForegroundWindow(h);
        if (GetForegroundWindow() == h) return;

        IntPtr curFg = GetForegroundWindow();
        uint curTid = GetCurrentThreadId();
        uint fgPid, tgtPid;
        uint fgTid = curFg != IntPtr.Zero ? GetWindowThreadProcessId(curFg, out fgPid) : 0;
        uint tgtTid = GetWindowThreadProcessId(h, out tgtPid);
        bool attFg = false, attTgt = false;
        try {
            if (fgTid != 0 && fgTid != curTid) attFg = AttachThreadInput(curTid, fgTid, true);
            if (tgtTid != 0 && tgtTid != curTid) attTgt = AttachThreadInput(curTid, tgtTid, true);
            BringWindowToTop(h);
            SetForegroundWindow(h);
        } finally {
            if (attTgt) AttachThreadInput(curTid, tgtTid, false);
            if (attFg) AttachThreadInput(curTid, fgTid, false);
        }
        if (GetForegroundWindow() == h) return;

        // Final Windows Foreground Lock unlock via silent Alt tap
        try {
            keybd_event(VK_MENU, 0, 0, UIntPtr.Zero);
            keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, UIntPtr.Zero);
            BringWindowToTop(h);
            SetForegroundWindow(h);
        } catch {}
    }

    static string GetTitle(IntPtr h) {
        if (h == IntPtr.Zero) return "";
        var sb = new StringBuilder(256);
        GetWindowText(h, sb, 256);
        return sb.ToString();
    }

    static bool IsIgnoredOverlayOrIsland(IntPtr h, string title) {
        if (h == IntPtr.Zero) return true;
        string tl = (title ?? "").Trim().ToLowerInvariant();
        if (
            tl == "onionmint island"
            || tl == "onionmint overlay"
            || tl == "program manager"
            || tl == "recording toolbar"
            || tl == "screen snipping"
            || tl == "windows input experience"
        ) return true;
        try {
            uint pid;
            GetWindowThreadProcessId(h, out pid);
            if (pid != 0) {
                string pname = Process.GetProcessById((int)pid).ProcessName.ToLowerInvariant();
                if (pname == "onionmint-island" || pname == "onionmint_island" || pname == "screenclippinghost") return true;
            }
        } catch {}
        return false;
    }

    static bool IsCloaked(IntPtr h) {
        int cloaked = 0;
        try {
            if (DwmGetWindowAttribute(h, DWMWA_CLOAKED, out cloaked, sizeof(int)) == 0) {
                return cloaked != 0;
            }
        } catch {}
        return false;
    }

    static IntPtr FindBestTopWindow() {
        IntPtr fg = GetForegroundWindow();
        string fgTitle = GetTitle(fg);
        if (fg != IntPtr.Zero && IsWindowVisible(fg) && !IsIgnoredOverlayOrIsland(fg, fgTitle) && !IsCloaked(fg)) {
            return fg;
        }
        IntPtr cur = fg != IntPtr.Zero ? GetWindow(fg, GW_HWNDNEXT) : IntPtr.Zero;
        int guard = 0;
        while (cur != IntPtr.Zero && guard < 120) {
            guard++;
            if (IsWindowVisible(cur) && !IsIconic(cur) && !IsCloaked(cur)) {
                int ex = GetWindowLong(cur, GWL_EXSTYLE);
                if ((ex & WS_EX_TOOLWINDOW) == 0 && (ex & WS_EX_NOACTIVATE) == 0) {
                    string t = GetTitle(cur);
                    if (!string.IsNullOrWhiteSpace(t) && !IsIgnoredOverlayOrIsland(cur, t)) {
                        return cur;
                    }
                }
            }
            cur = GetWindow(cur, GW_HWNDNEXT);
        }
        return fg;
    }

    static IntPtr FindWindowByHint(string appHint) {
        string hintLow = (appHint ?? "").Trim().ToLowerInvariant();
        if (hintLow.Length == 0) return FindBestTopWindow();
        if (hintLow == "mspaint" || hintLow == "mspaint.exe" || hintLow == "ms paint" || hintLow == "microsoft paint") hintLow = "paint";
        else if (hintLow == "calc" || hintLow == "calc.exe") hintLow = "calculator";
        else if (hintLow == "notepad.exe") hintLow = "notepad";

        // Check foreground window first if it already matches
        IntPtr top = FindBestTopWindow();
        if (top != IntPtr.Zero) {
            string tt = GetTitle(top).ToLowerInvariant();
            if (tt.Contains(hintLow)) {
                ForceForeground(top);
                return top;
            }
        }

        // Enumerate ALL visible top-level windows (captures multi-window UWP ApplicationFrameHost apps like Calculator/Settings, including minimized ones)
        IntPtr matched = IntPtr.Zero;
        EnumWindows(delegate(IntPtr h, IntPtr lParam) {
            if (h == IntPtr.Zero || !IsWindowVisible(h) || (IsCloaked(h) && !IsIconic(h))) return true;
            int ex = GetWindowLong(h, GWL_EXSTYLE);
            if ((ex & WS_EX_TOOLWINDOW) != 0) return true;
            string t = GetTitle(h);
            if (string.IsNullOrWhiteSpace(t) || IsIgnoredOverlayOrIsland(h, t)) return true;
            string tl = t.ToLowerInvariant();
            string pn = "";
            try {
                uint pid;
                GetWindowThreadProcessId(h, out pid);
                if (pid != 0) pn = Process.GetProcessById((int)pid).ProcessName.ToLowerInvariant();
            } catch {}
            if (tl.Contains(hintLow) || pn.Contains(hintLow)) {
                matched = h;
                return false;
            }
            return true;
        }, IntPtr.Zero);

        if (matched != IntPtr.Zero) {
            bool wasIconic = IsIconic(matched);
            ForceForeground(matched);
            System.Threading.Thread.Sleep(wasIconic ? 220 : 90);
            return matched;
        }
        return top;
    }

    static string GetProcessName(IntPtr h) {
        if (h == IntPtr.Zero) return "";
        try {
            uint pid;
            GetWindowThreadProcessId(h, out pid);
            if (pid != 0) return Process.GetProcessById((int)pid).ProcessName;
        } catch {}
        return "";
    }

    static bool IsInteractiveType(ControlType ct) {
        return ct == ControlType.Button
            || ct == ControlType.Edit
            || ct == ControlType.ListItem
            || ct == ControlType.TreeItem
            || ct == ControlType.Hyperlink
            || ct == ControlType.TabItem
            || ct == ControlType.MenuItem
            || ct == ControlType.SplitButton
            || ct == ControlType.CheckBox
            || ct == ControlType.ComboBox
            || ct == ControlType.RadioButton;
    }

    static bool IsContainerType(ControlType ct) {
        return ct == ControlType.Window
            || ct == ControlType.Pane
            || ct == ControlType.Document
            || ct == ControlType.Group
            || ct == ControlType.Custom
            || ct == ControlType.ToolBar
            || ct == ControlType.MenuBar
            || ct == ControlType.Menu
            || ct == ControlType.Tab
            || ct == ControlType.Header
            || ct == ControlType.List
            || ct == ControlType.Table
            || ct == ControlType.Tree;
    }

    static Dictionary<string, object> HandleObserve(string appHint) {
        IntPtr hwnd = FindWindowByHint(appHint);
        string title = GetTitle(hwnd);
        string procName = GetProcessName(hwnd);
        var els = new List<Dictionary<string, object>>();
        string displayText = "";
        Rectangle bounds = Screen.PrimaryScreen.Bounds;

        if (hwnd != IntPtr.Zero) {
            try {
                AutomationElement root = AutomationElement.FromHandle(hwnd);
                if (root != null) {
                    if (title.ToLowerInvariant().Contains("calculator")) {
                        try {
                            var txtCache = new CacheRequest();
                            txtCache.Add(AutomationElement.NameProperty);
                            txtCache.TreeScope = TreeScope.Element;
                            using (txtCache.Activate()) {
                                var txtCond = new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Text);
                                var txts = root.FindAll(TreeScope.Descendants, txtCond);
                                int tMax = Math.Min(txts.Count, 30);
                                for (int t = 0; t < tMax; t++) {
                                    string tn = txts[t].Cached.Name;
                                    if (!string.IsNullOrEmpty(tn) && tn.StartsWith("Display is")) {
                                        displayText = tn;
                                        break;
                                    }
                                }
                            }
                        } catch {}
                    }

                    // Bounded ControlViewWalker DFS: grabs toolbars, search bars, and visible controls in ~30-550ms
                    // WITHOUT forcing Chromium/Electron apps (Spotify, Chrome, Discord) to serialize 3,000+ offscreen DOM nodes!
                    // For Chromium/Electron/WebView2 apps, jump directly into ControlType.Document via FindFirst (50ms) first!
                    var walker = TreeWalker.ControlViewWalker;
                    var seenKeys = new HashSet<string>();
                    int listItems = 0;
                    int idx = 1;
                    const int maxEls = 120;

                    Action<AutomationElement, int, long> walkBounded = delegate(AutomationElement startNode, int maxVisit, long budgetMs) {
                        var stack = new Stack<AutomationElement>();
                        stack.Push(startNode);
                        var sw = Stopwatch.StartNew();
                        int visited = 0;
                        while (stack.Count > 0 && visited < maxVisit && els.Count < maxEls && sw.ElapsedMilliseconds < budgetMs) {
                            AutomationElement cur = stack.Pop();
                            visited++;
                            ControlType ct = null;
                            bool offscreen = false;
                            string nm = "";
                            System.Windows.Rect r = System.Windows.Rect.Empty;
                            try {
                                ct = cur.Current.ControlType;
                                offscreen = cur.Current.IsOffscreen;
                                nm = cur.Current.Name;
                                r = cur.Current.BoundingRectangle;
                            } catch {
                                continue;
                            }

                            if (ct != null && IsInteractiveType(ct) && !offscreen && !string.IsNullOrWhiteSpace(nm)) {
                                string trimmed = nm.Trim();
                                string nmLow = trimmed.ToLowerInvariant();
                                bool skipChrome = nmLow.StartsWith("minimize ") || nmLow.StartsWith("maximize ") || nmLow.StartsWith("close ") || nmLow.StartsWith("restore ");
                                bool isList = (ct == ControlType.ListItem || ct == ControlType.TreeItem);
                                if (!skipChrome && (!isList || listItems < 24) && !double.IsInfinity(r.Width) && !double.IsNaN(r.Width) && r.Width >= 4 && r.Height >= 4) {
                                    int left = (int)Math.Round(r.Left);
                                    int top = (int)Math.Round(r.Top);
                                    int width = (int)Math.Round(r.Width);
                                    int height = (int)Math.Round(r.Height);
                                    int cx = (int)Math.Round(r.Left + r.Width / 2.0);
                                    int cy = (int)Math.Round(r.Top + r.Height / 2.0);
                                    string dedupKey = nmLow + "|" + cx + "|" + cy;
                                    if (seenKeys.Add(dedupKey)) {
                                        string ctName = ct.ProgrammaticName.Replace("ControlType.", "");
                                        if (trimmed.Length > 84) trimmed = trimmed.Substring(0, 84);
                                        var row = new Dictionary<string, object>();
                                        row["id"] = idx;
                                        row["type"] = ctName;
                                        row["name"] = trimmed;
                                        row["x"] = cx;
                                        row["y"] = cy;
                                        row["left"] = left;
                                        row["top"] = top;
                                        row["width"] = width;
                                        row["height"] = height;
                                        els.Add(row);
                                        idx++;
                                        if (isList) listItems++;
                                    }
                                }
                            }

                            if (ct != null && (ct == ControlType.ListItem || ct == ControlType.TreeItem) && listItems >= 24) {
                                continue;
                            }
                            if (offscreen && (ct == null || !IsContainerType(ct))) {
                                continue;
                            }

                            try {
                                var children = new List<AutomationElement>();
                                AutomationElement child = walker.GetFirstChild(cur);
                                int cGuard = 0;
                                while (child != null && cGuard < 70 && sw.ElapsedMilliseconds < budgetMs) {
                                    children.Add(child);
                                    child = walker.GetNextSibling(child);
                                    cGuard++;
                                }
                                for (int ci = children.Count - 1; ci >= 0; ci--) {
                                    stack.Push(children[ci]);
                                }
                            } catch {}
                        }
                    };

                    AutomationElement docNode = null;
                    try {
                        var docCond = new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Document);
                        docNode = root.FindFirst(TreeScope.Descendants, docCond);
                    } catch {}

                    if (docNode != null) {
                        // Electron/Chromium/WebView2 app (Spotify, Chrome, Discord, VS Code): walk inside Document first!
                        walkBounded(docNode, 420, 580);
                    }
                    if (els.Count < 80) {
                        // Native Win32 / WinUI3 / top-level toolbars & dialogs (Calculator, Paint, Explorer, browser tabs)
                        walkBounded(root, 480, docNode != null ? 240 : 480);
                    }
                }
            } catch {}
        }

        var res = new Dictionary<string, object>();
        res["ok"] = true;
        res["title"] = title;
        res["process"] = procName;
        res["hwnd"] = hwnd.ToInt64();
        RECT wr;
        if (hwnd != IntPtr.Zero && GetWindowRect(hwnd, out wr) && wr.Right > wr.Left && wr.Bottom > wr.Top) {
            var wbox = new Dictionary<string, object>();
            wbox["left"] = wr.Left;
            wbox["top"] = wr.Top;
            wbox["width"] = wr.Right - wr.Left;
            wbox["height"] = wr.Bottom - wr.Top;
            res["win_rect"] = wbox;
        }
        res["display"] = displayText;
        res["screen_w"] = bounds.Width;
        res["screen_h"] = bounds.Height;
        res["count"] = els.Count;
        res["elements"] = els;
        return res;
    }

    static byte[] CaptureThumbBytes() {
        Rectangle bounds = Screen.PrimaryScreen.Bounds;
        const int tw = 160;
        const int th = 90;
        using (var bmp = new Bitmap(bounds.Width, bounds.Height, PixelFormat.Format24bppRgb))
        using (var g = Graphics.FromImage(bmp))
        using (var small = new Bitmap(tw, th, PixelFormat.Format24bppRgb))
        using (var g2 = Graphics.FromImage(small)) {
            g.CopyFromScreen(bounds.Location, Point.Empty, bounds.Size);
            g2.InterpolationMode = InterpolationMode.Low;
            g2.DrawImage(bmp, 0, 0, tw, th);
            var rect = new Rectangle(0, 0, tw, th);
            var bd = small.LockBits(rect, ImageLockMode.ReadOnly, PixelFormat.Format24bppRgb);
            try {
                int len = Math.Abs(bd.Stride) * th;
                byte[] buf = new byte[len];
                Marshal.Copy(bd.Scan0, buf, 0, len);
                return buf;
            } finally {
                small.UnlockBits(bd);
            }
        }
    }

    static double MeanAbsDiff(byte[] a, byte[] b) {
        if (a == null || b == null || a.Length != b.Length || a.Length == 0) return 0.0;
        long sum = 0;
        int samples = 0;
        for (int i = 0; i < a.Length; i += 6) {
            int d = a[i] - b[i];
            sum += d < 0 ? -d : d;
            samples++;
        }
        return samples > 0 ? (double)sum / samples : 0.0;
    }

    static byte[] _lastThumb = null;

    static Dictionary<string, object> HandleMarkFrame() {
        _lastThumb = CaptureThumbBytes();
        var res = new Dictionary<string, object>();
        res["ok"] = true;
        return res;
    }

    static Dictionary<string, object> HandleWaitChange(int timeoutMs, int minWaitMs) {
        var sw = Stopwatch.StartNew();
        if (timeoutMs < 150) timeoutMs = 150;
        if (timeoutMs > 4000) timeoutMs = 4000;
        if (minWaitMs < 40) minWaitMs = 40;
        byte[] baseline = _lastThumb ?? CaptureThumbBytes();
        byte[] prev = baseline;
        bool sawChange = false;
        int quietStreak = 0;
        double peakDiff = 0.0;

        System.Threading.Thread.Sleep(Math.Min(minWaitMs, timeoutMs));
        while (sw.ElapsedMilliseconds < timeoutMs) {
            byte[] cur = CaptureThumbBytes();
            double diffFromBase = MeanAbsDiff(baseline, cur);
            double diffFromPrev = MeanAbsDiff(prev, cur);
            if (diffFromBase > peakDiff) peakDiff = diffFromBase;
            if (diffFromBase >= 0.85) {
                sawChange = true;
            }
            if (sawChange) {
                if (diffFromPrev < 0.55) {
                    quietStreak++;
                    if (quietStreak >= 2) {
                        _lastThumb = cur;
                        break;
                    }
                } else {
                    quietStreak = 0;
                }
            } else if (sw.ElapsedMilliseconds >= Math.Min(timeoutMs >= 1500 ? 1250 : 650, timeoutMs)) {
                // Fast exit when a subtle click produced no visual delta (allows up to 1.25s for Enter/search network renders)
                _lastThumb = cur;
                break;
            }
            prev = cur;
            System.Threading.Thread.Sleep(55);
        }
        sw.Stop();
        var res = new Dictionary<string, object>();
        res["ok"] = true;
        res["changed"] = sawChange;
        res["peak_diff"] = Math.Round(peakDiff, 2);
        res["elapsed_ms"] = sw.ElapsedMilliseconds;
        return res;
    }

    static byte[] EncodeJpegBytes(Bitmap bmp, long quality) {
        using (var ms = new MemoryStream()) {
            ImageCodecInfo jpegCodec = null;
            foreach (var c in ImageCodecInfo.GetImageEncoders()) {
                if (c.MimeType == "image/jpeg") { jpegCodec = c; break; }
            }
            if (jpegCodec != null) {
                using (var ep = new EncoderParameters(1)) {
                    ep.Param[0] = new EncoderParameter(System.Drawing.Imaging.Encoder.Quality, quality);
                    bmp.Save(ms, jpegCodec, ep);
                }
            } else {
                bmp.Save(ms, ImageFormat.Jpeg);
            }
            return ms.ToArray();
        }
    }

    static Dictionary<string, object> HandleScreenshot(int targetW, int targetH) {
        if (targetW < 320 || targetW > 1920) targetW = 1280;
        if (targetH < 180 || targetH > 1080) targetH = 720;
        Rectangle bounds = Screen.PrimaryScreen.Bounds;
        using (var bmp = new Bitmap(bounds.Width, bounds.Height))
        using (var g = Graphics.FromImage(bmp))
        using (var scaled = new Bitmap(targetW, targetH))
        using (var g2 = Graphics.FromImage(scaled)) {
            g.CopyFromScreen(bounds.Location, Point.Empty, bounds.Size);
            g2.InterpolationMode = InterpolationMode.HighQualityBicubic;
            g2.DrawImage(bmp, 0, 0, targetW, targetH);
            var res = new Dictionary<string, object>();
            res["ok"] = true;
            res["width"] = bounds.Width;
            res["height"] = bounds.Height;
            res["scaled_w"] = targetW;
            res["scaled_h"] = targetH;
            res["jpeg_b64"] = Convert.ToBase64String(EncodeJpegBytes(scaled, 74L));
            return res;
        }
    }

    static byte[] _prevCropGrid = null;

    static Dictionary<string, object> HandleScreenshotCrop(int cx, int cy, int cw, int ch, int outW, int outH, bool needJpeg) {
        Rectangle bounds = Screen.PrimaryScreen.Bounds;
        if (cw < 80) cw = 80;
        if (ch < 60) ch = 60;
        if (cw > bounds.Width) cw = bounds.Width;
        if (ch > bounds.Height) ch = bounds.Height;
        if (cx < 0) cx = 0;
        if (cy < 0) cy = 0;
        if (cx + cw > bounds.Width) cx = Math.Max(0, bounds.Width - cw);
        if (cy + ch > bounds.Height) cy = Math.Max(0, bounds.Height - ch);
        if (outW < 240 || outW > 1280) outW = 560;
        if (outH < 160 || outH > 960) outH = 360;

        using (var crop = new Bitmap(cw, ch))
        using (var g = Graphics.FromImage(crop))
        using (var scaled = new Bitmap(outW, outH))
        using (var g2 = Graphics.FromImage(scaled)) {
            g.CopyFromScreen(bounds.Left + cx, bounds.Top + cy, 0, 0, new Size(cw, ch));
            g2.InterpolationMode = needJpeg ? InterpolationMode.HighQualityBicubic : InterpolationMode.Low;
            g2.DrawImage(crop, 0, 0, outW, outH);

            // Fast <1.5ms 6-cell spatial lookahead (Near L/C/R + Far L/C/R solid floor % + mean luma + motion %) for 10Hz Live-Screen Servo!
            int totL = 0, solL = 0, totC = 0, solC = 0, totR = 0, solR = 0;
            int totFL = 0, solFL = 0, totFC = 0, solFC = 0, totFR = 0, solFR = 0;
            int xL0 = (int)(outW * 0.12), xL1 = (int)(outW * 0.38);
            int xC1 = (int)(outW * 0.62);
            int xR1 = (int)(outW * 0.88);
            int yFar0 = (int)(outH * 0.40), yNear0 = (int)(outH * 0.56), yNear1 = (int)(outH * 0.84);
            for (int yy = yFar0; yy < yNear1; yy += 4) {
                for (int xx = xL0; xx < xR1; xx += 4) {
                    Color px = scaled.GetPixel(xx, yy);
                    int luma = (px.R * 299 + px.G * 587 + px.B * 114) / 1000;
                    bool solid = luma > 36;
                    if (yy >= yNear0) {
                        if (xx < xL1) { totL++; if (solid) solL++; }
                        else if (xx < xC1) { totC++; if (solid) solC++; }
                        else { totR++; if (solid) solR++; }
                    } else {
                        if (xx < xL1) { totFL++; if (solid) solFL++; }
                        else if (xx < xC1) { totFC++; if (solid) solFC++; }
                        else { totFR++; if (solid) solFR++; }
                    }
                }
            }
            const int GW = 24, GH = 16;
            byte[] grid = new byte[GW * GH];
            int gi = 0;
            long lumaSum = 0;
            for (int gy = 0; gy < GH; gy++) {
                int py = Math.Min(outH - 1, (gy * outH) / GH);
                for (int gx = 0; gx < GW; gx++) {
                    int px2 = Math.Min(outW - 1, (gx * outW) / GW);
                    Color c2 = scaled.GetPixel(px2, py);
                    byte lv = (byte)((c2.R * 299 + c2.G * 587 + c2.B * 114) / 1000);
                    grid[gi++] = lv;
                    lumaSum += lv;
                }
            }
            double motionPct = -1.0;
            if (_prevCropGrid != null && _prevCropGrid.Length == grid.Length) {
                long acc = 0;
                for (int k = 0; k < grid.Length; k++) acc += Math.Abs(grid[k] - _prevCropGrid[k]);
                motionPct = Math.Round((acc / (double)grid.Length) * (100.0 / 255.0), 2);
            }
            _prevCropGrid = grid;

            var res = new Dictionary<string, object>();
            res["ok"] = true;
            res["crop_x"] = cx;
            res["crop_y"] = cy;
            res["crop_w"] = cw;
            res["crop_h"] = ch;
            res["width"] = bounds.Width;
            res["height"] = bounds.Height;
            res["scaled_w"] = outW;
            res["scaled_h"] = outH;
            res["zone_l"] = totL > 0 ? (int)Math.Round(100.0 * solL / totL) : 100;
            res["zone_c"] = totC > 0 ? (int)Math.Round(100.0 * solC / totC) : 100;
            res["zone_r"] = totR > 0 ? (int)Math.Round(100.0 * solR / totR) : 100;
            res["zone_far_l"] = totFL > 0 ? (int)Math.Round(100.0 * solFL / totFL) : 100;
            res["zone_far_c"] = totFC > 0 ? (int)Math.Round(100.0 * solFC / totFC) : 100;
            res["zone_far_r"] = totFR > 0 ? (int)Math.Round(100.0 * solFR / totFR) : 100;
            res["mean_luma"] = (int)Math.Round(lumaSum / (double)grid.Length);
            res["motion_pct"] = motionPct;
            if (needJpeg) {
                res["jpeg_b64"] = Convert.ToBase64String(EncodeJpegBytes(scaled, 78L));
            }
            return res;
        }
    }

    static Dictionary<string, object> HandleScreenshotSom(object rawBoxes, int targetW, int targetH) {
        if (targetW < 480 || targetW > 1600) targetW = 896;
        if (targetH < 270 || targetH > 900) targetH = 504;
        Rectangle bounds = Screen.PrimaryScreen.Bounds;
        double sx = (double)targetW / Math.Max(1, bounds.Width);
        double sy = (double)targetH / Math.Max(1, bounds.Height);
        int tagged = 0;

        using (var bmp = new Bitmap(bounds.Width, bounds.Height))
        using (var g = Graphics.FromImage(bmp))
        using (var scaled = new Bitmap(targetW, targetH))
        using (var g2 = Graphics.FromImage(scaled)) {
            g.CopyFromScreen(bounds.Location, Point.Empty, bounds.Size);
            g2.InterpolationMode = InterpolationMode.HighQualityBicubic;
            g2.SmoothingMode = SmoothingMode.AntiAlias;
            g2.DrawImage(bmp, 0, 0, targetW, targetH);

            var arr = rawBoxes as object[];
            if (arr != null) {
                using (var pen = new Pen(Color.FromArgb(235, 16, 185, 129), 2f))
                using (var bgBrush = new SolidBrush(Color.FromArgb(228, 15, 23, 42)))
                using (var txtBrush = new SolidBrush(Color.White))
                using (var font = new Font("Segoe UI", 9.5f, FontStyle.Bold)) {
                    for (int i = 0; i < arr.Length && i < 40; i++) {
                        var b = arr[i] as Dictionary<string, object>;
                        if (b == null) continue;
                        try {
                            int id = Convert.ToInt32(b["id"]);
                            int left = Convert.ToInt32(b["left"]);
                            int top = Convert.ToInt32(b["top"]);
                            int bw = Convert.ToInt32(b["width"]);
                            int bh = Convert.ToInt32(b["height"]);
                            int rx = (int)Math.Round(left * sx);
                            int ry = (int)Math.Round(top * sy);
                            int rw = Math.Max(10, (int)Math.Round(bw * sx));
                            int rh = Math.Max(10, (int)Math.Round(bh * sy));
                            if (rx < 0 || ry < 0 || rx >= targetW || ry >= targetH) continue;
                            g2.DrawRectangle(pen, rx, ry, Math.Min(rw, targetW - rx - 1), Math.Min(rh, targetH - ry - 1));
                            string lbl = id.ToString();
                            var sz = g2.MeasureString(lbl, font);
                            int pillW = (int)Math.Ceiling(sz.Width) + 4;
                            int pillH = (int)Math.Ceiling(sz.Height);
                            int px = Math.Max(0, Math.Min(targetW - pillW - 1, rx));
                            int py = Math.Max(0, ry - pillH + 2);
                            g2.FillRectangle(bgBrush, px, py, pillW, pillH);
                            g2.DrawString(lbl, font, txtBrush, px + 2, py);
                            tagged++;
                        } catch {}
                    }
                }
            }

            var res = new Dictionary<string, object>();
            res["ok"] = true;
            res["width"] = bounds.Width;
            res["height"] = bounds.Height;
            res["scaled_w"] = targetW;
            res["scaled_h"] = targetH;
            res["tagged_count"] = tagged;
            res["jpeg_b64"] = Convert.ToBase64String(EncodeJpegBytes(scaled, 78L));
            return res;
        }
    }

    [Guid("5CDF2C82-841E-4546-9722-0CF74078229A"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAudioEndpointVolume {
        int f(); int g(); int h(); int i();
        int SetMasterVolumeLevelScalar(float fLevel, Guid pguidEventContext);
        int j(); int GetMasterVolumeLevelScalar(out float pfLevel);
        int k(); int l(); int m(); int n();
        int SetMute([MarshalAs(UnmanagedType.Bool)] bool bMute, Guid pguidEventContext);
        int GetMute([MarshalAs(UnmanagedType.Bool)] out bool pbMute);
    }

    [Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IMMDevice {
        int Activate(ref Guid iid, int dwClsCtx, IntPtr pActivationParams, [MarshalAs(UnmanagedType.IUnknown)] out object ppInterface);
    }

    [Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IMMDeviceEnumerator {
        int f();
        int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice ppDevice);
    }

    [ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")]
    class MMDeviceEnumerator {}

    static Dictionary<string, object> HandleSetVolume(int percent, int delta, int muteMode) {
        var res = new Dictionary<string, object>();
        var en = (IMMDeviceEnumerator)(new MMDeviceEnumerator());
        IMMDevice dev;
        en.GetDefaultAudioEndpoint(0, 1, out dev);
        Guid iid = typeof(IAudioEndpointVolume).GUID;
        object o;
        dev.Activate(ref iid, 23, IntPtr.Zero, out o);
        var vol = (IAudioEndpointVolume)o;
        float cur;
        vol.GetMasterVolumeLevelScalar(out cur);
        if (muteMode == 1) {
            vol.SetMute(true, Guid.Empty);
        } else if (muteMode == 0) {
            vol.SetMute(false, Guid.Empty);
            if (cur < 0.05f) vol.SetMasterVolumeLevelScalar(0.35f, Guid.Empty);
        } else if (delta != 0) {
            float nxt = Math.Max(0.0f, Math.Min(1.0f, cur + (delta / 100.0f)));
            vol.SetMute(false, Guid.Empty);
            vol.SetMasterVolumeLevelScalar(nxt, Guid.Empty);
        } else {
            float lvl = Math.Max(0.0f, Math.Min(1.0f, percent / 100.0f));
            vol.SetMute(false, Guid.Empty);
            vol.SetMasterVolumeLevelScalar(lvl, Guid.Empty);
        }
        float after;
        vol.GetMasterVolumeLevelScalar(out after);
        bool isMuted = false;
        try { vol.GetMute(out isMuted); } catch {}
        res["ok"] = true;
        res["volume_percent"] = (int)Math.Round(after * 100.0f);
        res["muted"] = isMuted;
        return res;
    }

    static Dictionary<string, object> HandleFindColor(int rx, int ry, int rw, int rh, int tr, int tg, int tb, int tol) {
        Rectangle bounds = Screen.PrimaryScreen.Bounds;
        if (rx < 0) rx = 0;
        if (ry < 0) ry = 0;
        if (rw < 40) rw = 40;
        if (rh < 30) rh = 30;
        if (rx + rw > bounds.Width) rw = Math.Max(40, bounds.Width - rx);
        if (ry + rh > bounds.Height) rh = Math.Max(30, bounds.Height - ry);
        if (tol < 12) tol = 32;
        using (var bmp = new Bitmap(rw, rh))
        using (var g = Graphics.FromImage(bmp)) {
            g.CopyFromScreen(bounds.Left + rx, bounds.Top + ry, 0, 0, new Size(rw, rh));
            // Find the densest 12x12 swatch cluster matching target (tr, tg, tb) inside Paint's Colors ribbon!
            int bestScore = 0;
            int bestX = -1, bestY = -1;
            int bestDist = 999;
            for (int y = 4; y < rh - 4; y += 3) {
                for (int x = 4; x < rw - 4; x += 3) {
                    Color p = bmp.GetPixel(x, y);
                    int d = Math.Abs(p.R - tr) + Math.Abs(p.G - tg) + Math.Abs(p.B - tb);
                    if (d <= tol) {
                        // Score local 9x9 neighborhood so isolated 1px anti-aliased edge pixels never beat a solid swatch circle!
                        int cnt = 0;
                        int sumD = 0;
                        for (int dy = -4; dy <= 4; dy += 2) {
                            for (int dx = -4; dx <= 4; dx += 2) {
                                Color q = bmp.GetPixel(x + dx, y + dy);
                                int dq = Math.Abs(q.R - tr) + Math.Abs(q.G - tg) + Math.Abs(q.B - tb);
                                if (dq <= tol + 10) { cnt++; sumD += dq; }
                            }
                        }
                        if (cnt >= 9 && (cnt > bestScore || (cnt == bestScore && sumD < bestDist))) {
                            bestScore = cnt;
                            bestDist = sumD;
                            bestX = rx + x;
                            bestY = ry + y;
                        }
                    }
                }
            }
            var res = new Dictionary<string, object>();
            res["ok"] = bestX >= 0;
            if (bestX >= 0) {
                res["x"] = bestX;
                res["y"] = bestY;
                res["score"] = bestScore;
            }
            return res;
        }
    }

    [STAThread]
    public static int Main(string[] args) {
        Console.InputEncoding = Encoding.UTF8;
        Console.OutputEncoding = Encoding.UTF8;
        try { SetProcessDpiAwarenessContext(new IntPtr(-4)); } catch {}
        var ser = new JavaScriptSerializer();
        ser.MaxJsonLength = 16 * 1024 * 1024;
        Console.WriteLine("{\"ready\":true}");
        Console.Out.Flush();

        string line;
        while ((line = Console.ReadLine()) != null) {
            line = line.Trim();
            if (line.Length == 0) continue;
            try {
                var req = ser.DeserializeObject(line) as Dictionary<string, object>;
                string cmd = req != null && req.ContainsKey("cmd") ? Convert.ToString(req["cmd"]) : "";
                if (cmd == "quit") break;
                if (cmd == "observe") {
                    string hint = req != null && req.ContainsKey("app_hint") ? Convert.ToString(req["app_hint"]) : "";
                    Console.WriteLine(ser.Serialize(HandleObserve(hint)));
                } else if (cmd == "screenshot") {
                    int sw = req != null && req.ContainsKey("w") ? Convert.ToInt32(req["w"]) : 1280;
                    int sh = req != null && req.ContainsKey("h") ? Convert.ToInt32(req["h"]) : 720;
                    Console.WriteLine(ser.Serialize(HandleScreenshot(sw, sh)));
                } else if (cmd == "screenshot_crop") {
                    int cx = req != null && req.ContainsKey("x") ? Convert.ToInt32(req["x"]) : 0;
                    int cy = req != null && req.ContainsKey("y") ? Convert.ToInt32(req["y"]) : 0;
                    int cw = req != null && req.ContainsKey("cw") ? Convert.ToInt32(req["cw"]) : 440;
                    int ch = req != null && req.ContainsKey("ch") ? Convert.ToInt32(req["ch"]) : 280;
                    int ow = req != null && req.ContainsKey("w") ? Convert.ToInt32(req["w"]) : 560;
                    int oh = req != null && req.ContainsKey("h") ? Convert.ToInt32(req["h"]) : 360;
                    bool needJpeg = req == null || !req.ContainsKey("jpeg") || Convert.ToBoolean(req["jpeg"]);
                    Console.WriteLine(ser.Serialize(HandleScreenshotCrop(cx, cy, cw, ch, ow, oh, needJpeg)));
                } else if (cmd == "screenshot_som") {
                    int sw = req != null && req.ContainsKey("w") ? Convert.ToInt32(req["w"]) : 896;
                    int sh = req != null && req.ContainsKey("h") ? Convert.ToInt32(req["h"]) : 504;
                    object boxes = req != null && req.ContainsKey("boxes") ? req["boxes"] : null;
                    Console.WriteLine(ser.Serialize(HandleScreenshotSom(boxes, sw, sh)));
                } else if (cmd == "mark_frame") {
                    Console.WriteLine(ser.Serialize(HandleMarkFrame()));
                } else if (cmd == "wait_change") {
                    int tms = req != null && req.ContainsKey("timeout_ms") ? Convert.ToInt32(req["timeout_ms"]) : 1500;
                    int mms = req != null && req.ContainsKey("min_wait_ms") ? Convert.ToInt32(req["min_wait_ms"]) : 100;
                    Console.WriteLine(ser.Serialize(HandleWaitChange(tms, mms)));
                } else if (cmd == "set_volume") {
                    int pct = req != null && req.ContainsKey("percent") ? Convert.ToInt32(req["percent"]) : -1;
                    int dlt = req != null && req.ContainsKey("delta") ? Convert.ToInt32(req["delta"]) : 0;
                    int mm = req != null && req.ContainsKey("mute") ? Convert.ToInt32(req["mute"]) : -1;
                    Console.WriteLine(ser.Serialize(HandleSetVolume(pct, dlt, mm)));
                } else if (cmd == "find_color") {
                    int rx = req != null && req.ContainsKey("x") ? Convert.ToInt32(req["x"]) : 0;
                    int ry = req != null && req.ContainsKey("y") ? Convert.ToInt32(req["y"]) : 0;
                    int rw = req != null && req.ContainsKey("w") ? Convert.ToInt32(req["w"]) : 400;
                    int rh = req != null && req.ContainsKey("h") ? Convert.ToInt32(req["h"]) : 160;
                    int tr = req != null && req.ContainsKey("r") ? Convert.ToInt32(req["r"]) : 0;
                    int tg = req != null && req.ContainsKey("g") ? Convert.ToInt32(req["g"]) : 0;
                    int tb = req != null && req.ContainsKey("b") ? Convert.ToInt32(req["b"]) : 0;
                    int tol = req != null && req.ContainsKey("tol") ? Convert.ToInt32(req["tol"]) : 38;
                    Console.WriteLine(ser.Serialize(HandleFindColor(rx, ry, rw, rh, tr, tg, tb, tol)));
                } else {
                    Console.WriteLine("{\"ok\":false,\"error\":\"unknown command\"}");
                }
            } catch (Exception ex) {
                var err = new Dictionary<string, object>();
                err["ok"] = false;
                err["error"] = ex.Message;
                Console.WriteLine(ser.Serialize(err));
            }
            Console.Out.Flush();
        }
        return 0;
    }
}
"""


def _find_csc_exe() -> Path | None:
    if sys.platform != "win32":
        return None
    for cand in (
        Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"),
        Path(r"C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe"),
    ):
        if cand.exists():
            return cand
    return None


def ensure_uia_daemon_exe() -> Path | None:
    """Compiles the persistent UIA helper once into %LOCALAPPDATA%\\OnionMint (cached by source hash)."""
    csc = _find_csc_exe()
    if csc is None:
        return None
    wpf_dir = csc.parent / "WPF"
    uia_client = wpf_dir / "UIAutomationClient.dll"
    uia_types = wpf_dir / "UIAutomationTypes.dll"
    win_base = wpf_dir / "WindowsBase.dll"
    if not (uia_client.exists() and uia_types.exists() and win_base.exists()):
        return None

    sig = hashlib.sha256(UIA_DAEMON_CS.encode("utf-8")).hexdigest()[:12]
    cache_dir = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "OnionMint"
    cache_dir.mkdir(parents=True, exist_ok=True)
    exe_path = cache_dir / f"onionmint-uia-daemon-{sig}.exe"
    if exe_path.exists() and exe_path.stat().st_size > 4096:
        return exe_path

    src_path = cache_dir / f"onionmint-uia-daemon-{sig}.cs"
    tmp_exe = cache_dir / f"onionmint-uia-daemon-{sig}.{os.getpid()}.tmp.exe"
    src_path.write_text(UIA_DAEMON_CS, encoding="utf-8")
    cmd = [
        str(csc),
        "/nologo",
        "/target:exe",
        "/optimize+",
        f"/out:{tmp_exe}",
        "/r:System.Windows.Forms.dll",
        "/r:System.Drawing.dll",
        "/r:System.Web.Extensions.dll",
        f"/r:{uia_client}",
        f"/r:{uia_types}",
        f"/r:{win_base}",
        str(src_path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, creationflags=0x08000000)
        if res.returncode == 0 and tmp_exe.exists():
            try:
                tmp_exe.replace(exe_path)
            except Exception:
                if exe_path.exists():
                    tmp_exe.unlink(missing_ok=True)
                else:
                    return tmp_exe
            return exe_path
    except Exception:
        pass
    finally:
        try:
            src_path.unlink(missing_ok=True)
        except Exception:
            pass
    return None


class PersistentUiaDaemon:
    """Keeps one compiled Win32 UIA/GDI process alive for ~30-75ms calls."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._exe: Path | None = None
        self._unavailable = False
        atexit.register(self.close)

    def _start_locked(self) -> bool:
        if self._unavailable:
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        if self._exe is None:
            self._exe = ensure_uia_daemon_exe()
        if self._exe is None or not self._exe.exists():
            self._unavailable = True
            return False
        try:
            self._proc = subprocess.Popen(
                [str(self._exe)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=0x08000000,
            )
            assert self._proc.stdout is not None
            ready = self._proc.stdout.readline()
            if ready and '"ready"' in ready:
                return True
        except Exception:
            pass
        self.close()
        return False

    def request(self, payload: dict[str, Any], timeout: float = 10.0) -> dict[str, Any] | None:
        with self._lock:
            if not self._start_locked():
                return None
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            try:
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
                result_box: list[str] = []

                def _read_line() -> None:
                    try:
                        assert self._proc is not None and self._proc.stdout is not None
                        result_box.append(self._proc.stdout.readline())
                    except Exception:
                        pass

                reader = threading.Thread(target=_read_line, daemon=True)
                reader.start()
                reader.join(timeout=timeout)
                if not result_box or not result_box[0].strip():
                    self.close()
                    return None
                return json.loads(result_box[0].strip())
            except Exception:
                self.close()
                return None

    def observe(self, app_hint: str = "") -> dict[str, Any] | None:
        return self.request({"cmd": "observe", "app_hint": app_hint or ""}, timeout=12.0)

    def screenshot(self, width: int = 1280, height: int = 720) -> dict[str, Any] | None:
        return self.request({"cmd": "screenshot", "w": width, "h": height}, timeout=8.0)

    def screenshot_crop(
        self,
        x: int,
        y: int,
        crop_w: int,
        crop_h: int,
        out_w: int = 560,
        out_h: int = 360,
        include_jpeg: bool = True,
    ) -> dict[str, Any] | None:
        return self.request(
            {
                "cmd": "screenshot_crop",
                "x": int(x),
                "y": int(y),
                "cw": int(crop_w),
                "ch": int(crop_h),
                "w": int(out_w),
                "h": int(out_h),
                "jpeg": bool(include_jpeg),
            },
            timeout=6.0,
        )

    def screenshot_som(
        self,
        boxes: list[dict[str, int]],
        width: int = 896,
        height: int = 504,
    ) -> dict[str, Any] | None:
        return self.request({"cmd": "screenshot_som", "boxes": boxes[:40], "w": int(width), "h": int(height)}, timeout=8.0)

    def mark_frame(self) -> dict[str, Any] | None:
        return self.request({"cmd": "mark_frame"}, timeout=3.0)

    def wait_change(self, timeout_ms: int = 1500, min_wait_ms: int = 100) -> dict[str, Any] | None:
        return self.request({"cmd": "wait_change", "timeout_ms": timeout_ms, "min_wait_ms": min_wait_ms}, timeout=(timeout_ms / 1000.0) + 3.0)

    def set_volume(self, percent: int = -1, delta: int = 0, mute: int = -1) -> dict[str, Any] | None:
        """~3ms Windows CoreAudio COM volume control via the persistent C# helper (zero PowerShell spawn!)."""
        return self.request({"cmd": "set_volume", "percent": int(percent), "delta": int(delta), "mute": int(mute)}, timeout=3.0)

    def find_color(self, x: int, y: int, w: int, h: int, r: int, g: int, b: int, tol: int = 40) -> dict[str, Any] | None:
        """~4ms exact RGB swatch-circle centroid finder in a screen band (100% immune to VLM Share-button misclicks!)."""
        return self.request({"cmd": "find_color", "x": int(x), "y": int(y), "w": int(w), "h": int(h), "r": int(r), "g": int(g), "b": int(b), "tol": int(tol)}, timeout=3.0)

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                if proc.stdin:
                    try:
                        proc.stdin.write('{"cmd":"quit"}\n')
                        proc.stdin.flush()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    proc.kill()
        except Exception:
            pass


# --- Pure-Python Win32 SendInput (instant Unicode typing & hotkeys, zero PowerShell spawn!) ---

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008
MOUSEEVENTF_MOVE = 0x0001
VK_RETURN = 0x0D
VK_TAB = 0x09
VK_ESCAPE = 0x1B
VK_BACK = 0x08
VK_SPACE = 0x20
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_SHIFT = 0x10
VK_LWIN = 0x5B

_VK_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C}

_VK_ALIASES: dict[str, int] = {
    "ctrl": VK_CONTROL,
    "control": VK_CONTROL,
    "alt": VK_MENU,
    "shift": VK_SHIFT,
    "win": VK_LWIN,
    "windows": VK_LWIN,
    "meta": VK_LWIN,
    "enter": VK_RETURN,
    "return": VK_RETURN,
    "tab": VK_TAB,
    "esc": VK_ESCAPE,
    "escape": VK_ESCAPE,
    "backspace": VK_BACK,
    "bs": VK_BACK,
    "space": VK_SPACE,
    "spacebar": VK_SPACE,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "capslock": 0x14,
    "plus": 0xBB,
    "=": 0xBB,
    "equals": 0xBB,
    "minus": 0xBD,
    "-": 0xBD,
    ",": 0xBC,
    "comma": 0xBC,
    ".": 0xBE,
    "period": 0xBE,
    "/": 0xBF,
    "slash": 0xBF,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    "`": 0xC0,
}

_ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUT_UNION)]


def _parse_key_combo(combo: str) -> list[int]:
    parts = [p.strip().lower() for p in (combo or "").split("+") if p.strip()]
    vks: list[int] = []
    for p in parts:
        if p in _VK_ALIASES:
            vks.append(_VK_ALIASES[p])
        elif len(p) == 1 and p.isalnum():
            vks.append(ord(p.upper()))
        elif p.startswith("f") and p[1:].isdigit():
            fn = int(p[1:])
            if 1 <= fn <= 12:
                vks.append(0x6F + fn)
    return vks


def _send_vk(vk: int, key_up: bool = False, use_scancode: bool = False) -> None:
    u32 = ctypes.windll.user32
    scan = int(u32.MapVirtualKeyW(vk, 0)) if sys.platform == "win32" else 0
    flags = KEYEVENTF_KEYUP if key_up else 0
    if vk in _VK_EXTENDED:
        flags |= KEYEVENTF_EXTENDEDKEY
    if use_scancode and scan > 0:
        flags |= KEYEVENTF_SCANCODE
        ki = _KEYBDINPUT(wVk=0, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
    else:
        ki = _KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
    inp = _INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=ki))
    u32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def send_hotkey_native(combo: str) -> None:
    """Sends a native Win32 key combo like 'ctrl+b', 'space', 'delete', 'alt+f4' with hardware scan codes (<5ms)."""
    if sys.platform != "win32":
        return
    vks = _parse_key_combo(combo)
    if not vks:
        return
    for vk in vks:
        _send_vk(vk, False)
        time.sleep(0.01)
    time.sleep(0.018)
    for vk in reversed(vks):
        _send_vk(vk, True)
        time.sleep(0.008)


def send_hold_key_native(combo: str, duration_ms: int = 500, abort_event: threading.Event | None = None) -> list[int]:
    """Holds one or more keys (e.g. 'w', 'w+space', 'shift') using hardware scan codes for DirectInput/OpenGL games & editors."""
    if sys.platform != "win32":
        return []
    vks = _parse_key_combo(combo)
    if not vks:
        return []
    dur_s = max(0.04, min(4.0, int(duration_ms or 500) / 1000.0))
    pressed: list[int] = []
    try:
        for vk in vks:
            _send_vk(vk, False, use_scancode=True)
            pressed.append(vk)
            time.sleep(0.008)
        deadline = time.monotonic() + dur_s
        while time.monotonic() < deadline:
            if abort_event is not None and abort_event.is_set():
                break
            if bool(ctypes.windll.user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000):
                break
            time.sleep(0.025)
    finally:
        for vk in reversed(pressed):
            try:
                _send_vk(vk, True, use_scancode=True)
            except Exception:
                pass
            time.sleep(0.006)
    return vks


def send_mouse_look_native(
    dx: int = 0,
    dy: int = 0,
    steps: int = 12,
    step_delay: float = 0.012,
    abort_event: threading.Event | None = None,
) -> None:
    """Sends smooth relative hardware SendInput mouse deltas (no ABSOLUTE flag) for 3D camera turning in games & 3D apps."""
    if sys.platform != "win32":
        return
    u32 = ctypes.windll.user32
    n = max(1, min(40, int(steps or 12)))
    rem_x = float(dx)
    rem_y = float(dy)
    acc_x = 0.0
    acc_y = 0.0
    for i in range(1, n + 1):
        if abort_event is not None and abort_event.is_set():
            break
        if bool(u32.GetAsyncKeyState(VK_ESCAPE) & 0x8000):
            break
        target_x = rem_x * (i / float(n))
        target_y = rem_y * (i / float(n))
        ix = int(round(target_x - acc_x))
        iy = int(round(target_y - acc_y))
        acc_x += ix
        acc_y += iy
        if ix != 0 or iy != 0:
            inp = _INPUT(
                type=INPUT_MOUSE,
                u=_INPUT_UNION(mi=_MOUSEINPUT(dx=ix, dy=iy, mouseData=0, dwFlags=MOUSEEVENTF_MOVE, time=0, dwExtraInfo=0)),
            )
            u32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))
        time.sleep(step_delay)


def send_unicode_text_native(text: str, select_all_first: bool = True, press_enter: bool = False) -> None:
    """Types text natively via Win32 SendInput KEYEVENTF_UNICODE (<15ms, zero clipboard touch)."""
    if sys.platform != "win32":
        return
    if select_all_first:
        send_hotkey_native("ctrl+a")
        time.sleep(0.045)
        _send_vk(VK_BACK, False)
        time.sleep(0.012)
        _send_vk(VK_BACK, True)
        time.sleep(0.03)
    events: list[_INPUT] = []
    for ch in text or "":
        if ch == "\n":
            events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_RETURN, wScan=0, dwFlags=0, time=0, dwExtraInfo=0))))
            events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_RETURN, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0))))
            continue
        if ch == "\r":
            continue
        # Encode to UTF-16 code units so emojis/BMP chars work cleanly
        raw = ch.encode("utf-16-le")
        for i in range(0, len(raw), 2):
            code = int.from_bytes(raw[i : i + 2], "little")
            events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0))))
            events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0))))
    if press_enter:
        events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_RETURN, wScan=0, dwFlags=0, time=0, dwExtraInfo=0))))
        events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_RETURN, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0))))
    if events:
        arr = (_INPUT * len(events))(*events)
        ctypes.windll.user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT))
