// Copyright (C) 2025 Nethesis S.r.l.
// SPDX-License-Identifier: GPL-2.0-only
// WinForms installer for the Checkmk Windows documentary inventory plugins.
// Native executables only, no PowerShell scripts in the installed payload and
// no network dependency.
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Windows.Forms;

internal sealed class DeployInventoryForm : Form
{
    private const string ConfigJson = "{\"delay\": 2592000, \"exePaths\": [], \"regPaths\": [\"Software\\\\Microsoft\\\\Windows\\\\CurrentVersion\\\\Uninstall\", \"Software\\\\Wow6432Node\\\\Microsoft\\\\Windows\\\\CurrentVersion\\\\Uninstall\"]}";
    private const string ServiceResource = "documentary_services.exe";
    private const string InventoryResource = "mk_inventory.exe";
    private const string ScheduleFile = "documentary_inventory_schedule.json";
    private const string TimePattern = "^([01]\\d|2[0-3]):[0-5]\\d$";
    private static readonly Encoding Utf8 = new UTF8Encoding(false);

    private readonly List<string> _logLines = new List<string>();
    private readonly string _logPath;
    private MonthCalendar _calendar;
    private DateTimePicker _timePicker;
    private NumericUpDown _monthsPicker;
    private TextBox _logBox;

    [STAThread]
    private static void Main()
    {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Application.Run(new DeployInventoryForm());
    }

    public DeployInventoryForm()
    {
        _logPath = Path.Combine(Path.GetTempPath(), "deploy_inventory.log");

        Text = "Documentary inventory agent setup";
        ClientSize = new Size(760, 600);
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        StartPosition = FormStartPosition.CenterScreen;
        Font = new Font("Segoe UI", 9F);

        Label dayLabel = new Label();
        dayLabel.Text = "Giorno del mese (clicca sul calendario):";
        dayLabel.Location = new Point(12, 16);
        dayLabel.AutoSize = true;

        _calendar = new MonthCalendar();
        _calendar.MaxSelectionCount = 1;
        _calendar.ShowToday = true;
        _calendar.Location = new Point(12, 38);
        _calendar.SetDate(new DateTime(DateTime.Today.Year, DateTime.Today.Month, 2));

        Label timeLabel = new Label();
        timeLabel.Text = "Ora (HH:MM):";
        timeLabel.Location = new Point(260, 16);
        timeLabel.AutoSize = true;

        _timePicker = new DateTimePicker();
        _timePicker.Format = DateTimePickerFormat.Time;
        _timePicker.ShowUpDown = true;
        _timePicker.Value = new DateTime(2000, 1, 1, 6, 0, 0);
        _timePicker.Location = new Point(260, 38);
        _timePicker.Width = 90;

        Label monthsLabel = new Label();
        monthsLabel.Text = "Periodicità (ogni N mesi):";
        monthsLabel.Location = new Point(260, 76);
        monthsLabel.AutoSize = true;

        _monthsPicker = new NumericUpDown();
        _monthsPicker.Minimum = 1;
        _monthsPicker.Maximum = 12;
        _monthsPicker.Value = 1;
        _monthsPicker.Location = new Point(260, 98);
        _monthsPicker.Width = 90;

        Button installButton = new Button();
        installButton.Text = "Installa";
        installButton.Location = new Point(12, 214);
        installButton.Size = new Size(110, 30);
        installButton.Click += delegate { RunInstall(); };

        Button statusButton = new Button();
        statusButton.Text = "Stato";
        statusButton.Location = new Point(132, 214);
        statusButton.Size = new Size(110, 30);
        statusButton.Click += delegate { RunStatus(); };

        Button uninstallButton = new Button();
        uninstallButton.Text = "Disinstalla";
        uninstallButton.Location = new Point(252, 214);
        uninstallButton.Size = new Size(110, 30);
        uninstallButton.Click += delegate { RunUninstall(); };

        _logBox = new TextBox();
        _logBox.Multiline = true;
        _logBox.ReadOnly = true;
        _logBox.WordWrap = false;
        _logBox.ScrollBars = ScrollBars.Both;
        _logBox.Location = new Point(12, 256);
        _logBox.Size = new Size(736, 332);
        _logBox.Anchor = AnchorStyles.Top | AnchorStyles.Bottom | AnchorStyles.Left | AnchorStyles.Right;
        _logBox.Font = new Font("Consolas", 9F);
        _logBox.BackColor = SystemColors.Window;

        Controls.AddRange(new Control[]
        {
            dayLabel, _calendar, timeLabel, _timePicker, monthsLabel, _monthsPicker,
            installButton, statusButton, uninstallButton, _logBox
        });

        Load += delegate { OnLoadSetup(); };
    }

