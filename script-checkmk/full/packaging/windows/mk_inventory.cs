// Copyright (C) 2025 Nethesis S.r.l.
// SPDX-License-Identifier: GPL-2.0-only
// Native C# equivalent of the official Checkmk 2.5.0p24 Windows inventory
// plugin (mk_inventory.ps1). It emits the same agent sections using only
// .NET Framework 4.x APIs, so no PowerShell script is needed on the host.
using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Management;
using System.Reflection;
using System.Text;
using Microsoft.Win32;

internal static class MkInventory
{
    private static readonly string[] DefaultExePaths = new string[0];
    private static readonly string[] DefaultRegPaths = new string[]
    {
        "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall",
        "Software\\Wow6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall"
    };
    private const string ScheduleFile = "documentary_inventory_schedule.json";

    private static int _delay = 14400;
    private static string[] _exePaths = DefaultExePaths;
    private static string[] _regPaths = DefaultRegPaths;
    private static string _stateDir;
    private static string _confDir;
    private static string _remoteHost;
    private static long _timeUntil;
    private static bool _scheduled;
    private static int _scheduleDay;
    private static int _scheduleHour;
    private static int _scheduleMinute;
    private static int _scheduleMonths = 1;
    private static bool _scheduleHasAnchor;
    private static int _scheduleAnchorYear;
    private static int _scheduleAnchorMonth;

    private static int Main()
    {
        try
        {
            Run();
        }
        catch (Exception error)
        {
            try
            {
                Console.Error.WriteLine("mk_inventory: " + error.Message);
            }
            catch
            {
            }
        }
        return 0;
    }

    private static void Run()
    {
        Initialize();
        if (TooYoungAndTouchTimestamp()) return;
        _timeUntil = GetTimeUntil();

        Emit("win_cpuinfo", 58, delegate
        {
            WmiObjectList("Win32_Processor", new string[]
            {
                "Name", "Manufacturer", "Caption", "DeviceID", "MaxClockSpeed", "AddressWidth",
                "L2CacheSize", "L3CacheSize", "Architecture", "NumberOfCores",
                "NumberOfLogicalProcessors", "CurrentVoltage", "Status"
            });
        });
        Emit("win_os", 124, delegate { WmiOperatingSystem(); });
        Emit("win_bios", 58, delegate
        {
            WmiObjectList("Win32_BIOS", new string[]
            {
                "Manufacturer", "Name", "SerialNumber", "InstallDate", "BIOSVersion",
                "ListOfLanguages", "PrimaryBIOS", "ReleaseDate", "SMBIOSBIOSVersion",
                "SMBIOSMajorVersion", "SMBIOSMinorVersion"
            });
        });
        Emit("win_system", 58, delegate
        {
            WmiObjectList("Win32_SystemEnclosure", new string[]
            {
                "Manufacturer", "Name", "Model", "HotSwappable", "InstallDate", "PartNumber", "SerialNumber"
            });
        });
        Emit("win_computersystem", 58, delegate
        {
            WmiObjectList("Win32_ComputerSystem", new string[] { "Manufacturer", "Name", "Model", "InstallDate" });
        });
        Emit("win_computersystemproduct", 58, delegate
        {
            WmiObjectList("Win32_ComputerSystemProduct", new string[] { "UUID" });
        });
        Emit("win_disks", 58, delegate
        {
            WmiObjectList("Win32_DiskDrive", new string[]
            {
                "Manufacturer", "InterfaceType", "Model", "Name", "SerialNumber", "Size", "MediaType", "Signature"
            });
        });
        Emit("win_video", 58, delegate
        {
            WmiObjectList("Win32_VideoController", new string[]
            {
                "Name", "Description", "Caption", "AdapterCompatibility", "VideoModeDescription",
                "VideoProcessor", "DriverVersion", "DriverDate", "MaxMemorySupported", "AdapterRAM"
            });
        });
        Emit("win_networkadapter", 58, delegate
        {
            EmitNetworkAdapter();
            Console.WriteLine(GetIpParametersTable());
        });
        Emit("win_ip_r", 124, delegate { EmitRouteTable(); });
        Emit("win_wmi_software", 31, delegate { EmitInstallerSoftware(); });
        Emit("win_wmi_updates", 44, delegate { EmitUpdates(); });
        Emit("win_reg_uninstall", 0, delegate { EmitRegistryUninstall(); });
        Emit("win_exefiles", 124, delegate { EmitExeFiles(); });
    }

    private static void Emit(string name, int separator, Action body)
    {
        Console.WriteLine(String.Format(CultureInfo.InvariantCulture,
            "<<<{0}:sep({1}):persist({2})>>>", name, separator, _timeUntil));
        try
        {
            body();
        }
        catch (Exception error)
        {
            Console.Error.WriteLine("mk_inventory: section " + name + ": " + error.Message);
        }
    }

    private static string GetEnv(string name)
    {
        return Environment.GetEnvironmentVariable(name);
    }

