using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices;

namespace Mirqab.Client;

internal static class ProcessTree
{
    private const int SigTerm = 15;
    private static readonly TimeSpan PollInterval = TimeSpan.FromMilliseconds(50);
    private static readonly TimeSpan StartTimeTolerance = TimeSpan.FromSeconds(1);

    /// <summary>
    /// Sends SIGTERM to the process and its descendants, waits up to <paramref name="gracePeriod"/> for them to exit and
    /// kills what is left. Where SIGTERM does not exist the tree is killed at once.
    /// </summary>
    public static async Task StopAsync(Process process, TimeSpan gracePeriod)
    {
        if (!(OperatingSystem.IsLinux() || OperatingSystem.IsMacOS()) || HasExited(process))
        {
            Kill(process);
            return;
        }

        // The descendants are listed first: they can no longer be found once the process that started them has exited.
        var descendants = Descendants(process.Id);
        _ = SendSignal(process.Id, SigTerm);
        foreach (var descendant in descendants.Where(IsRunning))
        {
            _ = SendSignal(descendant.Id, SigTerm);
        }

        var elapsed = Stopwatch.StartNew();
        while (elapsed.Elapsed < gracePeriod && (!HasExited(process) || descendants.Any(IsRunning)))
        {
            await Task.Delay(PollInterval).ConfigureAwait(false);
        }

        Kill(process);
        foreach (var descendant in descendants)
        {
            using var running = Find(descendant);
            if (running is not null)
            {
                Kill(running);
            }
        }
    }

    public static void Kill(Process process)
    {
        try
        {
            if (!process.HasExited)
            {
                process.Kill(entireProcessTree: true);
            }
        }
        catch (InvalidOperationException)
        {
        }
        catch (Win32Exception)
        {
        }
        catch (AggregateException)
        {
        }
    }

    private static bool HasExited(Process process)
    {
        try
        {
            return process.HasExited;
        }
        catch (InvalidOperationException)
        {
            return true;
        }
    }

    private static List<Descendant> Descendants(int rootId)
    {
        var childrenOf = OperatingSystem.IsLinux() ? LinuxChildren() : MacChildren;
        var found = new List<Descendant>();
        var parents = new Queue<int>([rootId]);
        var seen = new HashSet<int> { rootId };
        while (parents.TryDequeue(out var parent))
        {
            foreach (var id in childrenOf(parent).Where(seen.Add))
            {
                parents.Enqueue(id);
                if (StartTime(id) is { } startTime)
                {
                    found.Add(new Descendant(id, startTime));
                }
            }
        }

        return found;
    }

    private static Func<int, IEnumerable<int>> LinuxChildren()
    {
        var children = new List<(int Id, int ParentId)>();
        foreach (var directory in Directory.EnumerateDirectories("/proc"))
        {
            if (!int.TryParse(Path.GetFileName(directory), NumberStyles.None, CultureInfo.InvariantCulture, out var id))
            {
                continue;
            }

            if (ReadStat(id) is { } stat)
            {
                children.Add((id, stat.ParentId));
            }
        }

        var byParent = children.ToLookup(child => child.ParentId, child => child.Id);
        return parent => byParent[parent];
    }

    private static LinuxStat? ReadStat(int id)
    {
        try
        {
            return ParseStat(File.ReadAllText(string.Create(CultureInfo.InvariantCulture, $"/proc/{id}/stat")));
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            return null;
        }
    }

    internal static LinuxStat ParseStat(string stat)
    {
        // "pid (name) state ppid …"; the name may contain spaces and parentheses.
        var fields = stat[(stat.LastIndexOf(')') + 1)..].Split(' ', StringSplitOptions.RemoveEmptyEntries);
        return new LinuxStat(fields[0][0], int.Parse(fields[1], CultureInfo.InvariantCulture));
    }

    private static IEnumerable<int> MacChildren(int parentId)
    {
        var ids = new int[1024];
        _ = ListChildProcesses(parentId, ids, ids.Length * sizeof(int));
        return ids.TakeWhile(id => id > 0);
    }

    private static bool IsRunning(Descendant descendant)
    {
        using var process = Find(descendant);
        return process is not null;
    }

    private static Process? Find(Descendant descendant)
    {
        // The start time tells the descendant from a later process that was given the same id.
        return StartTime(descendant.Id) is { } startTime && (startTime - descendant.StartTime).Duration() < StartTimeTolerance
            ? GetProcess(descendant.Id)
            : null;
    }

    private static DateTime? StartTime(int id)
    {
        // A process that has exited keeps its /proc entry until its parent reaps it.
        if (OperatingSystem.IsLinux() && ReadStat(id) is { HasExited: true })
        {
            return null;
        }

        using var process = GetProcess(id);
        try
        {
            return process is null || process.HasExited ? null : process.StartTime;
        }
        catch (Exception ex) when (ex is InvalidOperationException or Win32Exception)
        {
            return null;
        }
    }

    private static Process? GetProcess(int id)
    {
        try
        {
            return Process.GetProcessById(id);
        }
        catch (ArgumentException)
        {
            return null;
        }
    }

    [DllImport("libc", EntryPoint = "kill")]
    private static extern int SendSignal(int processId, int signal);

    [DllImport("libproc", EntryPoint = "proc_listchildpids")]
    private static extern int ListChildProcesses(int parentId, [Out] int[] ids, int size);

    private readonly record struct Descendant(int Id, DateTime StartTime);

    internal readonly record struct LinuxStat(char State, int ParentId)
    {
        public bool HasExited => State is 'Z' or 'X';
    }
}