    private void OnLoadSetup()
    {
        try { File.WriteAllText(_logPath, "", Utf8); }
        catch { }
        AppendLog("Started: " + Application.ExecutablePath);
        AppendLog("Log file: " + _logPath);
        try
        {
            string schedule = Path.Combine(AgentRoot(), @"config\" + ScheduleFile);
            int day;
            string time;
            int months;
            string anchor;
            if (TryReadSchedule(schedule, out day, out time, out months, out anchor))
            {
                ApplySchedule(day, time, months, anchor);
                AppendLog("Current schedule: day " + day.ToString(CultureInfo.InvariantCulture) +
                    ", time " + time + ", every " + months.ToString(CultureInfo.InvariantCulture) +
                    " month(s), anchor " + (anchor == null ? "none (every month)" : anchor));
            }
            else
            {
                ApplySchedule(2, "06:00", 1, null);
                AppendLog("No current schedule file found; using defaults.");
            }
        }
        catch (Exception error)
        {
            AppendLog("WARNING: could not read current schedule: " + error.Message);
        }
    }

    private static int ClampDayToMonth(int year, int month, int day)
    {
        if (day < 1) return 1;
        int maxDay = DateTime.DaysInMonth(year, month);
        if (day > maxDay) return maxDay;
        return day;
    }

    private void ApplySchedule(int day, string time, int months, string anchor)
    {
        DateTime today = DateTime.Today;
        if (day < 1 || day > 31) day = 2;
        if (months < 1 || months > 12) months = 1;
        int year = today.Year;
        int month = today.Month;
        if (!String.IsNullOrEmpty(anchor))
        {
            Match anchorMatch = Regex.Match(anchor, "^(\\d{4})-(\\d{2})$", RegexOptions.CultureInvariant);
            if (anchorMatch.Success)
            {
                int parsedYear = int.Parse(anchorMatch.Groups[1].Value, CultureInfo.InvariantCulture);
                int parsedMonth = int.Parse(anchorMatch.Groups[2].Value, CultureInfo.InvariantCulture);
                if (parsedYear >= 1 && parsedYear <= 9999 && parsedMonth >= 1 && parsedMonth <= 12)
                {
                    year = parsedYear;
                    month = parsedMonth;
                }
            }
        }
        // Clamp the initial calendar selection to the last day of the selected month only;
        // the day number chosen by the operator is what gets stored in the schedule.
        int effectiveDay = ClampDayToMonth(year, month, day);
        _calendar.SetDate(new DateTime(year, month, effectiveDay));
        _monthsPicker.Value = months;
        int hour = 6;
        int minute = 0;
        if (time != null && Regex.IsMatch(time, TimePattern, RegexOptions.CultureInvariant))
        {
            hour = int.Parse(time.Substring(0, 2), CultureInfo.InvariantCulture);
            minute = int.Parse(time.Substring(3, 2), CultureInfo.InvariantCulture);
        }
        _timePicker.Value = today.AddHours(hour).AddMinutes(minute);
    }

    private string Timestamp()
    {
        return DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture);
    }

    private void AppendLog(string message)
    {
        string line = Timestamp() + " " + message;
        _logLines.Add(line);
        if (_logBox != null)
        {
            _logBox.AppendText(line + Environment.NewLine);
        }
        try
        {
            File.AppendAllText(_logPath, line + Environment.NewLine, Utf8);
        }
        catch
        {
        }
    }

