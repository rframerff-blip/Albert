// Build with the Windows .NET Framework x64 compiler (see Build.ps1).
using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.Principal;
using System.Threading;

class AlbertSetup
{
    static int Install(string mode, bool elevated)
    {
        // The elevated child extracts only the machine script. Never accept a
        // script, installer path, or command line from the invoking user.
        string parent = elevated ? Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles)
                                 : Path.GetTempPath();
        string stage = Path.Combine(parent, "AlbertSetup-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(stage);
        try
        {
            var assembly = Assembly.GetExecutingAssembly();
            using (var stream = assembly.GetManifestResourceStream(elevated ? "machine" : "user"))
            using (var zip = new ZipArchive(stream, ZipArchiveMode.Read))
                zip.ExtractToDirectory(stage);

            string shell = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
            string script = elevated ? "Machine.ps1" : "Bootstrap.ps1";
            // The user stage may ask for an optional name. The elevated machine
            // stage stays non-interactive.
            string interact = elevated ? " -NonInteractive" : "";
            var start = new ProcessStartInfo(shell, "-NoLogo -NoProfile" + interact + " -ExecutionPolicy RemoteSigned -File \""
                + Path.Combine(stage, script) + "\" -" + mode);
            start.WorkingDirectory = stage;
            start.UseShellExecute = false;
            start.EnvironmentVariables["ALBERT_SETUP_EXE"] = assembly.Location;
            using (var child = Process.Start(start))
            {
                child.WaitForExit();
                return child.ExitCode;
            }
        }
        finally
        {
            try { Directory.Delete(stage, true); }
            catch (IOException) { Console.Error.WriteLine("Temporary files remain in " + stage); }
        }
    }

    static int Main(string[] args)
    {
        bool admin = new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator);
        bool machine = args.Length == 1 && (args[0] == "/Machine" || args[0] == "/MachineCore");
        bool core = args.Length == 1 && args[0] == "/Core";
        bool check = args.Length == 1 && args[0] == "/Check";
        int result = 1;
        try
        {
            if (args.Length != 0 && !machine && !core && !check)
                throw new Exception("Usage: AlbertSetup.exe [/Check | /Core]");
            if (admin != machine)
                throw new Exception("Start AlbertSetup normally from your Windows account, not as administrator.");
            bool created;
            using (var mutex = new Mutex(true, @"Local\AlbertSetup-" + (machine ? "Machine" : "User"), out created))
            {
                if (!created) throw new Exception("Albert setup is already running.");
                string mode = check ? "Check" : (core || (machine && args[0] == "/MachineCore")) ? "Core" : "Full";
                result = Install(mode, machine);
                GC.KeepAlive(mutex);
            }
        }
        catch (Exception ex) { Console.Error.WriteLine(ex.Message); }
        if (result != 0 && !machine && !Console.IsInputRedirected)
        {
            Console.Error.WriteLine("Setup incomplete. Review the message above. Press Enter to close.");
            Console.ReadLine();
        }
        return result;
    }
}
