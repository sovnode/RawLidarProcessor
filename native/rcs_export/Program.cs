// rcs_export: write one cloud to several formats with the Ray2RCS engine, analysing it once.
//
//   rcs_export INPUT --out a.rcs --out b.e57 [--units meters|feet|inches|mm] [--origin lower-left|walk-start|raw]
//              [--no-level] [--no-square] [--no-normals] [--engine builtin|auto|adsk]
//              [--floor A B C]
//
// --floor gives the floor as z = A x + B y + C in INPUT's coordinates, in metres; without it the engine looks for the
// floor itself, and can take a table top or the ceiling for it when the cloud leans.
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
        double[]? floor = null;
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
                    case "--floor": floor = [Number(Next()), Number(Next()), Number(Next())]; break;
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
            if (level && floor != null) LevelOn(analysis, floor);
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

    private static double Number(string text) =>
        double.TryParse(text, NumberStyles.Float, CultureInfo.InvariantCulture, out double value) && double.IsFinite(value)
            ? value : throw new ArgumentException($"Not a number: {text}");

    /// <summary>Put a known floor in place of the one the engine found, and square the walls again on it.</summary>
    private static void LevelOn(ScanAnalysis analysis, double[] floor)
    {
        double[] matrix = ScanMath.MakeLevelMatrix(-floor[0], -floor[1], 1.0);
        double height = Mat3.Apply(matrix, 0, 0, floor[2]).Z;
        analysis.LevelMatrix = matrix;
        analysis.ZFloorAfterLevelM = height;
        analysis.FloorTiltDeg = Math.Atan(Math.Sqrt(floor[0] * floor[0] + floor[1] * floor[1])) * 180.0 / Math.PI;

        // The engine's own rules for the walls (ScanMath.Analyze): the same heights, now measured from the right floor.
        using var reader = new CloudReader(analysis.Discovery.ChosenFile);
        long step = Math.Max(1, reader.PointCount / 550000);
        var points = new List<Vec3d>();
        for (long i = 0; i < reader.PointCount; i += step)
        {
            if (!reader.ReadPoint(i, out RawPoint p)) continue;
            Vec3d at = Mat3.Apply(matrix, p.X, p.Y, p.Z);
            at.Z -= height;
            points.Add(at);
        }
        List<Vec3d> band = points.FindAll(p => p.Z is > 2.2 and < 6.0);
        if (band.Count < 15000) band = points.FindAll(p => p.Z is > 0.8 and < 4.0);
        if (band.Count < 1000) band = points;
        double angle = ScanMath.ComputeWallAngle(band.ConvertAll(p => p.X), band.ConvertAll(p => p.Y));
        double[] turn = Mat3.RotZ(-angle);
        double left = double.MaxValue, right = double.MinValue, near = double.MaxValue, far = double.MinValue;
        foreach (Vec3d p in points)
        {
            Vec3d at = Mat3.Apply(turn, p.X, p.Y, p.Z);
            left = Math.Min(left, at.X); right = Math.Max(right, at.X);
            near = Math.Min(near, at.Y); far = Math.Max(far, at.Y);
        }
        analysis.AutoWallDeg = far - near > right - left ? angle + 90.0 : angle;  // the long side runs along X
    }
}