    private static bool TryReadSchedule(string path, out int day, out string time,
        out int months, out string anchor)
    {
        day = 0;
        time = null;
        months = 1;
        anchor = null;
        try
        {
            if (!File.Exists(path)) return false;
            string text = File.ReadAllText(path, Utf8);
            Match dayMatch = Regex.Match(text, "\"day\"\\s*:\\s*(\\d+)", RegexOptions.CultureInvariant);
            Match timeMatch = Regex.Match(text, "\"time\"\\s*:\\s*\"([^\"]*)\"", RegexOptions.CultureInvariant);
            if (!dayMatch.Success || !timeMatch.Success) return false;
            int parsedDay = int.Parse(dayMatch.Groups[1].Value, CultureInfo.InvariantCulture);
            string parsedTime = timeMatch.Groups[1].Value;
            if (parsedDay < 1 || parsedDay > 31) return false;
            if (!Regex.IsMatch(parsedTime, TimePattern, RegexOptions.CultureInvariant)) return false;
            int parsedMonths = 1;
            Match monthsMatch = Regex.Match(text, "\"months\"\\s*:\\s*(\\d+)", RegexOptions.CultureInvariant);
            if (monthsMatch.Success)
            {
                parsedMonths = int.Parse(monthsMatch.Groups[1].Value, CultureInfo.InvariantCulture);
                if (parsedMonths < 1 || parsedMonths > 12) return false;
            }
            string parsedAnchor = null;
            Match anchorMatch = Regex.Match(text, "\"anchor\"\\s*:\\s*\"([^\"]*)\"", RegexOptions.CultureInvariant);
            if (anchorMatch.Success)
            {
                Match anchorParts = Regex.Match(anchorMatch.Groups[1].Value, "^(\\d{4})-(\\d{2})$",
                    RegexOptions.CultureInvariant);
                if (!anchorParts.Success) return false;
                int parsedYear = int.Parse(anchorParts.Groups[1].Value, CultureInfo.InvariantCulture);
                int parsedMonth = int.Parse(anchorParts.Groups[2].Value, CultureInfo.InvariantCulture);
                if (parsedYear < 1 || parsedYear > 9999 || parsedMonth < 1 || parsedMonth > 12) return false;
                parsedAnchor = anchorMatch.Groups[1].Value;
            }
            day = parsedDay;
            time = parsedTime;
            months = parsedMonths;
            anchor = parsedAnchor;
            return true;
        }
        catch
        {
            return false;
        }
    }

    private bool ValidateInputs(out int day, out string time, out int months, out string anchor)
    {
        DateTime selected = _calendar.SelectionStart;
        day = selected.Day;
        time = _timePicker.Value.ToString("HH:mm", CultureInfo.InvariantCulture);
        months = (int)_monthsPicker.Value;
        anchor = selected.ToString("yyyy-MM", CultureInfo.InvariantCulture);
        if (day < 1 || day > 31)
        {
            AppendLog("ERROR: day must be between 1 and 31.");
            MessageBox.Show(this, "Scegli un giorno tra 1 e 31.", Text,
                MessageBoxButtons.OK, MessageBoxIcon.Error);
            return false;
        }
        if (months < 1 || months > 12)
        {
            AppendLog("ERROR: periodicity must be between 1 and 12 months.");
            MessageBox.Show(this, "Scegli una periodicità tra 1 e 12 mesi.", Text,
                MessageBoxButtons.OK, MessageBoxIcon.Error);
            return false;
        }
        if (!Regex.IsMatch(time, TimePattern, RegexOptions.CultureInvariant))
        {
            AppendLog("ERROR: time must be HH:MM (00:00-23:59).");
            MessageBox.Show(this, "L'ora deve essere nel formato HH:MM (00:00-23:59).", Text,
                MessageBoxButtons.OK, MessageBoxIcon.Error);
            return false;
        }
        return true;
    }

