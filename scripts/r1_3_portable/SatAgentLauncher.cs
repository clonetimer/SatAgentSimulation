using System;
using System.Diagnostics;
using System.IO;

internal static class SatAgentLauncher
{
    private static int Main(string[] args)
    {
        string root = AppDomain.CurrentDomain.BaseDirectory;
        string source = Path.Combine(root, "source");
        string python = Path.Combine(root, "runtime", "python.exe");
        if (!File.Exists(python) || !Directory.Exists(source))
        {
            Console.Error.WriteLine("R1.3 portable runtime is incomplete. Keep the EXE beside source/ and runtime/.");
            return 2;
        }

        string host = "127.0.0.1";
        string port = "8000";
        string data = Path.Combine(root, "data");
        bool noBrowser = false;
        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--lan") host = "0.0.0.0";
            else if (args[i] == "--no-browser") noBrowser = true;
            else if (args[i] == "--host" && i + 1 < args.Length) host = args[++i];
            else if (args[i] == "--port" && i + 1 < args.Length) port = args[++i];
            else if (args[i] == "--data-dir" && i + 1 < args.Length) data = Path.GetFullPath(args[++i]);
            else if (args[i] == "--help")
            {
                Console.WriteLine("SatAgentSimulation R1.3 launcher: [--host 127.0.0.1|0.0.0.0] [--port 8000] [--data-dir PATH] [--no-browser] [--lan]");
                return 0;
            }
        }

        Directory.CreateDirectory(data);
        string artifacts = Path.Combine(data, "artifacts");
        string runs = Path.Combine(data, "runs");
        Directory.CreateDirectory(artifacts);
        Directory.CreateDirectory(runs);

        var start = new ProcessStartInfo();
        start.FileName = python;
        start.WorkingDirectory = source;
        start.UseShellExecute = false;
        start.Arguments = "-m sat_sim.agent_cli serve --host " + Quote(host) +
            " --port " + Quote(port) + " --runs-root " + Quote(runs) +
            " --artifacts-root " + Quote(artifacts);
        start.EnvironmentVariables["PYTHONPATH"] = Path.Combine(source, "src");
        start.EnvironmentVariables["PYTHONUTF8"] = "1";
        start.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        start.EnvironmentVariables["PYTHONHOME"] = Path.Combine(root, "runtime");
        start.EnvironmentVariables["SAT_SIM_INTERACTIVE_ENABLED"] = "1";

        Console.WriteLine("SatAgentSimulation R1.3 starting...");
        Console.WriteLine("Data directory: " + data);
        Console.WriteLine("URL: http://" + (host == "0.0.0.0" ? "127.0.0.1" : host) + ":" + port + "/");
        using (Process process = Process.Start(start))
        {
            if (!noBrowser)
            {
                try { Process.Start(new ProcessStartInfo("http://" + (host == "0.0.0.0" ? "127.0.0.1" : host) + ":" + port + "/") { UseShellExecute = true }); }
                catch { }
            }
            process.WaitForExit();
            return process.ExitCode;
        }
    }

    private static string Quote(string value) { return "\"" + value.Replace("\"", "\\\"") + "\""; }
}
