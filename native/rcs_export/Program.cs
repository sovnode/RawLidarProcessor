// rcs_export: write one cloud to several formats with the Ray2RCS engine, analysing it once.
//
//   rcs_export INPUT --out a.rcs --out b.e57 [--units meters|feet|inches|mm] [--origin lower-left|walk-start|raw]
//              [--no-level] [--no-square] [--no-normals] [--engine builtin|auto|adsk]
//
// Progress lines go to stdout as "PROGRESS <file> <stage> <percent>"; each finished file prints
// "RESULT <json>". The format is chosen by the output extension: .rcs .e57 .ply .pcd .las .pts .xyz
using System.Globalization;
using System.Text.Json;

namespace Ray2RCS;

internal static class Program
{
    private static int Main(string[] args)
    {
        CultureInfo.DefaultThreadCurrentCulture = CultureInfo.InvariantCulture;
        string? input = null;
        var outputs = new List<string>();
        string units = "meters", origin = "lower-left", engine = "builtin";
        bool level = true, square = true, normals = true;
        try
        {
            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i];
                string Next() => i + 1 < args.Length ? args[++i] : throw new ArgumentException($"Missing value after {a}");
                switch (a)
                {
                    case "--out" or "-o": outputs.Add(Path.GetFullPath(Next())); break;
                    case "--units": units = Next(); break;
                    case "--origin": origin = Next(); break;
                    case "--engine": engine = Next(); break;
                    case "--no-level": level = false; break;
                    case "--no-square": square = false; break;
                    case "--no-normals": normals = false; break;
                    case "--version": Console.WriteLine($"rcs_export (Ray2RCS engine {AppInfo.Version})"); return 0;
                    default:
                        if (a.StartsWith('-') || input != null) throw new ArgumentException($"Unknown option: {a}");
                        input = Path.GetFullPath(a);
                        break;
                }
            }
            if (input == null || outputs.Count == 0)
                throw new ArgumentException("Usage: rcs_export INPUT --out FILE [--out FILE ...]");

            var json = new JsonSerializerOptions { IncludeFields = true, PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
            Console.WriteLine("PROGRESS - Analysing 0");
            ScanAnalysis analysis = ScanMath.Analyze(input, normals, maxPreviewPoints: 0);
            foreach (string output in outputs)
            {
                Directory.CreateDirectory(Path.GetDirectoryName(output)!);
                var opt = new ConvertOptions
                {
                    InputPath = input, OutputRcsPath = output, Units = units, OriginMode = origin, RcsEngine = engine,
                    AutoLevelFloor = level, AutoSquareWalls = square, IncludeNormals = normals,
                };
                string name = Path.GetFileName(output);
                int last = -1;
                ConvertResult result = ScanMath.ConvertToRcs(opt, analysis, (stage, percent) =>
                {
                    if (percent == last) return;
                    last = percent;
                    Console.WriteLine($"PROGRESS {name} {stage.Replace(' ', '_')} {percent}");
                });
                Console.WriteLine("RESULT " + JsonSerializer.Serialize(result, json));
            }
            return 0;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine($"ERROR: {ex.Message}");
            return 1;
        }
    }
}