    private void RunInstall()
    {
        int day;
        string time;
        int months;
        string anchor;
        if (!ValidateInputs(out day, out time, out months, out anchor)) return;
        try
        {
            AppendLog("Mode: install (day " + day.ToString(CultureInfo.InvariantCulture) + ", time " + time +
                ", every " + months.ToString(CultureInfo.InvariantCulture) + " month(s), anchor " + anchor + ")");
            Install(day, time, months, anchor);
            MessageBox.Show(this, "Installazione completata.", Text,
                MessageBoxButtons.OK, MessageBoxIcon.Information);
        }
        catch (Exception error)
        {
            AppendLog("ERROR: " + error.Message);
            MessageBox.Show(this, "Installazione non riuscita: " + error.Message, Text,
                MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
    }

    private void RunStatus()
    {
        try
        {
            AppendLog("Mode: status");
            ShowStatus();
            AppendLog("Status complete. No changes made.");
        }
        catch (Exception error)
        {
            AppendLog("ERROR: " + error.Message);
            MessageBox.Show(this, "Lettura stato non riuscita: " + error.Message, Text,
                MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
    }

    private void RunUninstall()
    {
        try
        {
            AppendLog("Mode: uninstall");
            Uninstall();
            MessageBox.Show(this, "Disinstallazione completata.", Text,
                MessageBoxButtons.OK, MessageBoxIcon.Information);
        }
        catch (Exception error)
        {
            AppendLog("ERROR: " + error.Message);
            MessageBox.Show(this, "Disinstallazione non riuscita: " + error.Message, Text,
                MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
    }

    private static void RequireAdministrator()
    {
        using (WindowsIdentity identity = WindowsIdentity.GetCurrent())
        {
            if (!new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator))
                throw new InvalidOperationException("Administrator privileges required.");
        }
    }

    private static string AgentRoot()
    {
        return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData), @"checkmk\agent");
    }

    private static byte[] Resource(string name)
    {
        using (Stream stream = Assembly.GetExecutingAssembly().GetManifestResourceStream(name))
        {
            if (stream == null) throw new IOException("Missing embedded resource " + name);
            using (MemoryStream buffer = new MemoryStream())
            {
                stream.CopyTo(buffer);
                return buffer.ToArray();
            }
        }
    }

    private static string Sha256(byte[] data)
    {
        using (SHA256 algorithm = SHA256.Create())
        {
            byte[] hash = algorithm.ComputeHash(data);
            StringBuilder builder = new StringBuilder();
            foreach (byte item in hash)
                builder.Append(item.ToString("x2", CultureInfo.InvariantCulture));
            return builder.ToString();
        }
    }

    private static string Sha256File(string path)
    {
        using (SHA256 algorithm = SHA256.Create())
        using (FileStream stream = File.OpenRead(path))
        {
            byte[] hash = algorithm.ComputeHash(stream);
            StringBuilder builder = new StringBuilder();
            foreach (byte item in hash)
                builder.Append(item.ToString("x2", CultureInfo.InvariantCulture));
            return builder.ToString();
        }
    }

    private static string DescribeFile(string path)
    {
        if (!File.Exists(path)) return "NOT PRESENT";
        FileInfo info = new FileInfo(path);
        return String.Format(CultureInfo.InvariantCulture,
            "{0} bytes, modified {1}, sha256 {2}", info.Length,
            info.LastWriteTime.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture),
            Sha256File(path));
    }

    private static string BuildScheduleJson(int day, string time, int months, string anchor)
    {
        return "{\"day\": " + day.ToString(CultureInfo.InvariantCulture) +
            ", \"time\": \"" + time + "\", \"months\": " + months.ToString(CultureInfo.InvariantCulture) +
            ", \"anchor\": \"" + anchor + "\"}";
    }

    private static string UniqueBackupPath(string path, string suffix)
    {
        string candidate = path + suffix;
        int counter = 2;
        while (File.Exists(candidate))
        {
            candidate = path + suffix + "-" + counter.ToString(CultureInfo.InvariantCulture);
            counter++;
        }
        return candidate;
    }

    private void BackupMove(string path, string suffix)
    {
        if (!File.Exists(path)) return;
        string backup = UniqueBackupPath(path, suffix);
        File.Move(path, backup);
        AppendLog("Renamed " + path + " -> " + backup);
    }

    private void BackupCopy(string path, string suffix)
    {
        if (!File.Exists(path)) return;
        string backup = UniqueBackupPath(path, suffix);
        File.Copy(path, backup, false);
        AppendLog("Backed up " + path + " -> " + backup);
    }

    private void Install(int day, string time, int months, string anchor)
    {
        RequireAdministrator();
        string root = AgentRoot();
        string plugins = Path.Combine(root, "plugins");
        string configDir = Path.Combine(root, "config");
        string spool = Path.Combine(root, "spool");
        string legacyService = Path.Combine(plugins, "documentary_services.ps1");
        string legacyInventory = Path.Combine(plugins, "mk_inventory.ps1");
        string serviceExe = Path.Combine(plugins, ServiceResource);
        string inventoryExe = Path.Combine(plugins, InventoryResource);
        string configuration = Path.Combine(configDir, "mk_inventory_cfg.json");
        string schedule = Path.Combine(configDir, ScheduleFile);
        string suffix = ".bak-" + DateTime.Now.ToString("yyyyMMdd-HHmmss", CultureInfo.InvariantCulture) + "-inventory-deploy";

        byte[] serviceBytes = Resource(ServiceResource);
        byte[] inventoryBytes = Resource(InventoryResource);
        List<string> spoolFiles = new List<string>();
        if (Directory.Exists(spool))
        {
            spoolFiles.AddRange(Directory.GetFiles(spool, "900_inventory_spot_*.txt"));
            spoolFiles.Sort(StringComparer.OrdinalIgnoreCase);
        }

        AppendLog("Checkmk agent root: " + root);
        AppendLog("Backup suffix: " + suffix);

        Directory.CreateDirectory(plugins);
        Directory.CreateDirectory(configDir);

        // Legacy script plugins are renamed so they cannot run alongside the executables.
        BackupMove(legacyService, suffix);
        BackupMove(legacyInventory, suffix);
        BackupCopy(serviceExe, suffix);
        BackupCopy(inventoryExe, suffix);
        BackupCopy(configuration, suffix);
        BackupCopy(schedule, suffix);
        foreach (string file in spoolFiles) BackupMove(file, suffix);

        File.WriteAllBytes(serviceExe, serviceBytes);
        AppendLog("Installed " + serviceExe + " (" + serviceBytes.Length + " bytes, sha256 " +
            Sha256(serviceBytes) + ")");
        File.WriteAllBytes(inventoryExe, inventoryBytes);
        AppendLog("Installed " + inventoryExe + " (" + inventoryBytes.Length + " bytes, sha256 " +
            Sha256(inventoryBytes) + ")");
        File.WriteAllText(configuration, ConfigJson, Utf8);
        AppendLog("Wrote " + configuration);
        string scheduleJson = BuildScheduleJson(day, time, months, anchor);
        File.WriteAllText(schedule, scheduleJson, Utf8);
        AppendLog("Wrote " + schedule + ": " + scheduleJson);
        AppendLog("Legacy .ps1 plugins, if present, were renamed to dated backups and will not run alongside the executables.");
        AppendLog("Spool inventory spot files, if present, were renamed to dated backups.");
        AppendLog("Deployment complete.");
    }

    private void Uninstall()
    {
        RequireAdministrator();
        string root = AgentRoot();
        string plugins = Path.Combine(root, "plugins");
        string configDir = Path.Combine(root, "config");
        string serviceExe = Path.Combine(plugins, ServiceResource);
        string inventoryExe = Path.Combine(plugins, InventoryResource);
        string configuration = Path.Combine(configDir, "mk_inventory_cfg.json");
        string schedule = Path.Combine(configDir, ScheduleFile);
        string suffix = ".bak-" + DateTime.Now.ToString("yyyyMMdd-HHmmss", CultureInfo.InvariantCulture) + "-inventory-removed";
        string[] targets = new string[] { serviceExe, inventoryExe, configuration, schedule };

        AppendLog("Checkmk agent root: " + root);
        AppendLog("Removal suffix: " + suffix);
        foreach (string file in targets)
        {
            if (!File.Exists(file))
            {
                AppendLog("Not present: " + file);
                continue;
            }
            string backup = UniqueBackupPath(file, suffix);
            File.Move(file, backup);
            AppendLog("Moved " + file + " -> " + backup);
        }
        AppendLog("Uninstall complete. Generated configuration and schedule were preserved as dated backups (inactive).");
    }

    private void ShowStatus()
    {
        string root = AgentRoot();
        string plugins = Path.Combine(root, "plugins");
        string configDir = Path.Combine(root, "config");
        string spool = Path.Combine(root, "spool");
        string serviceExe = Path.Combine(plugins, ServiceResource);
        string inventoryExe = Path.Combine(plugins, InventoryResource);
        string configuration = Path.Combine(configDir, "mk_inventory_cfg.json");
        string schedule = Path.Combine(configDir, ScheduleFile);

        AppendLog("Checkmk inventory deployment status");
        AppendLog("Agent root: " + root + (Directory.Exists(root) ? "" : " (missing)"));

        AppendLog("Installed plugins:");
        AppendLog("  " + serviceExe + ": " + DescribeFile(serviceExe));
        AppendLog("  " + inventoryExe + ": " + DescribeFile(inventoryExe));
        AppendLog("Configuration:");
        AppendLog("  " + configuration + ": " + DescribeFile(configuration));
        ShowContent(configuration);
        AppendLog("Schedule:");
        AppendLog("  " + schedule + ": " + DescribeFile(schedule));
        ShowContent(schedule);
        AppendLog("Legacy script plugins:");
        AppendLog("  " + Path.Combine(plugins, "documentary_services.ps1") + ": " +
            DescribeFile(Path.Combine(plugins, "documentary_services.ps1")));
        AppendLog("  " + Path.Combine(plugins, "mk_inventory.ps1") + ": " +
            DescribeFile(Path.Combine(plugins, "mk_inventory.ps1")));
        AppendLog("Spool inventory spot files:");
        List<string> spoolFiles = new List<string>();
        if (Directory.Exists(spool)) spoolFiles.AddRange(Directory.GetFiles(spool, "900_inventory_spot_*.txt"));
        if (spoolFiles.Count == 0) AppendLog("  none");
        else
        {
            spoolFiles.Sort(StringComparer.OrdinalIgnoreCase);
            foreach (string file in spoolFiles) AppendLog("  " + file);
        }
        AppendLog("Embedded resources:");
        ShowEmbeddedResource(ServiceResource, serviceExe);
        ShowEmbeddedResource(InventoryResource, inventoryExe);
    }

    private void ShowContent(string path)
    {
        if (!File.Exists(path)) return;
        try { AppendLog("  content: " + File.ReadAllText(path, Utf8).Trim()); }
        catch (Exception error) { AppendLog("  content: unreadable (" + error.Message + ")"); }
    }

    private void ShowEmbeddedResource(string resourceName, string installedPath)
    {
        try
        {
            byte[] bytes = Resource(resourceName);
            string embeddedHash = Sha256(bytes);
            string state = "not installed";
            if (File.Exists(installedPath))
                state = String.Equals(embeddedHash, Sha256File(installedPath), StringComparison.OrdinalIgnoreCase)
                    ? "installed file matches embedded resource" : "installed file DIFFERS from embedded resource";
            AppendLog("  " + resourceName + ": " + bytes.Length + " bytes, sha256 " + embeddedHash + " (" + state + ")");
        }
        catch (Exception error)
        {
            AppendLog("  " + resourceName + ": unavailable (" + error.Message + ")");
        }
    }
}
