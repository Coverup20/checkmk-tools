// Copyright (C) 2025 Nethesis S.r.l.
// SPDX-License-Identifier: GPL-2.0-only
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.ServiceProcess;
using System.Text;
using System.Text.RegularExpressions;
using Microsoft.Win32;

internal static class DocumentaryServices
{
    private const string Header = "<<<documentary_services:sep(124)>>>";
    private const string ScheduleFile = "documentary_inventory_schedule.json";
    private static readonly Encoding Utf8 = new UTF8Encoding(false);

    private static string Sanitize(string text)
    {
        if (text == null) return "";
        return text.Replace('|', ' ').Replace('\r', ' ').Replace('\n', ' ').Trim();
    }

    private static string State(ServiceControllerStatus status)
    {
        switch (status)
        {
            case ServiceControllerStatus.Stopped: return "Stopped";
            case ServiceControllerStatus.StartPending: return "Start Pending";
            case ServiceControllerStatus.StopPending: return "Stop Pending";
            case ServiceControllerStatus.Running: return "Running";
            case ServiceControllerStatus.ContinuePending: return "Continue Pending";
            case ServiceControllerStatus.PausePending: return "Pause Pending";
            case ServiceControllerStatus.Paused: return "Paused";
            default: return "Unknown";
        }
    }

