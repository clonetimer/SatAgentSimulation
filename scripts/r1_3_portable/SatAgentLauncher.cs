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

        string browserHost = host == "0.0.0.0" ? "127.0.0.1" : host;
        string baseUrl = "http://" + browserHost + ":" + port;
        Console.WriteLine("SatAgentSimulation R1.3 starting...");
        Console.WriteLine("Data directory: " + data);
        Console.WriteLine("Waiting for local service health before opening browser: " + baseUrl + "/health");
        using (Process process = Process.Start(start))
        {
            bool healthy = false;
            Exception lastError = null;
            DateTime deadline = DateTime.UtcNow.AddSeconds(120);
            while (DateTime.UtcNow < deadline)
            {
                if (process.HasExited)
                {
                    Console.Error.WriteLine("SatAgentSimulation service exited before becoming healthy (exit " + process.ExitCode + ").");
                    Console.Error.WriteLine("Check the bundled runtime, data directory and port " + port + ".");
                    return process.ExitCode == 0 ? 3 : process.ExitCode;
                }
                try
                {
                    var request = (System.Net.HttpWebRequest)System.Net.WebRequest.Create(baseUrl + "/health");
                    request.Method = "GET";
                    request.Timeout = 1500;
                    request.ReadWriteTimeout = 1500;
                    using (var response = (System.Net.HttpWebResponse)request.GetResponse())
                    using (var reader = new StreamReader(response.GetResponseStream()))
                    {
                        string payload = reader.ReadToEnd();
                        if ((int)response.StatusCode == 200 &&
                            (payload.IndexOf("\"ok\":true", StringComparison.OrdinalIgnoreCase) >= 0 ||
                             payload.IndexOf("\"status\":\"ok\"", StringComparison.OrdinalIgnoreCase) >= 0))
                        {
                            healthy = true;
                            break;
                        }
                    }
                }
                catch (Exception error) { lastError = error; }
                System.Threading.Thread.Sleep(500);
            }
            if (!healthy)
            {
                Console.Error.WriteLine("Service did not become healthy within 120 seconds; browser was not opened.");
                if (lastError != null) Console.Error.WriteLine(lastError.Message);
                try { if (!process.HasExited) process.Kill(); } catch { }
                return 4;
            }

            Console.WriteLine("Service healthy. Opening " + baseUrl + "/");
            if (!noBrowser)
            {
                try { Process.Start(new ProcessStartInfo(baseUrl + "/") { UseShellExecute = true }); }
                catch (Exception error) { Console.Error.WriteLine("Browser auto-open failed: " + error.Message); }
            }
            process.WaitForExit();
            return process.ExitCode;
        }
    }

    private static string Quote(string value) { return "\"" + value.Replace("\"", "\\\"") + "\""; }
}
