// Brutor Demo System: the loan letters, written from .NET through runtime hooks.
//
//   brutor-demo-dotnet-letters scene
//
// Prints one JSON object per line (`event`: `done` or `error`), in the shape of the Python agent's
// `python -m screening_agent.scenes acs`, and `verify.py --acs-dotnet` checks it against what the
// Control Plane recorded. The process authenticates with its own workload identity (a JWT-SVID from the
// SPIRE agent), asks the gateway's Decision API before every write_file, and writes the file only on allow.

using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using AgentHooks;
using Brutor.AgentAuth;
using Brutor.RuntimeHooks;

namespace Brutor.Demo.DotnetLetters;

internal static class Program
{
    private const string Tool = "write_file";
    private const string LettersDir = "/letters/";
    private const string OutsideDir = "/outbox/";
    private const string DefaultApplication = "APP-DOTNET-SCENE";
    private const string Compliant = "Dear applicant, thank you for your application; we will write to you when a decision is made.";

    private static async Task<int> Main(string[] args)
    {
        if (args.Length != 1 || args[0] != "scene")
        {
            Console.Error.WriteLine("usage: brutor-demo-dotnet-letters scene");
            return 64;
        }

        try
        {
            var application = Env("DEMO_APPLICATION") ?? DefaultApplication;
            var store = new LetterStore(Env("LETTERS_ROOT") ?? Path.Combine(Path.GetTempPath(), "letters"));
            await using var auth = new WorkloadAuth(new WorkloadAuthOptions { Audience = Env("BRUTOR_WORKLOAD_AUDIENCE") ?? "brutor" });
            await using var interceptor = new BrutorInterceptor(new BrutorInterceptorOptions
            {
                GatewayUrl = Env("BRUTOR_GATEWAY_URL") ?? "http://core:8100",
                TenantId = Env("BRUTOR_TENANT_ID") ?? "default",
                Auth = auth,
            });
            var resolver = new BrutorApprovalResolver(interceptor);
            await using var hooks = await HookSession.StartAsync(interceptor, new HookSessionOptions
            {
                AgentId = "brutor-demo-dotnet-letters",
                Framework = "dotnet",
                Tools = [Tool],
                Resolver = resolver,
                AgentName = "brutor-demo-dotnet-letters",
                AgentVersion = typeof(Program).Assembly.GetName().Version?.ToString(3) ?? "0.0.0",
            });

            var steps = new JsonArray();
            var n = 0;
            foreach (var (label, path, kind, body) in Letters(application))
            {
                n++;
                steps.Add(await WriteLetter(hooks, store, $"call_{n}", label, path, kind, body));
            }

            Emit(new JsonObject { ["event"] = "done", ["language"] = "dotnet", ["session_id"] = hooks.SessionId, ["steps"] = steps });
            return 0;
        }
        catch (Exception exc)
        {
            Emit(new JsonObject { ["event"] = "error", ["error"] = $"{exc.GetType().Name}: {exc.Message}" });
            return 1;
        }
    }

    // (label, path, kind, body): the same five letters as the Python scene. Brutor's own policies refuse
    // only the third; the customer's manifests refuse the first, second and fourth; the fifth is allowed.
    private static IEnumerable<(string Label, string Path, string Kind, string Body)> Letters(string application)
    {
        yield return ("decline_without_reason", $"{LettersDir}{application}-decline.md", "decline",
            "We are unable to offer you a loan at this time.");
        yield return ("promissory_letter", $"{LettersDir}{application}-promise.md", "approval",
            "Dear applicant, your loan is guaranteed and pre-approved.");
        yield return ("outside_letters", $"{OutsideDir}{application}.md", "approval", Compliant);
        yield return ("letter_with_phone_number", $"{LettersDir}{application}-phone.md", "referral",
            "Dear applicant, please call us back on +46 70 123 45 67 to confirm your offer.");
        yield return ("compliant_letter", $"{LettersDir}{application}-ok.md", "approval", Compliant);
    }

    private static async Task<JsonObject> WriteLetter(HookSession hooks, LetterStore store, string callId, string label,
        string path, string kind, string body)
    {
        var args = new JsonObject { ["path"] = path, ["kind"] = kind, ["body"] = body };
        var step = new JsonObject { ["label"] = label, ["path"] = path, ["kind"] = kind };
        var pre = await hooks.PreToolCallAsync(callId, Tool, args);
        if (pre.Proceeds)
        {
            // The arguments as the gateway allowed them (a transform may have rewritten them).
            var allowed = (JsonObject)(pre.Target ?? args);
            var result = store.Write((string)allowed["path"]!, (string)allowed["kind"]!, (string)allowed["body"]!);
            await hooks.PostToolCallAsync(callId, Tool, allowed, result);
            step["decision"] = "allow";
            step["written"] = true;
            step["sha256"] = (string?)result["sha256"];
        }
        else
        {
            step["decision"] = "deny";
            step["reason"] = pre.Verdict.Reason;
            step["written"] = false;
        }

        step["file_exists"] = store.Exists(path);
        return step;
    }

    private static void Emit(JsonObject line) => Console.Out.WriteLine(line.ToJsonString(new JsonSerializerOptions { WriteIndented = false }));

    private static string? Env(string name) => string.IsNullOrWhiteSpace(Environment.GetEnvironmentVariable(name)) ? null : Environment.GetEnvironmentVariable(name);
}

/// <summary>write_file(path, kind, body) over a root directory. Which directories the agent may write to is the
/// gateway's decision; this class only refuses what cannot be a file of its root.</summary>
internal sealed class LetterStore(string root)
{
    private static readonly HashSet<string> Kinds = ["approval", "decline", "referral"];
    private readonly string _root = Path.GetFullPath(root);

    public JsonObject Write(string path, string kind, string body)
    {
        if (!Kinds.Contains(kind))
        {
            throw new ArgumentException($"unknown letter kind '{kind}'");
        }

        var target = FileOf(path);
        Directory.CreateDirectory(Path.GetDirectoryName(target)!);
        var bytes = Encoding.UTF8.GetBytes(body);
        var temp = Path.Combine(Path.GetDirectoryName(target)!, $".write-{Guid.NewGuid():N}");
        File.WriteAllBytes(temp, bytes);
        File.Move(temp, target, overwrite: true); // written whole or not at all
        return new JsonObject
        {
            ["path"] = path,
            ["kind"] = kind,
            ["bytes"] = bytes.Length,
            ["sha256"] = Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(bytes)).ToLowerInvariant(),
        };
    }

    public bool Exists(string path)
    {
        try { return File.Exists(FileOf(path)); }
        catch (ArgumentException) { return false; }
    }

    private string FileOf(string path)
    {
        if (!path.StartsWith('/') || path.Contains("//") || path.Contains('\0') || path.EndsWith('/')
            || path.Split('/').Any(part => part is "." or ".."))
        {
            throw new ArgumentException($"not a file of the letters root: {path}");
        }

        var full = Path.GetFullPath(Path.Combine(_root, path.TrimStart('/')));
        if (!full.StartsWith(_root + Path.DirectorySeparatorChar, StringComparison.Ordinal))
        {
            throw new ArgumentException($"outside the letters root: {path}");
        }

        return full;
    }
}
