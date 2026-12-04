using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text;

internal static class Launcher
{
    // Windows native argument parsing treats backslashes before quotes specially.
    private static string Quote(string argument)
    {
        var result = new StringBuilder("\"");
        var slashes = 0;
        foreach (var character in argument)
        {
            if (character == '\\') { slashes++; continue; }
            result.Append('\\', character == '"' ? 2 * slashes + 1 : slashes);
            result.Append(character);
            slashes = 0;
        }
        return result.Append('\\', 2 * slashes).Append('"').ToString();
    }

    private static int Main(string[] args)
    {
        var directory = AppDomain.CurrentDomain.BaseDirectory;
        try
        {
            var info = new ProcessStartInfo {
                FileName = Path.Combine(directory, "runtime", "python.exe"),
                WorkingDirectory = Path.Combine(directory, "source"),
                Arguments = "-I " + Quote(Path.Combine(directory, "source", "scripts", "lite_workbench", "serve.py")) +
                    " " + String.Join(" ", args.Select(Quote)),
                UseShellExecute = false
            };
            using (var process = Process.Start(info))
            {
                Console.CancelKeyPress += (sender, eventArgs) => { eventArgs.Cancel = true; };
                process.WaitForExit();
                return process.ExitCode;
            }
        }
        catch (Exception error)
        {
            Console.Error.WriteLine(error.Message);
            if (!Console.IsInputRedirected)
            {
                Console.Error.WriteLine("Press Enter to exit.");
                Console.ReadLine();
            }
            return 1;
        }
    }
}