    private static void Initialize()
    {
        _delay = 14400;
        _exePaths = DefaultExePaths;
        _regPaths = DefaultRegPaths;
        _stateDir = GetEnv("MK_STATEDIR");
        _confDir = GetEnv("MK_CONFDIR");
        _remoteHost = GetEnv("REMOTE_HOST");

        if (!String.IsNullOrEmpty(_confDir))
        {
            string confJson = Path.Combine(_confDir, "mk_inventory_cfg.json");
            if (File.Exists(confJson))
            {
                try
                {
                    object parsed = MiniJson.Parse(File.ReadAllText(confJson));
                    Dictionary<string, object> config = parsed as Dictionary<string, object>;
                    if (config != null)
                    {
                        object value;
                        if (config.TryGetValue("delay", out value) && value != null)
                        {
                            try { _delay = Convert.ToInt32(value, CultureInfo.InvariantCulture); }
                            catch { }
                        }
                        if (config.TryGetValue("exePaths", out value))
                            _exePaths = ToStringArray(value);
                        if (config.TryGetValue("regPaths", out value))
                            _regPaths = ToStringArray(value);
                    }
                }
                catch
                {
                }
            }
        }

        if (String.IsNullOrEmpty(_remoteHost)) _remoteHost = "local";
        if (!String.IsNullOrEmpty(_confDir) && String.IsNullOrEmpty(_stateDir)) _stateDir = _confDir;

        string scheduleDir = GetEnv("MK_CONFDIR");
        if (String.IsNullOrEmpty(scheduleDir))
            scheduleDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData),
                @"checkmk\agent\config");
        LoadSchedule(scheduleDir);
    }

    private static void LoadSchedule(string confDir)
    {
        _scheduled = false;
        _scheduleDay = 0;
        _scheduleHour = 0;
        _scheduleMinute = 0;
        _scheduleMonths = 1;
        _scheduleHasAnchor = false;
        _scheduleAnchorYear = 0;
        _scheduleAnchorMonth = 0;
        if (String.IsNullOrEmpty(confDir)) return;
        try
        {
            string path = Path.Combine(confDir, ScheduleFile);
            if (!File.Exists(path)) return;
            object parsed = MiniJson.Parse(File.ReadAllText(path));
            Dictionary<string, object> config = parsed as Dictionary<string, object>;
            if (config == null) return;
            object dayValue;
            object timeValue;
            if (!config.TryGetValue("day", out dayValue) || !config.TryGetValue("time", out timeValue)) return;
            if (dayValue == null || timeValue == null) return;
            if (dayValue is double && (double)dayValue != Math.Floor((double)dayValue)) return;
            int day = Convert.ToInt32(dayValue, CultureInfo.InvariantCulture);
            string time = Convert.ToString(timeValue, CultureInfo.InvariantCulture);
            if (day < 1 || day > 31 || time == null) return;
            string[] parts = time.Split(':');
            if (parts.Length != 2 || parts[0].Length != 2 || parts[1].Length != 2) return;
            int hour;
            int minute;
            if (!int.TryParse(parts[0], NumberStyles.None, CultureInfo.InvariantCulture, out hour)) return;
            if (!int.TryParse(parts[1], NumberStyles.None, CultureInfo.InvariantCulture, out minute)) return;
            if (hour > 23 || minute > 59) return;
            int months = 1;
            object monthsValue;
            if (config.TryGetValue("months", out monthsValue) && monthsValue != null)
            {
                if (monthsValue is double && (double)monthsValue != Math.Floor((double)monthsValue)) return;
                months = Convert.ToInt32(monthsValue, CultureInfo.InvariantCulture);
                if (months < 1 || months > 12) return;
            }
            bool hasAnchor = false;
            int anchorYear = 0;
            int anchorMonth = 0;
            object anchorValue;
            if (config.TryGetValue("anchor", out anchorValue) && anchorValue != null)
            {
                string anchorText = anchorValue as string;
                if (anchorText == null) return;
                if (anchorText.Length != 7 || anchorText[4] != '-') return;
                int parsedYear;
                int parsedMonth;
                if (!int.TryParse(anchorText.Substring(0, 4), NumberStyles.None,
                        CultureInfo.InvariantCulture, out parsedYear)) return;
                if (!int.TryParse(anchorText.Substring(5, 2), NumberStyles.None,
                        CultureInfo.InvariantCulture, out parsedMonth)) return;
                if (parsedYear < 1 || parsedYear > 9999 || parsedMonth < 1 || parsedMonth > 12) return;
                hasAnchor = true;
                anchorYear = parsedYear;
                anchorMonth = parsedMonth;
            }
            _scheduleDay = day;
            _scheduleHour = hour;
            _scheduleMinute = minute;
            _scheduleMonths = months;
            _scheduleHasAnchor = hasAnchor;
            _scheduleAnchorYear = anchorYear;
            _scheduleAnchorMonth = anchorMonth;
            _scheduled = true;
        }
        catch
        {
            _scheduled = false;
        }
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

    // First local occurrence strictly after now.
    private static DateTime NextOccurrence(DateTime now, int day, int hour, int minute,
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
                if (candidate > now) return candidate;
            }
            month++;
            if (month == 13) { month = 1; year++; }
        }
        month++;
        if (month == 13) { month = 1; year++; }
        return OccurrenceInMonth(year, month, day, hour, minute);
    }

    private static DateTime LatestOccurrence(DateTime now)
    {
        return LatestOccurrence(now, _scheduleDay, _scheduleHour, _scheduleMinute,
            _scheduleMonths, _scheduleHasAnchor, _scheduleAnchorYear, _scheduleAnchorMonth);
    }

    private static DateTime NextOccurrence(DateTime now)
    {
        return NextOccurrence(now, _scheduleDay, _scheduleHour, _scheduleMinute,
            _scheduleMonths, _scheduleHasAnchor, _scheduleAnchorYear, _scheduleAnchorMonth);
    }

    private static string[] ToStringArray(object value)
    {
        List<string> list = new List<string>();
        if (value == null) return list.ToArray();
        string text = value as string;
        if (text != null)
        {
            list.Add(text);
            return list.ToArray();
        }
        IEnumerable enumerable = value as IEnumerable;
        if (enumerable != null)
        {
            foreach (object item in enumerable)
            {
                if (item != null) list.Add(Convert.ToString(item, CultureInfo.InvariantCulture));
            }
        }
        return list.ToArray();
    }

    private static bool TooYoungAndTouchTimestamp()
    {
        if (String.IsNullOrEmpty(_stateDir)) return false;
        string timestamp = Path.Combine(_stateDir,
            "mk_inventory." + _remoteHost.Replace(":", "_"));
        try
        {
            if (_scheduled)
            {
                if (File.Exists(timestamp))
                {
                    DateTime fileDate = File.GetLastWriteTime(timestamp);
                    if (fileDate >= LatestOccurrence(DateTime.Now)) return true;
                }
            }
            else if (File.Exists(timestamp))
            {
                DateTime fileDate = File.GetLastWriteTime(timestamp);
                if (fileDate.AddSeconds(_delay) >= DateTime.Now) return true;
            }
        }
        catch
        {
        }
        try
        {
            File.WriteAllText(timestamp, "", new UTF8Encoding(false));
        }
        catch (Exception error)
        {
            Console.WriteLine("Failed to create timestamp: " + error.Message);
        }
        return false;
    }

    private static long GetTimeUntil()
    {
        long epoch = (long)(DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds;
        if (_scheduled)
        {
            // Persist until one day after the next scheduled occurrence (at most 400 days,
            // so periodicities up to 12 months are not truncated).
            DateTime next = NextOccurrence(DateTime.Now);
            long persist = new DateTimeOffset(next).ToUnixTimeSeconds() + 86400L;
            long cap = epoch + 400L * 86400L;
            if (persist > cap) persist = cap;
            if (persist < epoch + 300L) persist = epoch + 300L;
            return persist;
        }
        return epoch + _delay + 300;
    }

    // ------------------------------------------------------------------ WMI

    private static string FindProperty(ManagementBaseObject entry, string wanted)
    {
        foreach (PropertyData property in entry.Properties)
        {
            if (String.Equals(property.Name, wanted, StringComparison.OrdinalIgnoreCase))
                return property.Name;
        }
        return null;
    }

    private static object GetRaw(ManagementBaseObject entry, string property)
    {
        string actual = FindProperty(entry, property);
        if (actual == null) return null;
        return entry[actual];
    }

    private static string ValueToString(object value)
    {
        if (value == null) return "";
        string text = value as string;
        if (text != null) return text;
        if (value is DateTime)
            return SafeDmtf((DateTime)value);
        IFormattable formattable = value as IFormattable;
        if (formattable != null)
            return formattable.ToString(null, CultureInfo.InvariantCulture);
        return value.ToString();
    }

    private static bool IsDmtfDateTime(string text)
    {
        if (text == null || text.Length < 21) return false;
        for (int i = 0; i < 14; i++)
            if (!Char.IsDigit(text[i])) return false;
        if (text[14] != '.') return false;
        int position = 15;
        int fraction = 0;
        while (position < text.Length && Char.IsDigit(text[position]) && fraction < 7)
        {
            position++;
            fraction++;
        }
        if (fraction == 0) return false;
        if (position == text.Length) return true;
        if (text[position] != '+' && text[position] != '-') return false;
        if (text.Length - position - 1 != 3) return false;
        for (int i = position + 1; i < text.Length; i++)
            if (!Char.IsDigit(text[i])) return false;
        return true;
    }

    private static string SafeDmtf(DateTime dateTime)
    {
        try { return ManagementDateTimeConverter.ToDmtfDateTime(dateTime); }
        catch { return dateTime.ToString("yyyyMMddHHmmss", CultureInfo.InvariantCulture); }
    }

    private static string ConvertMaybeDmtf(string text)
    {
        if (!IsDmtfDateTime(text)) return text;
        try
        {
            DateTime dateTime = ManagementDateTimeConverter.ToDateTime(text);
            return ManagementDateTimeConverter.ToDmtfDateTime(dateTime);
        }
        catch
        {
            return text;
        }
    }

    private static string FormatWmiValue(object value)
    {
        if (value == null) return "";
        string text = value as string;
        if (text != null) return ConvertMaybeDmtf(text);
        if (value is DateTime) return SafeDmtf((DateTime)value);
        IEnumerable enumerable = value as IEnumerable;
        if (enumerable != null)
        {
            List<string> parts = new List<string>();
            foreach (object item in enumerable)
            {
                if (item == null) parts.Add("");
                else
                {
                    string itemText = item as string;
                    if (itemText != null) parts.Add(itemText);
                    else parts.Add(ValueToString(item));
                }
            }
            return String.Join(" ", parts.ToArray());
        }
        return ValueToString(value);
    }

    private static List<string> MatchingNames(ManagementBaseObject entry, string[] wanted)
    {
        List<string> names = new List<string>();
        foreach (string want in wanted)
        {
            foreach (PropertyData property in entry.Properties)
            {
                if (String.Equals(property.Name, want, StringComparison.OrdinalIgnoreCase))
                {
                    if (!names.Contains(property.Name)) names.Add(property.Name);
                    break;
                }
            }
        }
        return names;
    }

    private static void WmiObjectList(string className, string[] wanted)
    {
        ManagementObjectSearcher searcher = new ManagementObjectSearcher(
            "root\\cimv2", "SELECT * FROM " + className);
        using (searcher)
        {
            ManagementObjectCollection entries = searcher.Get();
            foreach (ManagementObject entry in entries)
            {
                using (entry)
                {
                    List<string> names = MatchingNames(entry, wanted);
                    names.Sort(StringComparer.OrdinalIgnoreCase);
                    foreach (string name in names)
                        Console.WriteLine(name + ": " + FormatWmiValue(entry[name]));
                }
            }
        }
    }

    private static List<ManagementObject> QueryAll(string className)
    {
        List<ManagementObject> list = new List<ManagementObject>();
        try
        {
            ManagementObjectSearcher searcher = new ManagementObjectSearcher(
                "root\\cimv2", "SELECT * FROM " + className);
            using (searcher)
            {
                ManagementObjectCollection entries = searcher.Get();
                foreach (ManagementObject entry in entries) list.Add(entry);
            }
        }
        catch
        {
        }
        return list;
    }

    private static void DisposeAll(List<ManagementObject> items)
    {
        foreach (ManagementObject item in items)
        {
            try { item.Dispose(); }
            catch { }
        }
    }

    private static string ReadUbr()
    {
        try
        {
            using (RegistryKey key = Registry.LocalMachine.OpenSubKey(
                @"SOFTWARE\Microsoft\Windows NT\CurrentVersion"))
            {
                if (key == null) return null;
                object raw = key.GetValue("UBR");
                if (raw == null) return null;
                string text = Convert.ToString(raw, CultureInfo.InvariantCulture);
                if (String.IsNullOrEmpty(text)) return null;
                int number;
                if (int.TryParse(text, NumberStyles.Integer, CultureInfo.InvariantCulture, out number))
                    return number == 0 ? null : number.ToString(CultureInfo.InvariantCulture);
                return text;
            }
        }
        catch
        {
            return null;
        }
    }

    private static void WmiOperatingSystem()
    {
        string[] fields = new string[]
        {
            "csname", "caption", "version", "OSArchitecture",
            "servicepackmajorversion", "ServicePackMinorVersion", "InstallDate"
        };
        string ubr = ReadUbr();
        ManagementObjectSearcher searcher = new ManagementObjectSearcher(
            "root\\cimv2", "SELECT * FROM Win32_OperatingSystem");
        using (searcher)
        {
            ManagementObjectCollection entries = searcher.Get();
            foreach (ManagementObject entry in entries)
            {
                using (entry)
                {
                    List<string> values = new List<string>();
                    foreach (string field in fields)
                    {
                        object raw = GetRaw(entry, field);
                        string value = FormatWmiValue(raw);
                        if (String.Equals(field, "version", StringComparison.OrdinalIgnoreCase) && ubr != null)
                            value = value + "." + ubr;
                        values.Add(value);
                    }
                    Console.WriteLine(String.Join("|", values.ToArray()));
                }
            }
        }
    }

    private static string GetRawString(ManagementBaseObject entry, string property)
    {
        object raw = GetRaw(entry, property);
        if (raw == null) return null;
        string text = raw as string;
        if (text != null) return text;
        return Convert.ToString(raw, CultureInfo.InvariantCulture);
    }

    private static string JoinArrayValue(object value)
    {
        if (value == null) return "";
        string text = value as string;
        if (text != null) return text;
        IEnumerable enumerable = value as IEnumerable;
        if (enumerable != null)
        {
            List<string> parts = new List<string>();
            foreach (object item in enumerable)
            {
                if (item == null) parts.Add("");
                else
                {
                    string itemText = item as string;
                    if (itemText != null) parts.Add(itemText);
                    else parts.Add(ValueToString(item));
                }
            }
            return String.Join(" ", parts.ToArray());
        }
        return ValueToString(value);
    }

    private static void EmitNetworkAdapter()
    {
        string[] wanted = new string[]
        {
            "Name", "ServiceName", "MACAddress", "AdapterType", "DeviceID", "NetworkAddresses", "Speed"
        };
        List<ManagementObject> adapters = QueryAll("Win32_NetworkAdapter");
        List<ManagementObject> configs = QueryAll("Win32_NetworkAdapterConfiguration");
        try
        {
            foreach (ManagementObject adapter in adapters)
            {
                string serviceName = GetRawString(adapter, "ServiceName");
                string macAddress = GetRawString(adapter, "MACAddress");
                if (String.Equals(serviceName, "AsyncMac", StringComparison.OrdinalIgnoreCase)) continue;
                if (String.IsNullOrEmpty(macAddress)) continue;

                List<string> names = MatchingNames(adapter, wanted);
                names.Sort(StringComparer.OrdinalIgnoreCase);
                foreach (string name in names)
                    Console.WriteLine(name + ": " + FormatWmiValue(adapter[name]));

                string adapterName = GetRawString(adapter, "Name");
                ManagementObject match = null;
                foreach (ManagementObject config in configs)
                {
                    string description = GetRawString(config, "Description");
                    if (String.Equals(description, adapterName, StringComparison.OrdinalIgnoreCase))
                    {
                        match = config;
                        break;
                    }
                }
                if (match != null)
                {
                    string address = JoinArrayValue(GetRaw(match, "IPAddress"));
                    if (!String.IsNullOrEmpty(address)) Console.WriteLine("Address: " + address);
                    string subnet = JoinArrayValue(GetRaw(match, "IPSubnet"));
                    if (!String.IsNullOrEmpty(subnet)) Console.WriteLine("Subnet: " + subnet);
                    string gateway = JoinArrayValue(GetRaw(match, "DefaultIPGateway"));
                    if (!String.IsNullOrEmpty(gateway)) Console.WriteLine("DefaultGateway: " + gateway);
                }
            }
        }
        finally
        {
            DisposeAll(adapters);
            DisposeAll(configs);
        }
    }

    private static int ToInt(object value)
    {
        if (value == null) return 0;
        try { return Convert.ToInt32(value, CultureInfo.InvariantCulture); }
        catch { return 0; }
    }

    private static string PrefixOriginName(int value)
    {
        switch (value)
        {
            case 0: return "Other";
            case 1: return "Manual";
            case 2: return "WellKnown";
            case 3: return "Dhcp";
            case 4: return "RouterAdvertisement";
            default: return value.ToString(CultureInfo.InvariantCulture);
        }
    }

    private static string SuffixOriginName(int value)
    {
        switch (value)
        {
            case 0: return "Other";
            case 1: return "Manual";
            case 2: return "WellKnown";
            case 3: return "Dhcp";
            case 4: return "Link";
            case 5: return "Random";
            default: return value.ToString(CultureInfo.InvariantCulture);
        }
    }

    private static string GetIpParametersTable()
    {
        List<string> items = new List<string>();
        try
        {
            ManagementObjectSearcher searcher = new ManagementObjectSearcher(
                "root\\StandardCimv2", "SELECT * FROM MSFT_NetIPAddress");
            using (searcher)
            {
                ManagementObjectCollection entries = searcher.Get();
                foreach (ManagementObject entry in entries)
                {
                    using (entry)
                    {
                        string ipAddress = ValueToString(GetRaw(entry, "IPAddress"));
                        string prefixOrigin = PrefixOriginName(ToInt(GetRaw(entry, "PrefixOrigin")));
                        string suffixOrigin = SuffixOriginName(ToInt(GetRaw(entry, "SuffixOrigin")));
                        items.Add(String.Format(CultureInfo.InvariantCulture,
                            "{0} {1} {2}", ipAddress, prefixOrigin, suffixOrigin));
                    }
                }
            }
        }
        catch
        {
        }
        if (items.Count > 0) return "Parameters: " + String.Join(",", items.ToArray());
        return "Parameters:";
    }

    private static void EmitRouteTable()
    {
        Dictionary<int, string> indexNames = new Dictionary<int, string>();
        List<ManagementObject> adapters = QueryAll("Win32_NetworkAdapter");
        try
        {
            foreach (ManagementObject adapter in adapters)
            {
                object index = GetRaw(adapter, "InterfaceIndex");
                if (index == null) continue;
                string name = GetRawString(adapter, "Name");
                indexNames[ToInt(index)] = name == null ? "" : name;
            }
        }
        finally
        {
            DisposeAll(adapters);
        }

        List<ManagementObject> routes = QueryAll("Win32_IP4RouteTable");
        try
        {
            foreach (ManagementObject route in routes)
            {
                int type = ToInt(GetRaw(route, "Type"));
                string typeName = "";
                if (type == 1) typeName = "other";
                else if (type == 2) typeName = "invalid";
                else if (type == 3) typeName = "direct";
                else if (type == 4) typeName = "indirect";

                string gateway = ValueToString(GetRaw(route, "NextHop"));
                string target = ValueToString(GetRaw(route, "Destination"));
                string mask = ValueToString(GetRaw(route, "Mask"));
                int interfaceIndex = ToInt(GetRaw(route, "InterfaceIndex"));
                string device;
                if (!indexNames.TryGetValue(interfaceIndex, out device)) device = "";
                if (device == null) device = "";
                if (!String.IsNullOrEmpty(device))
                    Console.WriteLine(typeName + "|" + target + "|" + mask + "|" + gateway + "|" + device);
            }
        }
        finally
        {
            DisposeAll(routes);
        }
    }

    // --------------------------------------------------- Windows Installer

    private static void EmitInstallerSoftware()
    {
        string[] fields = new string[] { "ProductName", "Publisher", "VersionString", "InstallDate", "Language" };
        Type installerType = null;
        object installer = null;
        try
        {
            installerType = Type.GetTypeFromProgID("WindowsInstaller.Installer");
            if (installerType != null) installer = Activator.CreateInstance(installerType);
        }
        catch
        {
            installer = null;
        }
        if (installer == null || installerType == null)
        {
            Console.WriteLine("Cannot list installed software: Windows Installer COM object is unavailable.");
            return;
        }

        bool productsEx = false;
        object products = null;
        try
        {
            products = installerType.InvokeMember("ProductsEx",
                BindingFlags.InvokeMethod | BindingFlags.GetProperty,
                null, installer, new object[] { "", "s-1-1-0", 7 });
            productsEx = true;
        }
        catch
        {
            productsEx = false;
            try
            {
                products = installerType.InvokeMember("Products",
                    BindingFlags.InvokeMethod | BindingFlags.GetProperty,
                    null, installer, null);
            }
            catch (Exception error)
            {
                Console.WriteLine("Cannot list installed software: " + UnwrapMessage(error));
                return;
            }
        }
        if (products == null) return;

        List<object> items = ToComItemList(products);
        foreach (object item in items)
            EmitInstallerProduct(installerType, installer, item, fields, productsEx);
    }

    private static List<object> ToComItemList(object collection)
    {
        List<object> items = new List<object>();
        if (collection == null) return items;
        string text = collection as string;
        if (text != null)
        {
            items.Add(text);
            return items;
        }
        IEnumerable enumerable = collection as IEnumerable;
        if (enumerable != null)
        {
            foreach (object item in enumerable)
                if (item != null) items.Add(item);
            return items;
        }
        int count = -1;
        try
        {
            object rawCount = collection.GetType().InvokeMember("Count",
                BindingFlags.GetProperty | BindingFlags.InvokeMethod, null, collection, null);
            if (rawCount != null) count = Convert.ToInt32(rawCount, CultureInfo.InvariantCulture);
        }
        catch
        {
            count = -1;
        }
        if (count >= 0)
        {
            for (int index = 0; index < count; index++)
            {
                try
                {
                    object item = collection.GetType().InvokeMember("Item",
                        BindingFlags.GetProperty | BindingFlags.InvokeMethod, null, collection,
                        new object[] { index });
                    if (item != null) items.Add(item);
                }
                catch
                {
                }
            }
            return items;
        }
        items.Add(collection);
        return items;
    }

    private static string UnwrapMessage(Exception error)
    {
        if (error is TargetInvocationException && error.InnerException != null)
            return error.InnerException.Message;
        return error.Message;
    }

    private static void EmitInstallerProduct(Type installerType, object installer, object item,
        string[] fields, bool productsEx)
    {
        try
        {
            List<string> values = new List<string>();
            if (productsEx)
            {
                foreach (string field in fields)
                {
                    object value = item.GetType().InvokeMember("InstallProperty",
                        BindingFlags.InvokeMethod | BindingFlags.GetProperty, null, item,
                        new object[] { field });
                    values.Add(ValueToString(value));
                }
            }
            else
            {
                string productCode = ValueToString(item);
                foreach (string field in fields)
                {
                    object value = installerType.InvokeMember("ProductInfo",
                        BindingFlags.InvokeMethod | BindingFlags.GetProperty, null, installer,
                        new object[] { productCode, field });
                    values.Add(ValueToString(value));
                }
            }
            Console.WriteLine(String.Join("\u001f", values.ToArray()));
        }
        catch
        {
        }
    }

    // -------------------------------------------------------- Windows updates

    private static string FormatHotFixDate(object raw)
    {
        if (raw == null) return "";
        if (raw is DateTime)
            return ((DateTime)raw).ToString("M/d/yyyy", CultureInfo.InvariantCulture);
        string text = ValueToString(raw);
        if (text.Length == 0) return "";
        if (IsDmtfDateTime(text))
        {
            try
            {
                return ManagementDateTimeConverter.ToDateTime(text)
                    .ToString("M/d/yyyy", CultureInfo.InvariantCulture);
            }
            catch
            {
            }
        }
        DateTime parsed;
        if (DateTime.TryParse(text, CultureInfo.CurrentCulture, DateTimeStyles.None, out parsed))
            return parsed.ToString("M/d/yyyy", CultureInfo.InvariantCulture);
        if (DateTime.TryParse(text, CultureInfo.InvariantCulture, DateTimeStyles.None, out parsed))
            return parsed.ToString("M/d/yyyy", CultureInfo.InvariantCulture);
        return text;
    }

    private static void EmitUpdates()
    {
        Console.WriteLine("Node,Description,HotFixID,InstalledOn");
        string computerName = "";
        List<ManagementObject> systems = QueryAll("Win32_ComputerSystem");
        try
        {
            if (systems.Count > 0) computerName = ValueToString(GetRaw(systems[0], "Name"));
        }
        finally
        {
            DisposeAll(systems);
        }

        List<ManagementObject> fixes = QueryAll("Win32_QuickFixEngineering");
        try
        {
            foreach (ManagementObject fix in fixes)
            {
                string description = ValueToString(GetRaw(fix, "Description"));
                string hotFixId = ValueToString(GetRaw(fix, "HotFixID"));
                string installedOn = FormatHotFixDate(GetRaw(fix, "InstalledOn"));
                Console.WriteLine(computerName + "," + description + "," + hotFixId + "," + installedOn);
            }
        }
        finally
        {
            DisposeAll(fixes);
        }
    }

    // ------------------------------------------------------ Registry uninstall

    private static void EmitRegistryUninstall()
    {
        foreach (string path in _regPaths)
        {
            if (String.IsNullOrEmpty(path)) continue;
            RegistryKey baseKey = null;
            try
            {
                baseKey = Registry.LocalMachine.OpenSubKey(path, false);
                if (baseKey == null) continue;
                string[] subkeyNames = baseKey.GetSubKeyNames();
                foreach (string subkeyName in subkeyNames)
                {
                    RegistryKey subkey = null;
                    try
                    {
                        subkey = baseKey.OpenSubKey(subkeyName, false);
                        if (subkey != null) EmitRegistryRow(subkey, subkeyName);
                    }
                    catch
                    {
                    }
                    finally
                    {
                        if (subkey != null) subkey.Close();
                    }
                }
            }
            catch
            {
            }
            finally
            {
                if (baseKey != null) baseKey.Close();
            }
        }
    }

    private static void EmitRegistryRow(RegistryKey subkey, string childName)
    {
        string[] variables = new string[]
        {
            "DisplayName", "Publisher", "InstallLocation", "PSChildName",
            "DisplayVersion", "EstimatedSize", "InstallDate", "Language"
        };
        List<string> values = new List<string>();
        bool booleanContent = false;
        foreach (string variable in variables)
        {
            string value = "";
            bool stringContent = false;
            if (variable == "PSChildName")
            {
                value = childName == null ? "" : childName;
                stringContent = true;
            }
            else if (variable == "Language")
            {
                object raw = subkey.GetValue("Language");
                if (raw != null)
                {
                    value = Convert.ToString(raw, CultureInfo.InvariantCulture);
                    stringContent = true;
                }
            }
            else
            {
                object raw = subkey.GetValue(variable);
                string rawString = raw as string;
                if (rawString != null)
                {
                    value = rawString;
                    stringContent = true;
                }
            }
            if (value == null) value = "";
            value = value.Replace("\0", "");
            if (variable != "PSChildName" && stringContent) booleanContent = true;
            values.Add(value);
        }
        if (booleanContent)
            Console.WriteLine(String.Join("\0", values.ToArray()));
    }

    // ------------------------------------------------------------- Exe files

    private static void EmitExeFiles()
    {
        foreach (string path in _exePaths)
        {
            if (String.IsNullOrEmpty(path)) continue;
            try
            {
                if (Directory.Exists(path)) RecurseFolderForExecs(path);
            }
            catch
            {
            }
        }
    }

    private static void RecurseFolderForExecs(string folder)
    {
        string[] files;
        try { files = Directory.GetFiles(folder); }
        catch { files = new string[0]; }
        Array.Sort(files, StringComparer.OrdinalIgnoreCase);
        foreach (string file in files)
        {
            if (!String.Equals(Path.GetExtension(file), ".exe", StringComparison.OrdinalIgnoreCase))
                continue;
            try
            {
                FileInfo info = new FileInfo(file);
                string writeTime = info.LastWriteTime.ToString("M/d/yyyy HH:mm:ss", CultureInfo.InvariantCulture);
                string fileVersion = "";
                try
                {
                    FileVersionInfo versionInfo = FileVersionInfo.GetVersionInfo(file);
                    int major = versionInfo.FileMajorPart;
                    int minor = versionInfo.FileMinorPart;
                    int build = versionInfo.FileBuildPart;
                    int privatePart = versionInfo.FilePrivatePart;
                    if (major >= 0 && minor >= 0 && build >= 0 && privatePart >= 0)
                        fileVersion = new Version(major, minor, build, privatePart).ToString();
                }
                catch
                {
                }
                Console.WriteLine(info.FullName + "|" + writeTime + "|" +
                    info.Length.ToString(CultureInfo.InvariantCulture) + "||" + fileVersion + "|");
            }
            catch
            {
            }
        }
        string[] directories;
        try { directories = Directory.GetDirectories(folder); }
        catch { directories = new string[0]; }
        Array.Sort(directories, StringComparer.OrdinalIgnoreCase);
        foreach (string directory in directories) RecurseFolderForExecs(directory);
    }

    // ------------------------------------------------------------- Mini JSON

    private sealed class MiniJson
    {
        private readonly string _text;
        private int _position;

        private MiniJson(string text)
        {
            _text = text;
            _position = 0;
        }

        public static object Parse(string text)
        {
            if (text == null) return null;
            MiniJson parser = new MiniJson(text);
            parser.SkipWhitespace();
            if (parser._position >= parser._text.Length) return null;
            object value = parser.ParseValue();
            parser.SkipWhitespace();
            return value;
        }

        private void SkipWhitespace()
        {
            while (_position < _text.Length && Char.IsWhiteSpace(_text[_position]))
                _position++;
        }

        private object ParseValue()
        {
            SkipWhitespace();
            if (_position >= _text.Length) return null;
            char current = _text[_position];
            if (current == '{') return ParseObject();
            if (current == '[') return ParseArray();
            if (current == '"') return ParseString();
            if (current == 't' && Match("true")) return true;
            if (current == 'f' && Match("false")) return false;
            if (current == 'n' && Match("null")) return null;
            return ParseNumber();
        }

        private bool Match(string literal)
        {
            if (_position + literal.Length > _text.Length) return false;
            if (String.CompareOrdinal(_text, _position, literal, 0, literal.Length) != 0) return false;
            _position += literal.Length;
            return true;
        }

        private Dictionary<string, object> ParseObject()
        {
            Dictionary<string, object> result = new Dictionary<string, object>();
            _position++;
            SkipWhitespace();
            if (_position < _text.Length && _text[_position] == '}')
            {
                _position++;
                return result;
            }
            while (_position < _text.Length)
            {
                SkipWhitespace();
                string key = ParseString();
                SkipWhitespace();
                if (_position >= _text.Length || _text[_position] != ':') break;
                _position++;
                object value = ParseValue();
                if (key != null) result[key] = value;
                SkipWhitespace();
                if (_position < _text.Length && _text[_position] == ',')
                {
                    _position++;
                    continue;
                }
                if (_position < _text.Length && _text[_position] == '}')
                {
                    _position++;
                    break;
                }
                break;
            }
            return result;
        }

        private List<object> ParseArray()
        {
            List<object> result = new List<object>();
            _position++;
            SkipWhitespace();
            if (_position < _text.Length && _text[_position] == ']')
            {
                _position++;
                return result;
            }
            while (_position < _text.Length)
            {
                object value = ParseValue();
                result.Add(value);
                SkipWhitespace();
                if (_position < _text.Length && _text[_position] == ',')
                {
                    _position++;
                    continue;
                }
                if (_position < _text.Length && _text[_position] == ']')
                {
                    _position++;
                    break;
                }
                break;
            }
            return result;
        }

        private string ParseString()
        {
            if (_position >= _text.Length || _text[_position] != '"') return null;
            _position++;
            StringBuilder builder = new StringBuilder();
            while (_position < _text.Length)
            {
                char current = _text[_position++];
                if (current == '"') return builder.ToString();
                if (current != '\\')
                {
                    builder.Append(current);
                    continue;
                }
                if (_position >= _text.Length) break;
                char escape = _text[_position++];
                if (escape == '"') builder.Append('"');
                else if (escape == '\\') builder.Append('\\');
                else if (escape == '/') builder.Append('/');
                else if (escape == 'b') builder.Append('\b');
                else if (escape == 'f') builder.Append('\f');
                else if (escape == 'n') builder.Append('\n');
                else if (escape == 'r') builder.Append('\r');
                else if (escape == 't') builder.Append('\t');
                else if (escape == 'u' && _position + 4 <= _text.Length)
                {
                    string hex = _text.Substring(_position, 4);
                    int code;
                    if (int.TryParse(hex, NumberStyles.HexNumber, CultureInfo.InvariantCulture, out code))
                    {
                        builder.Append((char)code);
                        _position += 4;
                    }
                }
            }
            return builder.ToString();
        }

        private object ParseNumber()
        {
            int start = _position;
            while (_position < _text.Length)
            {
                char current = _text[_position];
                if ((current >= '0' && current <= '9') || current == '-' || current == '+' ||
                    current == '.' || current == 'e' || current == 'E')
                    _position++;
                else
                    break;
            }
            if (_position == start) return null;
            string token = _text.Substring(start, _position - start);
            double number;
            if (double.TryParse(token, NumberStyles.Float, CultureInfo.InvariantCulture, out number))
                return number;
            return null;
        }
    }
}