    private static string StartMode(string serviceName)
    {
        try
        {
            using (RegistryKey key = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Services\" + serviceName))
            {
                if (key == null) return "Unknown";
                object raw = key.GetValue("Start");
                if (raw == null) return "Unknown";
                int start = Convert.ToInt32(raw, CultureInfo.InvariantCulture);
                switch (start)
                {
                    case 0: case 1: return "Boot";
                    case 2: return "Auto";
                    case 3: return "Manual";
                    case 4: return "Disabled";
                    default: return "Unknown";
                }
            }
        }
        catch { return "Unknown"; }
    }

    private static bool Fresh(string cacheFile, string stampFile, long now, int interval)
    {
        try
        {
            if (!File.Exists(cacheFile) || !File.Exists(stampFile)) return false;
            using (StreamReader reader = new StreamReader(stampFile, Utf8))
            {
                int last = int.Parse(reader.ReadLine(), NumberStyles.Integer, CultureInfo.InvariantCulture);
                return now - last < interval;
            }
        }
        catch { return false; }
    }

    private static string ConfigDir()
    {
        string confDir = Environment.GetEnvironmentVariable("MK_CONFDIR");
        if (String.IsNullOrEmpty(confDir))
            confDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData),
                @"checkmk\agent\config");
        return confDir;
    }

    private static bool TryLoadSchedule(out int day, out int hour, out int minute,
        out int months, out bool hasAnchor, out int anchorYear, out int anchorMonth)
    {
        day = 0;
        hour = 0;
        minute = 0;
        months = 1;
        hasAnchor = false;
        anchorYear = 0;
        anchorMonth = 0;
        try
        {
            string path = Path.Combine(ConfigDir(), ScheduleFile);
            if (!File.Exists(path)) return false;
            string text = File.ReadAllText(path, Utf8);
            Match dayMatch = Regex.Match(text, "\"day\"\\s*:\\s*(\\d+)", RegexOptions.CultureInvariant);
            Match timeMatch = Regex.Match(text, "\"time\"\\s*:\\s*\"([^\"]*)\"", RegexOptions.CultureInvariant);
            if (!dayMatch.Success || !timeMatch.Success) return false;
            int parsedDay = int.Parse(dayMatch.Groups[1].Value, CultureInfo.InvariantCulture);
            Match timeParts = Regex.Match(timeMatch.Groups[1].Value, "^([01]\\d|2[0-3]):([0-5]\\d)$",
                RegexOptions.CultureInvariant);
            if (parsedDay < 1 || parsedDay > 31 || !timeParts.Success) return false;
            int parsedMonths = 1;
            Match monthsMatch = Regex.Match(text, "\"months\"\\s*:\\s*(\\d+)", RegexOptions.CultureInvariant);
            if (monthsMatch.Success)
            {
                parsedMonths = int.Parse(monthsMatch.Groups[1].Value, CultureInfo.InvariantCulture);
                if (parsedMonths < 1 || parsedMonths > 12) return false;
            }
            bool parsedHasAnchor = false;
            int parsedAnchorYear = 0;
            int parsedAnchorMonth = 0;
            Match anchorMatch = Regex.Match(text, "\"anchor\"\\s*:\\s*\"([^\"]*)\"", RegexOptions.CultureInvariant);
            if (anchorMatch.Success)
            {
                Match anchorParts = Regex.Match(anchorMatch.Groups[1].Value, "^(\\d{4})-(\\d{2})$",
                    RegexOptions.CultureInvariant);
                if (!anchorParts.Success) return false;
                parsedAnchorYear = int.Parse(anchorParts.Groups[1].Value, CultureInfo.InvariantCulture);
                parsedAnchorMonth = int.Parse(anchorParts.Groups[2].Value, CultureInfo.InvariantCulture);
                if (parsedAnchorYear < 1 || parsedAnchorYear > 9999 ||
                    parsedAnchorMonth < 1 || parsedAnchorMonth > 12) return false;
                parsedHasAnchor = true;
            }
            day = parsedDay;
            hour = int.Parse(timeParts.Groups[1].Value, CultureInfo.InvariantCulture);
            minute = int.Parse(timeParts.Groups[2].Value, CultureInfo.InvariantCulture);
            months = parsedMonths;
            hasAnchor = parsedHasAnchor;
            anchorYear = parsedAnchorYear;
            anchorMonth = parsedAnchorMonth;
            return true;
        }
        catch { return false; }
    }

    // Occurrence in the given month, clamping the day to the last day of the month.
    private static DateTime OccurrenceInMonth(int year, int month, int day, int hour, int minute)
    {
        int effectiveDay = Math.Min(day, DateTime.DaysInMonth(year, month));
        return new DateTime(year, month, effectiveDay, hour, minute, 0, DateTimeKind.Local);
    }

    private static int MonthIndex(int year, int month)
    {
        return year * 12 + (month - 1);
    }

    private static bool IsOccurrenceMonth(int year, int month, int months,
        bool hasAnchor, int anchorYear, int anchorMonth)
    {
        if (!hasAnchor) return true;
        int delta = MonthIndex(year, month) - MonthIndex(anchorYear, anchorMonth);
        int modulo = delta % months;
        if (modulo < 0) modulo += months;
        return modulo == 0;
    }

    // Most recent local occurrence of (day, hour:minute) at or before now.
    // Occurrences repeat every `months` months starting at anchor (year, month);
    // without an anchor every month is an occurrence month.
    private static DateTime LatestOccurrence(DateTime now, int day, int hour, int minute,
        int months, bool hasAnchor, int anchorYear, int anchorMonth)
    {
        int year = now.Year;
        int month = now.Month;
        int limit = hasAnchor ? months + 1 : 2;
        for (int i = 0; i < limit; i++)
        {
            if (IsOccurrenceMonth(year, month, months, hasAnchor, anchorYear, anchorMonth))
            {
                DateTime candidate = OccurrenceInMonth(year, month, day, hour, minute);
                if (candidate <= now) return candidate;
            }
            month--;
            if (month == 0) { month = 12; year--; }
        }
        month--;
        if (month == 0) { month = 12; year--; }
        return OccurrenceInMonth(year, month, day, hour, minute);
    }

    private static long LatestOccurrenceEpoch(int day, int hour, int minute,
        int months, bool hasAnchor, int anchorYear, int anchorMonth)
    {
        DateTime occurrence = LatestOccurrence(DateTime.Now, day, hour, minute,
            months, hasAnchor, anchorYear, anchorMonth);
        return new DateTimeOffset(occurrence).ToUnixTimeSeconds();
    }

    private static bool CollectedSince(string cacheFile, string stampFile, long occurrenceEpoch)
    {
        try
        {
            if (!File.Exists(cacheFile) || !File.Exists(stampFile)) return false;
            using (StreamReader reader = new StreamReader(stampFile, Utf8))
            {
                long last = long.Parse(reader.ReadLine().Trim(), NumberStyles.Integer, CultureInfo.InvariantCulture);
                return last >= occurrenceEpoch;
            }
        }
        catch { return false; }
    }

    private static void Main()
    {
        try
        {
            int interval = 2592000;
            int parsed;
            if (int.TryParse(Environment.GetEnvironmentVariable("DOCUMENTARY_SERVICES_INTERVAL"), NumberStyles.Integer,
                             CultureInfo.InvariantCulture, out parsed)) interval = parsed;
            string stateDir = Environment.GetEnvironmentVariable("MK_STATEDIR");
            if (String.IsNullOrEmpty(stateDir)) stateDir = Environment.GetEnvironmentVariable("MK_CONFDIR");
            if (String.IsNullOrEmpty(stateDir)) stateDir = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData), @"checkmk\agent\state");
            string cacheFile = Path.Combine(stateDir, "documentary_services.txt");
            string stampFile = Path.Combine(stateDir, "documentary_services.last");
            long now = DateTimeOffset.UtcNow.ToUnixTimeSeconds();
            int day, hour, minute, months, anchorYear, anchorMonth;
            bool hasAnchor;
            bool scheduled = TryLoadSchedule(out day, out hour, out minute,
                out months, out hasAnchor, out anchorYear, out anchorMonth);
            bool fresh = scheduled
                ? CollectedSince(cacheFile, stampFile, LatestOccurrenceEpoch(day, hour, minute,
                    months, hasAnchor, anchorYear, anchorMonth))
                : Fresh(cacheFile, stampFile, now, interval);
            if (fresh)
            {
                try
                {
                    foreach (string line in File.ReadAllLines(cacheFile, Utf8)) Console.WriteLine(line);
                    return;
                }
                catch { /* Collect again if cached contents cannot be read. */ }
            }
            List<string> lines = new List<string>();
            lines.Add(Header);
            bool success = false;
            try
            {
                ServiceController[] services = ServiceController.GetServices();
                try
                {
                    foreach (ServiceController service in services.OrderBy(s => s.ServiceName, StringComparer.OrdinalIgnoreCase))
                    {
                        string name = service.ServiceName;
                        lines.Add(String.Format(CultureInfo.InvariantCulture,
                            "windows|{0}|{1}|{2}||{3}||{4}|ok",
                            Sanitize(name), Sanitize(service.DisplayName), Sanitize(State(service.Status)),
                            Sanitize(StartMode(name)), now));
                    }
                    success = true;
                }
                finally { foreach (ServiceController service in services) service.Dispose(); }
            }
            catch
            {
                lines.Clear();
                lines.Add(Header);
                lines.Add(String.Format(CultureInfo.InvariantCulture,
                    "windows|__collection__||||||{0}|failed", now));
            }
            if (success)
            {
                try
                {
                    Directory.CreateDirectory(stateDir);
                    File.WriteAllText(cacheFile, String.Join("\n", lines.ToArray()) + "\n", Utf8);
                    File.WriteAllText(stampFile, now.ToString(CultureInfo.InvariantCulture), Utf8);
                }
                catch { /* Cache is best effort, just like the PowerShell plugin. */ }
            }
            foreach (string line in lines) Console.WriteLine(line);
        }
        catch
        {
            long now = DateTimeOffset.UtcNow.ToUnixTimeSeconds();
            Console.WriteLine(Header);
            Console.WriteLine("windows|__collection__||||||" + now.ToString(CultureInfo.InvariantCulture) + "|failed");
        }
    }
}
