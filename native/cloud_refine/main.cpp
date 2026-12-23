// Clean-up of a coloured scan: steam, moving things, stray points, smoothing, thinning.
//
//   cloud_refine --in colored.ply --out refined.ply [--scans scan_ranges.csv --path trajectory.txt]
//                [--map all_raw_points.pcd] [--steam gentle|standard] [--moving standard]
//                [--noise light|standard|strong] [--smooth gentle|standard|strong] [--thin METRES] [--threads N]
//
// The steps run in that order. Reads and writes the binary PLY of the colour step (float x y z, uchar
// red green blue). --scans and --path tell when each point was measured and from where: steam and
// moving things need them, and smoothing uses them to keep the two faces of a thin panel apart. --map
// holds the strength of the laser returns, which the steam filter needs. --source FILE (for tests) writes
// the number each point of the result had in the input, as 32-bit integers. Prints "PROGRESS <0..1>
// <message>" lines and one "SUMMARY {json}" line, or "ERROR <message>". Plain C++17, no libraries.
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <map>
#include <memory>
#include <mutex>
#include <new>
#include <stdexcept>
#include <string>
#include <thread>
#include <type_traits>
#include <utility>
#include <vector>

using std::size_t;

// ---------------------------------------------------------------- threads, progress, big arrays

static int g_threads = 1;

/// Calls work(begin, end) for consecutive parts of [0, count) on all threads.
template <class Work>
static void parallel(size_t count, size_t part, Work work) {
    std::atomic<size_t> next{0};
    std::exception_ptr error;
    std::mutex guard;
    auto run = [&] {
        try {
            for (size_t begin; (begin = next.fetch_add(part)) < count;) work(begin, std::min(begin + part, count));
        } catch (...) {
            std::lock_guard<std::mutex> lock(guard);
            error = std::current_exception();
            next = count;
        }
    };
    std::vector<std::thread> pool;
    for (int i = 1; i < g_threads; ++i) pool.emplace_back(run);
    run();
    for (auto& thread : pool) thread.join();
    if (error) std::rethrow_exception(error);
}

static double g_from = 0, g_to = 1;          // the running step's share of the whole job

static void progress(double fraction, const std::string& message) {
    std::printf("PROGRESS %.3f %s\n", g_from + (g_to - g_from) * fraction, message.c_str());
    std::fflush(stdout);
}

/// A std::vector that does not fill new elements with zeros first: some hold 100 million points.
template <class T>
struct Unfilled : std::allocator<T> {
    template <class U> struct rebind { using other = Unfilled<U>; };
    Unfilled() = default;
    template <class U> Unfilled(const Unfilled<U>&) noexcept {}
    template <class U> void construct(U* at) { ::new (static_cast<void*>(at)) U; }
    template <class U, class... Args> void construct(U* at, Args&&... args) { ::new (static_cast<void*>(at)) U(std::forward<Args>(args)...); }
};
template <class T> using Array = std::vector<T, Unfilled<T>>;
using Mask = std::vector<uint8_t>;

// ---------------------------------------------------------------- the cloud

struct Rgb { uint8_t r, g, b; };
struct Vec { float x, y, z; };

struct Cloud {
    Array<Vec> at;
    Array<Rgb> rgb;
    Array<uint32_t> scan;            // which scan measured the point (empty: not known)
    Array<float> light;              // strength of the laser return (empty: not needed)
    Array<uint32_t> source;          // number of the point in the file that was read (empty: not asked for)
    Array<uint64_t> key;             // the cube of BASE_M that holds the point, ascending: see sort_points
    double low[3] = {0, 0, 0};       // corner of cube 0, 0, 0
    size_t size() const { return at.size(); }
};

static FILE* open_file(const std::string& path, const char* mode) {
#ifdef _WIN32
    // UTF-8 path to UTF-16
    std::wstring wide, wide_mode(mode, mode + std::strlen(mode));
    for (size_t i = 0; i < path.size();) {
        uint32_t c = uint8_t(path[i]);
        int extra = c >= 0xF0 ? 3 : c >= 0xE0 ? 2 : c >= 0xC0 ? 1 : 0;
        c &= extra == 3 ? 0x07 : extra == 2 ? 0x0F : extra == 1 ? 0x1F : 0x7F;
        for (++i; extra > 0 && i < path.size(); --extra, ++i) c = c << 6 | (uint8_t(path[i]) & 0x3F);
        if (c >= 0x10000) { wide += wchar_t(0xD800 + ((c - 0x10000) >> 10)); wide += wchar_t(0xDC00 + ((c - 0x10000) & 0x3FF)); }
        else wide += wchar_t(c);
    }
    FILE* file = _wfopen(wide.c_str(), wide_mode.c_str());
#else
    FILE* file = std::fopen(path.c_str(), mode);
#endif
    if (!file) throw std::runtime_error("Cannot open " + path);
    return file;
}

static Cloud read_ply(const std::string& path) {
    FILE* file = open_file(path, "rb");
    std::string line, header;
    size_t count = 0;
    for (int c; (c = std::fgetc(file)) != EOF;) {
        if (c != '\n') { line += char(c); continue; }
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (line.rfind("element vertex ", 0) == 0) count = std::stoull(line.substr(15));
        else header += line + "|";
        if (line == "end_header") break;
        line.clear();
    }
    const char* expected = "ply|format binary_little_endian 1.0|property float x|property float y|property float z|"
                           "property uchar red|property uchar green|property uchar blue|end_header|";
    if (header != expected) { std::fclose(file); throw std::runtime_error(path + " is not a cloud written by the colour step"); }
    Cloud cloud;
    cloud.at.resize(count);
    cloud.rgb.resize(count);
    Array<uint8_t> block(15 * std::min<size_t>(count, 1 << 20));
    for (size_t done = 0; done < count;) {
        const size_t some = std::min(count - done, block.size() / 15);
        if (std::fread(block.data(), 15, some, file) != some) { std::fclose(file); throw std::runtime_error(path + " is cut short"); }
        parallel(some, 1 << 16, [&](size_t begin, size_t end) {
            for (size_t i = begin; i < end; ++i) {
                std::memcpy(&cloud.at[done + i], &block[15 * i], 12);
                std::memcpy(&cloud.rgb[done + i], &block[15 * i + 12], 3);
            }
        });
        done += some;
    }
    std::fclose(file);
    return cloud;
}

static void write_ply(const std::string& path, const Cloud& cloud) {
    FILE* file = open_file(path, "wb");
    std::fprintf(file, "ply\nformat binary_little_endian 1.0\nelement vertex %llu\nproperty float x\nproperty float y\n"
                 "property float z\nproperty uchar red\nproperty uchar green\nproperty uchar blue\nend_header\n",
                 static_cast<unsigned long long>(cloud.size()));
    Array<uint8_t> block(15 * std::min<size_t>(cloud.size(), 1 << 20));
    bool good = true;
    for (size_t done = 0; done < cloud.size() && good;) {
        const size_t some = std::min<size_t>(cloud.size() - done, 1 << 20);
        parallel(some, 1 << 16, [&](size_t begin, size_t end) {
            for (size_t i = begin; i < end; ++i) {
                std::memcpy(&block[15 * i], &cloud.at[done + i], 12);
                std::memcpy(&block[15 * i + 12], &cloud.rgb[done + i], 3);
            }
        });
        good = std::fwrite(block.data(), 15, some, file) == some;
        done += some;
    }
    good = std::fclose(file) == 0 && good;
    if (!good) throw std::runtime_error("Cannot write " + path + " (disk full?)");
}

/// Keeps the points whose mark is set, in their order.
static void keep_only(Cloud& cloud, const Mask& keep) {
    const size_t count = cloud.size(), part = 1 << 18, parts = count / part + 1;
    std::vector<size_t> start(parts + 1, 0);
    parallel(parts, 1, [&](size_t p, size_t) {
        for (size_t i = p * part; i < std::min(count, (p + 1) * part); ++i) start[p + 1] += keep[i] != 0;
    });
    for (size_t p = 0; p < parts; ++p) start[p + 1] += start[p];
    if (start[parts] == count) return;
    auto pack = [&](auto& values) {
        if (values.empty()) return;
        typename std::remove_reference<decltype(values)>::type kept(start[parts]);
        parallel(parts, 1, [&](size_t p, size_t) {
            for (size_t i = p * part, to = start[p]; i < std::min(count, (p + 1) * part); ++i) if (keep[i]) kept[to++] = values[i];
        });
        values.swap(kept);
    };
    pack(cloud.at); pack(cloud.rgb); pack(cloud.scan); pack(cloud.light); pack(cloud.source); pack(cloud.key);
}

// ---------------------------------------------------------------- when and from where each point was measured

struct Scans {                       // consecutive runs of points, each measured in a tenth of a second
    std::vector<double> time;
    std::vector<size_t> start;       // one more entry than times
    std::vector<Vec> origin;         // where the scanner was
};

static std::vector<std::vector<double>> read_table(const std::string& path, size_t columns) {
    FILE* file = open_file(path, "rb");
    std::vector<std::vector<double>> rows;
    std::string line;
    for (int c; ; ) {
        c = std::fgetc(file);
        if (c != '\n' && c != EOF) { line += c == ',' || c == '\t' || c == '\r' ? ' ' : char(c); continue; }
        std::vector<double> row;
        const char* at = line.c_str();
        for (char* end; row.size() < columns; at = end) {
            const double value = std::strtod(at, &end);
            if (end == at) break;
            row.push_back(value);
        }
        if (row.size() == columns) rows.push_back(row);          // a heading has no numbers
        line.clear();
        if (c == EOF) break;
    }
    std::fclose(file);
    return rows;
}

/// scan_ranges.csv (time, first point, number of points) and the trajectory (time, x, y, z, ...).
static Scans read_scans(const std::string& ranges, const std::string& path) {
    Scans scans;
    size_t next = 0;
    for (const auto& row : read_table(ranges, 3)) {
        if (size_t(row[1]) != next || (!scans.time.empty() && row[0] < scans.time.back())) throw std::runtime_error("The scan table is not in order");
        scans.time.push_back(row[0]);
        scans.start.push_back(next);
        next += size_t(row[2]);
    }
    scans.start.push_back(next);
    const auto poses = read_table(path, 4);
    if (poses.empty()) throw std::runtime_error("The trajectory is empty");
    size_t after = 0;
    for (double t : scans.time) {
        while (after < poses.size() && poses[after][0] < t) ++after;
        const auto& b = poses[std::min(after, poses.size() - 1)];
        const auto& a = poses[after ? after - 1 : 0];
        const double f = b[0] > a[0] ? std::min(1.0, std::max(0.0, (t - a[0]) / (b[0] - a[0]))) : 0;
        scans.origin.push_back({float(a[1] + f * (b[1] - a[1])), float(a[2] + f * (b[2] - a[2])), float(a[3] + f * (b[3] - a[3]))});
    }
    return scans;
}

/// The compiler flags that make this program fast let it take every float for a finite number, so an
/// invalid one has to be found by its bits, before it is ever read as a float.
static bool is_finite(const float* value) {
    uint32_t bits;
    std::memcpy(&bits, value, 4);
    return (bits & 0x7f800000u) != 0x7f800000u;
}

/// Reads the map the cloud was coloured from: the strength of each laser return, and which of its points
/// are missing from the cloud because they had no valid position (the scan table counts those too).
static void read_map(const std::string& path, Cloud& cloud, Scans& scans, bool light) {
    FILE* file = open_file(path, "rb");
    auto fail = [&](const std::string& why) { std::fclose(file); throw std::runtime_error(why); };
    std::map<std::string, std::string> header;
    std::string line;
    for (int c; !header.count("DATA");) {
        if ((c = std::fgetc(file)) == EOF) fail(path + " has no PCD header");
        if (c != '\n') { line += char(c); continue; }
        if (!line.empty() && line.back() == '\r') line.pop_back();
        const size_t space = line.find(' ');
        header[line.substr(0, space)] = space == std::string::npos ? "" : line.substr(space + 1);
        line.clear();
    }
    std::vector<std::string> fields(1);
    for (char c : header["FIELDS"]) { if (c == ' ') fields.emplace_back(); else fields.back() += c; }
    auto column = [&](const char* name) { return size_t(std::find(fields.begin(), fields.end(), name) - fields.begin()); };
    const size_t x = column("x"), y = column("y"), z = column("z"), strength = column("intensity"), width = fields.size();
    std::string sizes;
    for (size_t i = 0; i < width; ++i) sizes += i ? " 4" : "4";
    if (std::max({x, y, z}) >= width || header["DATA"] != "binary" || header["SIZE"] != sizes) fail(path + " has an unknown layout");
    if (light && strength >= width) fail("The steam filter needs the laser intensity, which this map does not hold");
    const size_t total = std::stoull(header["POINTS"]);
    if (scans.start.back() != total) fail("The scan table does not match the map; process the capture again");
    if (light) cloud.light.resize(cloud.size());
    Array<float> block(width * std::min<size_t>(total, 1 << 18));
    size_t to = 0, scan = 0;
    std::vector<size_t> start(scans.start.size(), 0);
    bool same = true;
    for (size_t done = 0; done < total && same;) {
        const size_t some = std::min<size_t>(total - done, 1 << 18);
        if (std::fread(block.data(), 4 * width, some, file) != some) fail(path + " is cut short");
        for (size_t i = 0; i < some; ++i) {
            while (scan + 1 < scans.start.size() && scans.start[scan + 1] <= done + i) start[++scan] = to;
            const float* p = &block[width * i];
            if (!is_finite(p + x) || !is_finite(p + y) || !is_finite(p + z)) continue;
            if (to >= cloud.size() || (to % 1000 == 0 && !(std::fabs(p[x] - cloud.at[to].x) + std::fabs(p[y] - cloud.at[to].y) + std::fabs(p[z] - cloud.at[to].z) < 2e-3f))) { same = false; break; }
            if (light) cloud.light[to] = is_finite(p + strength) ? p[strength] : 0;
            ++to;
        }
        done += some;
    }
    std::fclose(file);
    if (!same || to != cloud.size()) throw std::runtime_error("This cloud does not match its map; process the capture again");
    while (scan + 1 < start.size()) start[++scan] = to;
    scans.start.swap(start);
}

struct Direction { int8_t x, y, z; };        // from the scanner to the point, times 127; 0 0 0 = not known

static Array<Direction> directions(const Cloud& cloud, const Scans& scans) {
    Array<Direction> out(cloud.scan.size());
    parallel(out.size(), 1 << 18, [&](size_t begin, size_t end) {
        for (size_t i = begin; i < end; ++i) {
            const Vec &p = cloud.at[i], &o = scans.origin[cloud.scan[i]];
            const float x = p.x - o.x, y = p.y - o.y, z = p.z - o.z, f = 127 / std::max(1e-6f, std::sqrt(x * x + y * y + z * z));
            out[i] = {int8_t(std::lround(x * f)), int8_t(std::lround(y * f)), int8_t(std::lround(z * f))};
        }
    });
    return out;
}

// ---------------------------------------------------------------- cubes in Morton order

static const double BASE_M = 0.0125;         // all cubes are 1, 2, 4, 8 ... times this size
enum { CUBE_25MM = 1, CUBE_5CM = 2, CUBE_10CM = 3 };          // doublings of BASE_M

/// Spreads the low 21 bits so that two empty bits follow each one.
static uint64_t spread(uint64_t v) {
    v &= 0x1fffff;
    v = (v | v << 32) & 0x1f00000000ffffULL;
    v = (v | v << 16) & 0x1f0000ff0000ffULL;
    v = (v | v << 8) & 0x100f00f00f00f00fULL;
    v = (v | v << 4) & 0x10c30c30c30c30c3ULL;
    return (v | v << 2) & 0x1249249249249249ULL;
}

static uint32_t gather_bits(uint64_t v) {
    v &= 0x1249249249249249ULL;
    v = (v | v >> 2) & 0x10c30c30c30c30c3ULL;
    v = (v | v >> 4) & 0x100f00f00f00f00fULL;
    v = (v | v >> 8) & 0x1f0000ff0000ffULL;
    v = (v | v >> 16) & 0x1f00000000ffffULL;
    return uint32_t((v | v >> 32) & 0x1fffff);
}

static uint64_t cube_key(uint32_t x, uint32_t y, uint32_t z) { return spread(x) << 2 | spread(y) << 1 | spread(z); }

/// Points sorted along a Morton curve through cubes of `size` metres, so that every cube of 2, 4, 8 ...
/// times that size is one run of neighbours in the arrays.
struct Order {
    double low[3];                   // corner of cube 0, 0, 0
    Array<uint64_t> key;             // cube of each point, ascending
    Array<uint32_t> index;           // where the point was
};

/// `corner`, when given, is the `low` of an earlier call: the cubes are then the same ones.
static Order sort_points(const Array<Vec>& at, double size, const double* corner = nullptr) {
    Order order;
    const size_t count = at.size();
    if (count >= (size_t(1) << 32)) throw std::runtime_error("Too many points");
    float low[3] = {1e30f, 1e30f, 1e30f}, high[3] = {-1e30f, -1e30f, -1e30f};
    for (const Vec& p : at) {
        const float v[3] = {p.x, p.y, p.z};
        for (int k = 0; k < 3; ++k) { low[k] = std::min(low[k], v[k]); high[k] = std::max(high[k], v[k]); }
    }
    const int room = 64;                     // cubes below the lowest point, for neighbours
    double widest = 0;
    for (int k = 0; k < 3; ++k) {
        order.low[k] = corner ? corner[k] : count ? double(low[k]) - room * size : 0;
        widest = std::max(widest, count ? (double(high[k]) - order.low[k]) / size + room : 0);
    }
    if (widest >= (1 << 21)) throw std::runtime_error("The cloud is too large for this cube size");
    order.key.resize(count);
    order.index.resize(count);
    const auto cube = [&](float value, int k) {
        return corner ? uint32_t(std::max(0.0, (value - corner[k]) / size)) : uint32_t((double(value) - low[k]) / size) + room;
    };
    parallel(count, 1 << 18, [&](size_t begin, size_t end) {
        for (size_t i = begin; i < end; ++i) {
            order.key[i] = cube_key(cube(at[i].x, 0), cube(at[i].y, 1), cube(at[i].z, 2));
            order.index[i] = uint32_t(i);
        }
    });
    // least significant digit radix sort, 11 bits at a time, stable
    int bits = 0;
    while (bits < 21 && (1 << bits) <= widest) ++bits;
    const int digits = 11, buckets = 1 << digits;
    Array<uint64_t> key2(count);
    Array<uint32_t> index2(count);
    const size_t parts = size_t(std::max(1, g_threads)), step = count / parts + 1;
    for (int shift = 0; shift < 3 * bits; shift += digits) {
        std::vector<std::vector<size_t>> start(parts, std::vector<size_t>(buckets));
        parallel(parts, 1, [&](size_t part, size_t) {
            for (size_t i = part * step, end = std::min(count, (part + 1) * step); i < end; ++i)
                ++start[part][order.key[i] >> shift & (buckets - 1)];
        });
        size_t total = 0;
        for (int b = 0; b < buckets; ++b)
            for (size_t part = 0; part < parts; ++part) { size_t n = start[part][b]; start[part][b] = total; total += n; }
        parallel(parts, 1, [&](size_t part, size_t) {
            for (size_t i = part * step, end = std::min(count, (part + 1) * step); i < end; ++i) {
                const size_t to = start[part][order.key[i] >> shift & (buckets - 1)]++;
                key2[to] = order.key[i];
                index2[to] = order.index[i];
            }
        });
        order.key.swap(key2);
        order.index.swap(index2);
    }
    return order;
}

/// Puts the points of the cloud in Morton order and notes which scan measured each one.
static void sort_cloud(Cloud& cloud, const Scans& scans, bool note_source) {
    Order order = sort_points(cloud.at, BASE_M);
    auto reorder = [&](auto& values) {
        if (values.empty()) return;
        typename std::remove_reference<decltype(values)>::type sorted(values.size());
        parallel(values.size(), 1 << 18, [&](size_t begin, size_t end) { for (size_t i = begin; i < end; ++i) sorted[i] = values[order.index[i]]; });
        values.swap(sorted);
    };
    reorder(cloud.at); reorder(cloud.rgb); reorder(cloud.light);
    if (!scans.time.empty()) {
        cloud.scan.resize(cloud.size());
        parallel(cloud.size(), 1 << 18, [&](size_t begin, size_t end) {
            for (size_t i = begin; i < end; ++i)
                cloud.scan[i] = uint32_t(std::upper_bound(scans.start.begin(), scans.start.end() - 1, size_t(order.index[i])) - scans.start.begin() - 1);
        });
    }
    if (note_source) cloud.source.swap(order.index);
    cloud.key.swap(order.key);
    std::copy(order.low, order.low + 3, cloud.low);
}

/// Finds a cube's points: cubes of 2^shift base cubes along each edge, over any array sorted by base cube.
struct Cubes {
    std::vector<uint64_t> key;
    std::vector<uint32_t> start;     // one more entry than keys
    std::vector<uint32_t> slot;      // hash table of positions in key, 0 = empty
    uint64_t mask = 0;
    int shift = 0;

    size_t size() const { return key.size(); }

    template <class KeyOf>
    void build(size_t count, int edge_doublings, KeyOf key_of) {
        shift = edge_doublings;
        key.clear();
        start.clear();
        for (size_t i = 0; i < count; ++i) {
            const uint64_t k = key_of(i) >> 3 * shift;
            if (key.empty() || key.back() != k) { key.push_back(k); start.push_back(uint32_t(i)); }
        }
        start.push_back(uint32_t(count));
        uint64_t capacity = 16;
        while (capacity < 2 * key.size()) capacity *= 2;
        mask = capacity - 1;
        slot.assign(capacity, 0);
        for (size_t i = 0; i < key.size(); ++i) {
            uint64_t s = hash(key[i]);
            while (slot[s]) s = (s + 1) & mask;
            slot[s] = uint32_t(i + 1);
        }
    }
    uint64_t hash(uint64_t k) const { return (k * 0x9E3779B97F4A7C15ULL >> 20) & mask; }
    /// Position of a cube in key, or -1.
    int64_t find(uint64_t k) const {
        for (uint64_t s = hash(k); slot[s]; s = (s + 1) & mask) if (key[slot[s] - 1] == k) return slot[s] - 1;
        return -1;
    }
};

static Cubes cubes_of(const Cloud& cloud, int edge_doublings) {
    Cubes cubes;
    cubes.build(cloud.size(), edge_doublings, [&](size_t i) { return cloud.key[i]; });
    return cubes;
}

/// Calls visit(neighbour) for every occupied cube up to `reach` cubes away from cube c.
template <class Visit>
static void around(const Cubes& cubes, size_t c, uint32_t reach, Visit visit) {
    const uint64_t key = cubes.key[c];
    const uint32_t x = gather_bits(key >> 2), y = gather_bits(key >> 1), z = gather_bits(key);
    for (uint32_t i = x - reach; i <= x + reach; ++i)
        for (uint32_t j = y - reach; j <= y + reach; ++j)
            for (uint32_t k = z - reach; k <= z + reach; ++k) {
                if (i == x && j == y && k == z) continue;
                const int64_t found = cubes.find(cube_key(i, j, k));
                if (found >= 0) visit(size_t(found));
            }
}

/// Groups the marked cubes that are up to `reach` cubes apart and belong together: the number of each
/// cube's group (the lowest cube in it).
template <class Together>
static std::vector<uint32_t> groups(const Cubes& cubes, const Mask& marked, uint32_t reach, Together together) {
    std::vector<uint32_t> group(cubes.size());
    for (uint32_t c = 0; c < group.size(); ++c) group[c] = c;
    auto leader = [&](uint32_t c) { while (group[c] != c) c = group[c] = group[group[c]]; return c; };
    for (uint32_t c = 0; c < group.size(); ++c) {
        if (!marked[c]) continue;
        around(cubes, c, reach, [&](size_t n) {
            if (n > c || !marked[n] || !together(n, c)) return;  // each pair once
            const uint32_t a = leader(c), b = leader(uint32_t(n));
            if (a != b) group[std::max(a, b)] = std::min(a, b);
        });
    }
    for (uint32_t c = 0; c < group.size(); ++c) group[c] = leader(c);
    return group;
}

/// Clears the mark of every point in the cubes that are `bad`; returns how many points that were.
static size_t unmark(Mask& keep, const Cubes& cubes, const Mask& bad) {
    size_t points = 0;
    for (size_t c = 0; c < cubes.size(); ++c)
        if (bad[c]) for (uint32_t i = cubes.start[c]; i < cubes.start[c + 1]; ++i) { points += keep[i]; keep[i] = 0; }
    return points;
}

// ---------------------------------------------------------------- steam

/// Steam, smoke and dust return almost no light, and they drift, so each spot in the air is hit during a
/// few seconds only. A point goes when both hold in the 30 cm block around it.
struct SteamRule {
    double light;        // mean laser return (0..255) below this ...
    int seconds;         // ... and no 10 cm cube of the block hit in more than this many separate seconds
};
/// tuned on one plume over a yard: gentle took 93% of it, standard 99%
static const std::map<std::string, SteamRule> STEAM = {{"gentle", {6.0, 3}}, {"standard", {6.0, 5}}};

static Mask keep_without_steam(const Cloud& cloud, const Scans& scans, const SteamRule& rule, size_t& removed) {
    const Cubes cubes = cubes_of(cloud, CUBE_10CM);
    std::vector<double> light(cubes.size());
    std::vector<int> seconds(cubes.size());
    double first = 0;                        // time of the first point
    for (size_t s = 0; s + 1 < scans.start.size(); ++s) if (scans.start[s + 1] > scans.start[s]) { first = scans.time[s]; break; }
    parallel(cubes.size(), 4096, [&](size_t begin, size_t end) {
        std::vector<int> hit;
        for (size_t c = begin; c < end; ++c) {
            hit.clear();
            for (uint32_t i = cubes.start[c]; i < cubes.start[c + 1]; ++i) {
                light[c] += cloud.light[i];
                hit.push_back(int(std::floor(scans.time[cloud.scan[i]] - first)));
            }
            std::sort(hit.begin(), hit.end());
            seconds[c] = int(std::unique(hit.begin(), hit.end()) - hit.begin());
        }
    });
    Mask steam(cubes.size());
    parallel(cubes.size(), 4096, [&](size_t begin, size_t end) {
        for (size_t c = begin; c < end; ++c) {
            double sum = light[c], points = cubes.start[c + 1] - cubes.start[c];
            int longest = seconds[c];
            around(cubes, c, 1, [&](size_t n) { sum += light[n]; points += cubes.start[n + 1] - cubes.start[n]; longest = std::max(longest, seconds[n]); });
            steam[c] = sum < rule.light * points && longest <= rule.seconds;
        }
    });
    Mask keep(cloud.size(), 1);
    removed = unmark(keep, cubes, steam);
    return keep;
}

// ---------------------------------------------------------------- moving things

/// People walking by, a door that was opened, a load that was moved: at some time beams ended there, at
/// another time they went straight through. The scan is cut into slices of a second. In each one, every
/// 10 cm cube that ever holds points is seen with something in it, seen empty, or not seen.
///
/// A cube is suspect when it was seen empty, together with all the cubes around it, before something was
/// first there or after it was last there, by far more beams than the thing would have let through. That
/// also happens at the edges of fixed things and at thin ones far away, but there each cube has its own
/// time. What moves fills neighbouring cubes at the same time, so only groups that agree on it count.
struct MovingRule {
    double slice_s;
    double reach_m;      // only this first part of each beam counts: further out the beams are too sparse
    double margin_m;     // the last part before the hit says nothing: noise, and surfaces seen at a slant
    int beams;           // beams that must pass through the cube to call it empty
    int around;          // of its 26 neighbours, so many must have been seen through as well
    int empty;           // slices in which it was empty before or after ...
    double ratio;        // ... and so many for each slice in between
    double expected;     // beams that would have ended there in those slices, had the thing still been there
    double filled;       // share of the slices from first to last in which something was there, unless ...
    double brief;        // ... it was empty for so many times as long as all of that, ...
    double sure;         // ... and so many beams would have ended there
    double group;        // size of a group: the sum over its cubes of the share of beams they stopped. A
                         // person makes 25 or more; what is found by mistake made up to 12 in the test scans.
    double proof;        // A smaller group counts when so many beams would have ended in it, all its cubes
                         // together. Fixed things found by mistake stayed under 9000 in the test scans
    int grow;            // then take in cubes next to a group that were filled at the same time: feet, edges
};
static const std::map<std::string, MovingRule> MOVING = {{"standard", {1.0, 10.0, 0.20, 2, 24, 2, 1.0, 20, 0.5, 5, 100, 20, 10000, 2}}};

struct Seen {                                // what was seen of one cube, slice after slice
    uint32_t ended = 0, passed = 0;          // beams, in the slices with something there
    uint32_t through = 0, since = 0;         // beams that went through while it was empty (before + after); after only
    uint16_t hit = 0, clear = 0;             // slices with something there; slices seen empty (the cube alone)
    uint16_t before = 0, inside = 0, after = 0;                  // slices seen empty with all around it: before the
                                             // first time something was there, in between, and since the last time
    uint16_t first = 0xffff, last = 0;       // slices with something there
};

static Mask keep_without_moving(const Cloud& cloud, const Scans& scans, const MovingRule& rule, size_t& removed) {
    const Cubes cubes = cubes_of(cloud, CUBE_10CM);
    const double edge = BASE_M * (1 << CUBE_10CM);
    const size_t count = cloud.size();
    struct Cell { int x, y, z; };
    std::vector<Cell> cell(cubes.size());
    parallel(cubes.size(), 1 << 16, [&](size_t begin, size_t end) {
        for (size_t c = begin; c < end; ++c) cell[c] = {int(gather_bits(cubes.key[c] >> 2)), int(gather_bits(cubes.key[c] >> 1)), int(gather_bits(cubes.key[c]))};
    });
    // the points of every slice
    std::vector<uint32_t> slice_of(scans.time.size());
    for (size_t s = 0; s < slice_of.size(); ++s) slice_of[s] = uint32_t((scans.time[s] - scans.time[0]) / rule.slice_s);
    const size_t slices = slice_of.empty() ? 0 : slice_of.back() + 1;
    if (slices >= 0xffff) throw std::runtime_error("The scan is too long for the moving-things filter");
    std::vector<size_t> start(slices + 1, 0);
    for (size_t i = 0; i < count; ++i) ++start[slice_of[cloud.scan[i]] + 1];
    for (size_t s = 0; s < slices; ++s) start[s + 1] += start[s];
    Array<uint32_t> member(count);
    {
        std::vector<size_t> next(start.begin(), start.end() - 1);
        for (size_t i = 0; i < count; ++i) member[next[slice_of[cloud.scan[i]]]++] = uint32_t(i);
    }
    std::vector<Seen> seen(cubes.size());
    enum : uint8_t { THERE, CLEAR, EMPTY };
    struct Note { uint32_t cube; uint16_t ended, passed; uint8_t state; };
    const size_t batch = size_t(g_threads);  // slices looked at together, then noted down in order
    std::vector<std::vector<Note>> notes(batch);
    for (size_t begin = 0; begin < slices; begin += batch) {
    parallel(std::min(batch, slices - begin), 1, [&](size_t turn, size_t) {
        const size_t slice = begin + turn;
        std::vector<Note>& note = notes[turn];
        note.clear();
        if (start[slice] == start[slice + 1]) return;
        // a box of cubes around the scanner, with one to spare on every side
        double lo[3] = {1e30, 1e30, 1e30}, hi[3] = {-1e30, -1e30, -1e30};
        for (size_t s = 0; s < slice_of.size(); ++s) {
            if (slice_of[s] != slice) continue;
            const double o[3] = {scans.origin[s].x, scans.origin[s].y, scans.origin[s].z};
            for (int k = 0; k < 3; ++k) { lo[k] = std::min(lo[k], o[k]); hi[k] = std::max(hi[k], o[k]); }
        }
        int from[3], size[3];
        for (int k = 0; k < 3; ++k) {
            from[k] = int(std::floor((lo[k] - rule.reach_m - cloud.low[k]) / edge)) - 1;
            size[k] = int(std::floor((hi[k] + rule.reach_m - cloud.low[k]) / edge)) + 2 - from[k];
        }
        const int step_x = size[1] * size[2], step_y = size[2];
        std::vector<uint16_t> passed(size_t(size[0]) * step_x), ended(passed.size());
        std::vector<uint32_t> far;           // cubes outside the box that were hit
        for (size_t m = start[slice]; m < start[slice + 1]; ++m) {
            const uint32_t i = member[m];
            const Vec &p = cloud.at[i], &o = scans.origin[cloud.scan[i]];
            const uint64_t key = cloud.key[i] >> 3 * CUBE_10CM;
            const int cx = int(gather_bits(key >> 2)) - from[0], cy = int(gather_bits(key >> 1)) - from[1], cz = int(gather_bits(key)) - from[2];
            if (cx >= 0 && cy >= 0 && cz >= 0 && cx < size[0] && cy < size[1] && cz < size[2]) {
                uint16_t& n = ended[size_t(cx) * step_x + cy * step_y + cz];
                n += n != 0xffff;
            } else {
                far.push_back(uint32_t(cubes.find(key)));
            }
            // walk from cube to cube along the beam
            const double dx = p.x - o.x, dy = p.y - o.y, dz = p.z - o.z, length = std::sqrt(dx * dx + dy * dy + dz * dz);
            const float limit = float(std::min(length - rule.margin_m, rule.reach_m) / edge);
            if (limit <= 0) continue;
            const float d[3] = {float(dx / length), float(dy / length), float(dz / length)};
            const float at[3] = {float((o.x - cloud.low[0]) / edge - from[0]), float((o.y - cloud.low[1]) / edge - from[1]), float((o.z - cloud.low[2]) / edge - from[2])};
            const int strides[3] = {step_x, step_y, 1};
            float next[3], each[3];
            int move[3];
            size_t here = 0;
            for (int k = 0; k < 3; ++k) {
                const int c = int(at[k]);
                here += size_t(c) * strides[k];
                each[k] = d[k] != 0 ? std::fabs(1 / d[k]) : 1e30f;
                next[k] = d[k] > 0 ? (c + 1 - at[k]) * each[k] : d[k] < 0 ? (at[k] - c) * each[k] : 1e30f;
                move[k] = d[k] > 0 ? strides[k] : -strides[k];
            }
            for (;;) {
                passed[here] += passed[here] != 0xffff;
                const int k = next[0] < next[1] ? (next[0] < next[2] ? 0 : 2) : (next[1] < next[2] ? 1 : 2);
                if (next[k] > limit) break;
                next[k] += each[k];
                here += move[k];
            }
        }
        std::sort(far.begin(), far.end());
        for (size_t i = 0, n; i < far.size(); i += n) {
            for (n = 1; i + n < far.size() && far[i + n] == far[i]; ++n) {}
            note.push_back({far[i], uint16_t(std::min<size_t>(n, 0xffff)), 0, THERE});
        }
        for (size_t c = 0; c < cell.size(); ++c) {
            const int x = cell[c].x - from[0], y = cell[c].y - from[1], z = cell[c].z - from[2];
            if (x < 0 || y < 0 || z < 0 || x >= size[0] || y >= size[1] || z >= size[2]) continue;
            const size_t here = size_t(x) * step_x + y * step_y + z;
            const uint16_t p = passed[here], e = ended[here];
            if (e) {
                note.push_back({uint32_t(c), e, p, THERE});
            } else if (p >= rule.beams && x > 0 && y > 0 && z > 0 && x < size[0] - 1 && y < size[1] - 1 && z < size[2] - 1) {
                int through = 0;
                bool nothing = true;
                for (int i = -step_x; i <= step_x; i += step_x)
                    for (int j = -step_y; j <= step_y; j += step_y)
                        for (int k = -1; k <= 1; ++k) { through += passed[here + i + j + k] != 0; nothing = nothing && !ended[here + i + j + k]; }
                note.push_back({uint32_t(c), 0, p, nothing && through >= rule.around + 1 ? EMPTY : CLEAR});
            }
        }
    });
    for (size_t turn = 0; turn < batch && begin + turn < slices; ++turn)
        for (const Note& n : notes[turn]) {
            Seen& s = seen[n.cube];
            if (n.state == THERE) {
                if (s.hit) { s.inside += s.after; s.through -= s.since; } else s.before = s.after;
                s.after = 0;
                s.since = 0;
                s.first = std::min(s.first, uint16_t(begin + turn));
                s.last = uint16_t(begin + turn);
                s.ended += n.ended;
                s.passed += n.passed;
                ++s.hit;
            } else {
                ++s.clear;
                if (n.state == EMPTY) { ++s.after; s.through += n.passed; s.since += n.passed; }
            }
        }
    progress(double(std::min(slices, begin + batch)) / slices, "Looking for moving things");
    }
    Mask moving(cubes.size(), 0);
    auto solid = [&](size_t c) { return seen[c].ended / (double(seen[c].ended) + seen[c].passed + 1); };
    auto expected = [&](size_t c) { return solid(c) * seen[c].through; };
    for (size_t c = 0; c < cubes.size(); ++c) {
        const Seen& s = seen[c];
        const int empty = s.before + s.after, lasted = s.last - s.first + 1;
        moving[c] = s.hit && empty >= rule.empty && empty >= rule.ratio * (s.hit + s.inside) && expected(c) >= rule.expected &&
                    (s.hit >= rule.filled * lasted || (empty >= rule.brief * lasted && expected(c) >= rule.sure));
    }
    auto together = [&](size_t a, size_t b) { return seen[a].first <= seen[b].last + 1 && seen[b].first <= seen[a].last + 1; };
    const std::vector<uint32_t> group = groups(cubes, moving, 2, together);
    std::vector<double> size(cubes.size(), 0), proof(cubes.size(), 0);
    for (size_t c = 0; c < cubes.size(); ++c) if (moving[c]) { size[group[c]] += solid(c); proof[group[c]] += expected(c); }
    for (size_t c = 0; c < cubes.size(); ++c) if (moving[c] && size[group[c]] < rule.group && proof[group[c]] < rule.proof) moving[c] = 0;
    for (int round = 0; round < rule.grow; ++round) {
        Mask next = moving;
        parallel(cubes.size(), 4096, [&](size_t begin, size_t end) {
            for (size_t c = begin; c < end; ++c) {
                const Seen& s = seen[c];
                if (moving[c] || !s.hit || s.clear < rule.ratio * s.hit) continue;
                around(cubes, c, 1, [&](size_t n) { if (moving[n] && s.first + 1 >= seen[n].first && s.last <= seen[n].last + 1) next[c] = 1; });
            }
        });
        moving.swap(next);
    }
    Mask keep(count, 1);
    removed = unmark(keep, cubes, moving);
    return keep;
}

// ---------------------------------------------------------------- stray points

/// Drops points with (almost) nothing around them and, at the higher levels, small clumps that float
/// free of everything else.
struct NoiseRule {
    uint32_t neighbours;     // fewer other points than this in the 15 cm block around it: stray
    uint32_t clump;          // free-floating clump of fewer points than this (0 = keep all)
};
/// 'light' follows RayStudio, which dropped every point that had no neighbour within 10 cm in its cloud of
/// half this density (measured on its clouds before and after, of the same scan)
static const std::map<std::string, NoiseRule> NOISE = {{"light", {2, 0}}, {"standard", {5, 50}}, {"strong", {15, 500}}};

static Mask keep_without_strays(const Cloud& cloud, const NoiseRule& rule, size_t& removed) {
    const Cubes cubes = cubes_of(cloud, CUBE_5CM);
    Mask stray(cubes.size());
    parallel(cubes.size(), 4096, [&](size_t begin, size_t end) {
        for (size_t c = begin; c < end; ++c) {
            uint32_t points = cubes.start[c + 1] - cubes.start[c];
            if (points <= rule.neighbours) around(cubes, c, 1, [&](size_t n) { points += cubes.start[n + 1] - cubes.start[n]; });
            stray[c] = points <= rule.neighbours;
        }
    });
    Mask keep(cloud.size(), 1);
    removed = unmark(keep, cubes, stray);
    return keep;
}

static Mask keep_without_clumps(const Cloud& cloud, const NoiseRule& rule, size_t& removed) {
    const Cubes cubes = cubes_of(cloud, CUBE_10CM);
    const std::vector<uint32_t> group = groups(cubes, Mask(cubes.size(), 1), 1, [](size_t, size_t) { return true; });
    std::vector<uint32_t> points(cubes.size(), 0);
    for (size_t c = 0; c < group.size(); ++c) points[group[c]] += cubes.start[c + 1] - cubes.start[c];
    Mask small(cubes.size());
    for (size_t c = 0; c < group.size(); ++c) small[c] = points[group[c]] < rule.clump;
    Mask keep(cloud.size(), 1);
    removed = unmark(keep, cubes, small);
    return keep;
}

// ---------------------------------------------------------------- smoothing

/// Every point moves onto a curved surface fitted to all the points around it. Several patch sizes are
/// tried; the largest that still tells the same story as the smaller ones wins (Lepski / ICI rule). So
/// a wall is averaged over a wide patch, while a pipe, an edge or a moulding keeps its shape.
struct SmoothRule {
    double agree;        // patches agree when they differ by less than this many standard errors
    int patches;         // how many of the patch sizes below may be used
    double max_move;     // metres
    double wide;         // use the widest patch only where the others leave more error than this (metres)
};
static const std::map<std::string, SmoothRule> SMOOTH = {
    {"gentle", {1.0, 2, 0.02, 0}}, {"standard", {2.0, 4, 0.025, 0.001}}, {"strong", {3.0, 4, 0.03, 0}}};
static const double PATCH_M[4] = {0.025, 0.045, 0.080, 0.140};
static const int PATCH_LEVEL[4] = {0, 1, 2, 2};            // measured points / averages of 1.25 cm / averages of 2.5 cm
static const float TURN = 2;                 // 1 / tan(35 degrees) squared
static const double NOISE_M = 0.006;         // usual scatter of single points
static const double TIGHT_M = 0.018;         // radius of the tightest curve worth following
static const double CURVE_PROVEN[2] = {3, 7}, CURVE_HINTED[2] = {1, 3};        // see fit()
static const float PASS_WEIGHT = 12;         // points of one spot share the error of their pass: more add little

/// Loose points hang beside a densely scanned surface: further from it than smoothing moves a point, with
/// (almost) nothing within 2.5 cm of them. The laser makes them where a beam half hits an edge, and from far
/// away. One is told by its 15 cm block holding this many times the points within 2.5 cm of it. On a wall it
/// is 11 times, on a 5 mm cable in front of one about 100 times.
static const size_t LOOSE = 200;

struct Samples {                             // points or averages, relative to some origin
    std::vector<float> x, y, z, w, dx, dy, dz;                  // w: weight, d: direction of the laser beam
    size_t count = 0;                        // the arrays may be longer
    void make_room(size_t n) { if (x.size() < n) for (auto* v : {&x, &y, &z, &w, &dx, &dy, &dz}) v->resize(n + n / 2); }
    void add(float a, float b, float c, float weight, float da, float db, float dc) {
        make_room(count + 1);
        x[count] = a; y[count] = b; z[count] = c; w[count] = weight; dx[count] = da; dy[count] = db; dz[count] = dc;
        ++count;
    }
};

/// Averages of the measured points in cubes of BASE_M or twice that.
struct Level {
    Samples at;                              // relative to Cloud::low
    std::vector<uint64_t> key;
    Cubes cubes;
};

struct D3 { double x, y, z; };
static D3 operator+(D3 a, D3 b) { return {a.x + b.x, a.y + b.y, a.z + b.z}; }
static D3 operator-(D3 a, D3 b) { return {a.x - b.x, a.y - b.y, a.z - b.z}; }
static D3 operator*(D3 a, double s) { return {a.x * s, a.y * s, a.z * s}; }
static double dot(D3 a, D3 b) { return a.x * b.x + a.y * b.y + a.z * b.z; }
static D3 cross(D3 a, D3 b) { return {a.y * b.z - a.z * b.y, a.z * b.x - a.x * b.z, a.x * b.y - a.y * b.x}; }
static D3 unit(D3 a) { double n = std::sqrt(dot(a, a)); return n > 1e-12 ? a * (1 / n) : D3{0, 0, 1}; }

/// Direction of least spread of a symmetric matrix (xx, xy, xz, yy, yz, zz).
static D3 least_axis(const double m[6]) {
    double a[3][3] = {{m[0], m[1], m[2]}, {m[1], m[3], m[4]}, {m[2], m[4], m[5]}}, v[3][3] = {{1, 0, 0}, {0, 1, 0}, {0, 0, 1}};
    for (int sweep = 0; sweep < 8; ++sweep) {
        if (std::fabs(a[0][1]) + std::fabs(a[0][2]) + std::fabs(a[1][2]) < 1e-14 * (a[0][0] + a[1][1] + a[2][2])) break;
        for (int p = 0; p < 2; ++p)
            for (int q = p + 1; q < 3; ++q) {
                if (std::fabs(a[p][q]) < 1e-300) continue;
                const double t0 = (a[q][q] - a[p][p]) / (2 * a[p][q]);
                const double t = (t0 >= 0 ? 1 : -1) / (std::fabs(t0) + std::sqrt(t0 * t0 + 1)), c = 1 / std::sqrt(t * t + 1), s = t * c;
                for (int k = 0; k < 3; ++k) { const double x = a[k][p], y = a[k][q]; a[k][p] = c * x - s * y; a[k][q] = s * x + c * y; }
                for (int k = 0; k < 3; ++k) { const double x = a[p][k], y = a[q][k]; a[p][k] = c * x - s * y; a[q][k] = s * x + c * y; }
                for (int k = 0; k < 3; ++k) { const double x = v[k][p], y = v[k][q]; v[k][p] = c * x - s * y; v[k][q] = s * x + c * y; }
            }
    }
    int i = a[1][1] < a[0][0] ? 1 : 0;
    if (a[2][2] < a[i][i]) i = 2;
    return {v[0][i], v[1][i], v[2][i]};
}

struct Surface {
    bool good = false;
    D3 answer{};             // nearest point of the surface
    D3 foot{}, normal{};     // the same with its direction, for the next patch to start from
    double c[6]{};           // height over the patch in units of its radius
    D3 centre{}, n{}, u{}, v{};
    double radius = 0;
    double noise = 0;        // scatter of single points about the surface, metres
    double error = 0;        // standard error of the foot along the normal, metres
};

/// Scratch space of one thread.
struct Bench {
    Samples room[3], near[3], some;          // around a 10 cm cube, around a 2.5 cm cube, around a point
    std::vector<uint32_t> chosen;
    std::vector<float> a, b, h, k;
};

/// Copies the samples for which inside(x, y, z) is true. Without branches: they would be guessed wrong half the time.
template <class Inside>
static void select(const Samples& from, Inside inside, Samples& to, Bench& bench) {
    if (bench.chosen.size() < from.count) bench.chosen.resize(2 * from.count);
    uint32_t* chosen = bench.chosen.data();
    const float *x = from.x.data(), *y = from.y.data(), *z = from.z.data();
    size_t n = 0;
    for (size_t i = 0; i < from.count; ++i) { chosen[n] = uint32_t(i); n += inside(x[i], y[i], z[i]); }
    to.make_room(n);
    to.count = n;
    auto copy = [&](const std::vector<float>& a, std::vector<float>& b) {
        const float* in = a.data();
        float* out = b.data();
        for (size_t i = 0; i < n; ++i) out[i] = in[chosen[i]];
    };
    copy(from.x, to.x); copy(from.y, to.y); copy(from.z, to.z); copy(from.w, to.w);
    copy(from.dx, to.dx); copy(from.dy, to.dy); copy(from.dz, to.dz);
}

/// Copies the samples within `radius` of centre into bench.some.
static void select_ball(const Samples& from, D3 centre, double radius, Bench& bench) {
    const float cx = float(centre.x), cy = float(centre.y), cz = float(centre.z), r2 = float(radius * radius);
    select(from, [=](float x, float y, float z) { return (x - cx) * (x - cx) + (y - cy) * (y - cy) + (z - cz) * (z - cz) < r2; }, bench.some, bench);
}

/// Copies the samples of a room (10 cm cube) that are near one of its 2.5 cm cubes.
static void select_box(const Samples& from, const double (&corner)[3], double size, double reach, Samples& to, Bench& bench) {
    const float x0 = float(corner[0] - reach), y0 = float(corner[1] - reach), z0 = float(corner[2] - reach), wide = float(size + 2 * reach);
    select(from, [=](float x, float y, float z) { return (x > x0) & (y > y0) & (z > z0) & (x < x0 + wide) & (y < y0 + wide) & (z < z0 + wide); }, to, bench);
}

/// Weighted second-order surface through the samples around `centre`, seen along `normal`.
/// Samples seen from the other side are left out, so thin panels keep both faces. So are samples far
/// off `before`, an earlier surface: the other wall at an edge.
static Surface fit(const Samples& s, D3 point, D3 beam, D3 centre, D3 normal, double radius, const Surface* before, Bench& bench) {
    Surface out;
    const size_t count = s.count;
    if (count < 6) return out;
    const D3 n = normal, u = unit(std::fabs(n.x) < 0.7 ? cross(n, {1, 0, 0}) : cross(n, {0, 1, 0})), v = cross(n, u);
    const float ir = float(1 / radius);
    if (bench.a.size() < count) for (auto* v : {&bench.a, &bench.b, &bench.h, &bench.k}) v->resize(2 * count);
    float *a = bench.a.data(), *b = bench.b.data(), *h = bench.h.data(), *k = bench.k.data();
    const float cx = float(centre.x), cy = float(centre.y), cz = float(centre.z);
    const float nx = float(n.x) * ir, ny = float(n.y) * ir, nz = float(n.z) * ir, ux = float(u.x) * ir, uy = float(u.y) * ir,
                uz = float(u.z) * ir, vx = float(v.x) * ir, vy = float(v.y) * ir, vz = float(v.z) * ir;
    const float *sx = s.x.data(), *sy = s.y.data(), *sz = s.z.data(), *sw = s.w.data();
    if (before) {
        // The noise of a sample points away from the surface where it was measured, not along this patch's
        // normal. Taken along the normal, it would pull every pipe inwards. So each sample is first moved
        // to stand above its own foot on the earlier surface, at the same distance.
        const Surface& p = *before;
        const float jr = float(1 / p.radius), pr = float(p.radius), px = float(p.centre.x), py = float(p.centre.y), pz = float(p.centre.z);
        const float c0 = float(p.c[0]), c1 = float(p.c[1]), c2 = float(p.c[2]), c3 = float(p.c[3]), c4 = float(p.c[4]), c5 = float(p.c[5]);
        const float gx = float(p.u.x), gy = float(p.u.y), gz = float(p.u.z), fx = float(p.v.x), fy = float(p.v.y), fz = float(p.v.z),
                    hx = float(p.n.x), hy = float(p.n.y), hz = float(p.n.z);
        const float limit = float(std::max(3 * p.noise, 0.008) / p.radius);
        for (size_t i = 0; i < count; ++i) {
            const float x = (sx[i] - px) * jr, y = (sy[i] - py) * jr, z = (sz[i] - pz) * jr;
            const float g = x * gx + y * gy + z * gz, f = x * fx + y * fy + z * fz, height = x * hx + y * hy + z * hz;
            // beyond its own patch the earlier surface continues along the tangent plane at the rim
            const float rr = std::sqrt(g * g + f * f), inside = rr > 1 ? 1 / rr : 1.0f, gg = g * inside, ff = f * inside;
            const float ta = 2 * c3 * gg + c4 * ff, tb = c4 * gg + 2 * c5 * ff, sa = c1 + ta, sb = c2 + tb, steep = sa * sa + sb * sb;
            const float surface = c0 + c1 * gg + c2 * ff + 0.5f * (ta * gg + tb * ff) + sa * (g - gg) + sb * (f - ff);
            const float off = height - surface, share = off / (1 + steep) * pr, da = share * sa, db = share * sb, dh = share * steep;
            const float qx = sx[i] + da * gx + db * fx + dh * hx - cx, qy = sy[i] + da * gy + db * fy + dh * hy - cy,
                        qz = sz[i] + da * gz + db * fz + dh * hz - cz;
            a[i] = qx * ux + qy * uy + qz * uz;
            b[i] = qx * vx + qy * vy + qz * vz;
            h[i] = qx * nx + qy * ny + qz * nz;
            const float t = std::max(0.0f, 1 - (a[i] * a[i] + b[i] * b[i] + h[i] * h[i]));
            const float allowed = limit + 0.15f * std::max(0.0f, rr - 1), e = off / allowed, near = std::max(0.0f, 1 - e * e);
            // how far the surface has turned away since the centre: a height map only works up to about 35 degrees
            const float turned = std::max(0.0f, 1 - (ta * ta + tb * tb) * TURN);
            k[i] = t * t * near * near * turned * turned;
        }
    } else {
        for (size_t i = 0; i < count; ++i) {
            const float x = sx[i] - cx, y = sy[i] - cy, z = sz[i] - cz;
            a[i] = x * ux + y * uy + z * uz;
            b[i] = x * vx + y * vy + z * vz;
            h[i] = x * nx + y * ny + z * nz;
            const float t = std::max(0.0f, 1 - (a[i] * a[i] + b[i] * b[i] + h[i] * h[i]));
            k[i] = t * t;
        }
    }
    const double facing = dot(beam, normal);
    if (std::fabs(facing) > 0.1) {
        const float sign = facing > 0 ? 10.0f : -10.0f, fx = float(n.x) * sign, fy = float(n.y) * sign, fz = float(n.z) * sign;
        const float *dx = s.dx.data(), *dy = s.dy.data(), *dz = s.dz.data();
        for (size_t i = 0; i < count; ++i) k[i] *= std::min(1.0f, std::max(0.0f, 2 + dx[i] * fx + dy[i] * fy + dz[i] * fz));
    }
    float m[15] = {}, r[6] = {}, total = 0;
    for (size_t i = 0; i < count; ++i) {
        const float x = a[i], y = b[i], w = k[i] * sw[i], wx = w * x, wy = w * y, xx = x * x, xy = x * y, yy = y * y, wh = w * h[i];
        total += k[i];
        m[0] += w; m[1] += wx; m[2] += wy; m[3] += w * xx; m[4] += w * xy; m[5] += w * yy;
        m[6] += wx * xx; m[7] += wx * xy; m[8] += wx * yy; m[9] += wy * yy;
        m[10] += w * xx * xx; m[11] += w * xx * xy; m[12] += w * xx * yy; m[13] += w * xy * yy; m[14] += w * yy * yy;
        r[0] += wh; r[1] += wh * x; r[2] += wh * y; r[3] += wh * xx; r[4] += wh * xy; r[5] += wh * yy;
    }
    if (total < 4 || m[0] <= 0) return out;
    // normal equations of 1, a, b, aa, ab, bb, solved by Cholesky. What is expected before looking at the
    // samples: a tilt of about 17 degrees from the given normal, and no curve tighter than TIGHT_M.
    const double unsure = NOISE_M / radius * NOISE_M / radius, bend = 2 * TIGHT_M / radius;
    const double pull[6] = {1e-6 * m[0], unsure / 0.09, unsure / 0.09, unsure * bend * bend, unsure * bend * bend, unsure * bend * bend};
    static const int at[6][6] = {{0, 1, 2, 3, 4, 5}, {1, 3, 4, 6, 7, 8}, {2, 4, 5, 7, 8, 9},
                                 {3, 6, 7, 10, 11, 12}, {4, 7, 8, 11, 12, 13}, {5, 8, 9, 12, 13, 14}};
    double L[6][6] = {}, y[6], first[6];
    for (int i = 0; i < 6; ++i)
        for (int j = 0; j <= i; ++j) {
            double sum = m[at[i][j]];
            if (i == j) sum += pull[i];
            for (int q = 0; q < j; ++q) sum -= L[i][q] * L[j][q];
            if (i == j) { if (sum <= 0) return out; L[i][i] = std::sqrt(sum); }
            else L[i][j] = sum / L[j][j];
        }
    for (int i = 0; i < 6; ++i) {
        double sum = r[i], one = i == 0;
        for (int q = 0; q < i; ++q) { sum -= L[i][q] * y[q]; one -= L[i][q] * first[q]; }
        y[i] = sum / L[i][i];
        first[i] = one / L[i][i];
    }
    auto solve = [&](double curved) {        // curved: 1 = full second-order surface, 0 = plane
        for (int i = 5; i >= 0; --i) {
            double sum = i < 3 ? y[i] : y[i] * curved;
            for (int q = i + 1; q < 6; ++q) sum -= L[q][i] * out.c[q];
            out.c[i] = sum / L[i][i];
        }
    };
    solve(1);
    const float c0 = float(out.c[0]), c1 = float(out.c[1]), c2 = float(out.c[2]), c3 = float(out.c[3]), c4 = float(out.c[4]), c5 = float(out.c[5]);
    float scatter = 0;
    for (size_t i = 0; i < count; ++i) {
        const float e = h[i] - (c0 + c1 * a[i] + c2 * b[i] + c3 * a[i] * a[i] + c4 * a[i] * b[i] + c5 * b[i] * b[i]);
        scatter += k[i] * sw[i] * e * e;
    }
    // `gain`: how much of the scatter the curve explains, in units of the scatter that is left. A plane
    // averages far better, so the answer follows a curve only where the samples clearly show one. The next
    // patch starts from a surface that already follows a hint of one, or edges and pipes would be cut short.
    const double freedom = std::max(total - 3.0, 1.0), left = std::max(1e-12, double(scatter) / freedom);
    const double explained = y[3] * y[3] + y[4] * y[4] + y[5] * y[5], gain = explained / left;
    auto share = [&](const double (&range)[2]) { return std::min(1.0, std::max(0.0, (gain - range[0]) / (range[1] - range[0]))); };
    auto foot = [&](D3& on_surface, D3& across) {
        across = unit(n - u * out.c[1] - v * out.c[2]);
        on_surface = point - across * dot(point - (centre + n * (out.c[0] * radius)), across);
    };
    const double proven = share(CURVE_PROVEN), hinted = share(CURVE_HINTED);
    D3 across;
    if (proven < 1) solve(proven);
    foot(out.answer, across);
    double inverse = 0;                      // variance of the height at the centre, in units of the scatter
    for (int i = 0; i < 6; ++i) inverse += first[i] * first[i] * (i < 3 ? 1 : proven * proven);
    out.noise = radius * std::sqrt(left + explained * (1 - proven) * (1 - proven) / freedom);
    out.error = out.noise * std::sqrt(inverse);
    if (hinted != proven) solve(hinted);
    foot(out.foot, out.normal);
    out.centre = centre; out.n = n; out.u = u; out.v = v;
    out.radius = radius;
    out.good = true;
    return out;
}

struct SmoothStats { double moved = 0, total = 0; size_t used[5] = {}; };

/// Returns the wanted points (all when `wanted` is empty) on their surfaces. The surfaces come from all points.
/// `keep`, when given, gets a mark for every returned point that is not a loose one.
static Cloud smooth(const Cloud& cloud, const Array<Direction>& beam, const Mask& wanted, const SmoothRule& rule, Mask* keep, SmoothStats& stats) {
    const size_t count = cloud.size();
    const Cubes blocks = cubes_of(cloud, CUBE_25MM);
    Cubes middle;                            // 5 cm cubes, with the points of the 15 cm block around each
    std::vector<size_t> nearby;
    if (keep) {
        middle = cubes_of(cloud, CUBE_5CM);
        nearby.resize(middle.size());
        parallel(middle.size(), 4096, [&](size_t begin, size_t end) {
            for (size_t c = begin; c < end; ++c) {
                nearby[c] = middle.start[c + 1] - middle.start[c];
                around(middle, c, 1, [&](size_t n) { nearby[c] += middle.start[n + 1] - middle.start[n]; });
            }
        });
    }
    std::vector<uint32_t> first_out(blocks.size() + 1, 0);       // where the points of each block go
    for (size_t b = 0; b < blocks.size(); ++b) {
        uint32_t n = blocks.start[b + 1] - blocks.start[b];
        if (!wanted.empty()) { n = 0; for (uint32_t i = blocks.start[b]; i < blocks.start[b + 1]; ++i) n += wanted[i]; }
        first_out[b + 1] = first_out[b] + n;
    }
    Cloud out;
    out.at.resize(first_out.back());
    out.rgb.resize(first_out.back());
    if (!cloud.source.empty()) out.source.resize(first_out.back());
    if (keep) keep->assign(first_out.back(), 1);
    Level level[2];
    parallel(2, 1, [&](size_t which, size_t) {
        // one average per cube and per eighth of all beam directions, so the two faces of a panel stay apart
        Level& to = level[which];
        const int shift = 3 * int(which);
        for (size_t i = 0; i < count;) {
            const uint64_t key = cloud.key[i] >> shift;
            float sum[8][7] = {};
            for (; i < count && cloud.key[i] >> shift == key; ++i) {
                const float x = float(cloud.at[i].x - cloud.low[0]), y = float(cloud.at[i].y - cloud.low[1]), z = float(cloud.at[i].z - cloud.low[2]);
                const Direction d = beam.empty() ? Direction{0, 0, 0} : beam[i];
                float* v = sum[(d.x < 0) * 4 + (d.y < 0) * 2 + (d.z < 0)];
                if (v[3] == 0) { v[0] = x; v[1] = y; v[2] = z; }
                const float share = 1 / (v[3] += 1);
                v[0] += (x - v[0]) * share; v[1] += (y - v[1]) * share; v[2] += (z - v[2]) * share;
                v[4] += d.x / 127.0f; v[5] += d.y / 127.0f; v[6] += d.z / 127.0f;
            }
            for (const float* v : sum) {
                if (v[3] == 0) continue;
                to.at.add(v[0], v[1], v[2], v[3] / (1 + v[3] / PASS_WEIGHT), v[4] / v[3], v[5] / v[3], v[6] / v[3]);
                to.key.push_back(key << shift);
            }
        }
        to.cubes.build(to.key.size(), int(which) + 2, [&](size_t i) { return to.key[i]; });           // 5 and 10 cm
    });

    const Cubes rooms = cubes_of(cloud, CUBE_10CM);
    std::vector<uint32_t> first_block(rooms.size() + 1, 0);
    for (size_t room = 0, block = 0; room < rooms.size(); first_block[++room] = uint32_t(block))
        while (block < blocks.size() && blocks.key[block] >> 3 * (CUBE_10CM - CUBE_25MM) == rooms.key[room]) ++block;
    const double room_m = BASE_M * (1 << CUBE_10CM), block_m = BASE_M * (1 << CUBE_25MM);
    const double reach[3] = {PATCH_M[0], PATCH_M[1], PATCH_M[rule.patches > 2 ? 3 : 2]};
    std::atomic<size_t> done{0};
    std::mutex guard;
    int shown = -1;
    parallel(rooms.size(), 64, [&](size_t begin, size_t end) {
        Bench bench;
        SmoothStats mine;
        for (size_t room = begin; room < end; ++room) {
        if (first_out[first_block[room]] == first_out[first_block[room + 1]]) continue;
        // everything any point of this 10 cm cube can need, relative to the cube's corner
        const uint64_t room_key = rooms.key[room];
        const int cube[3] = {int(gather_bits(room_key >> 2)), int(gather_bits(room_key >> 1)), int(gather_bits(room_key))};
        const double corner[3] = {cube[0] * room_m, cube[1] * room_m, cube[2] * room_m};
        const float base[3] = {float(cloud.low[0] + corner[0]), float(cloud.low[1] + corner[1]), float(cloud.low[2] + corner[2])};
        for (int which = 0; which < 3; ++which) {
            const Cubes& cubes = which ? level[which - 1].cubes : blocks;
            const double edge = BASE_M * (1 << cubes.shift), r = reach[which];
            Samples& to = bench.room[which];
            to.count = 0;
            int lo[3], hi[3];
            for (int k = 0; k < 3; ++k) {
                lo[k] = int(std::floor((corner[k] - r) / edge + 1e-6));
                hi[k] = int(std::floor((corner[k] + room_m + r) / edge - 1e-6));
            }
            const float below = float(-r), above = float(room_m + r);
            auto inside = [&](float x, float y, float z) { return x > below && y > below && z > below && x < above && y < above && z < above; };
            for (int x = lo[0]; x <= hi[0]; ++x)
                for (int y = lo[1]; y <= hi[1]; ++y)
                    for (int z = lo[2]; z <= hi[2]; ++z) {
                        const int64_t found = cubes.find(cube_key(uint32_t(x), uint32_t(y), uint32_t(z)));
                        if (found < 0) continue;
                        for (uint32_t i = cubes.start[found]; i < cubes.start[found + 1]; ++i) {
                            if (which) {
                                const Samples& s = level[which - 1].at;
                                const float px = s.x[i] - float(corner[0]), py = s.y[i] - float(corner[1]), pz = s.z[i] - float(corner[2]);
                                if (inside(px, py, pz)) to.add(px, py, pz, s.w[i], s.dx[i], s.dy[i], s.dz[i]);
                            } else {
                                const Direction d = beam.empty() ? Direction{0, 0, 0} : beam[i];
                                to.add(cloud.at[i].x - base[0], cloud.at[i].y - base[1], cloud.at[i].z - base[2], 1, d.x / 127.0f, d.y / 127.0f, d.z / 127.0f);
                            }
                        }
                    }
        }
        for (size_t block = first_block[room]; block < first_block[room + 1]; ++block) {
            if (first_out[block] == first_out[block + 1]) continue;
            const uint64_t key = blocks.key[block];
            const double at[3] = {(gather_bits(key >> 2) & 3) * block_m, (gather_bits(key >> 1) & 3) * block_m, (gather_bits(key) & 3) * block_m};
            const Samples* near = bench.room;
            if (first_out[block + 1] - first_out[block] > 1) {       // for a single point it would not pay
                for (int which = 0; which < 3; ++which) select_box(bench.room[which], at, block_m, reach[which], bench.near[which], bench);
                near = bench.near;
            }
            uint32_t next = first_out[block];
            for (uint32_t i = blocks.start[block]; i < blocks.start[block + 1]; ++i) {
                if (!wanted.empty() && !wanted[i]) continue;
                const uint32_t slot = next++;
                out.at[slot] = cloud.at[i];
                out.rgb[slot] = cloud.rgb[i];
                if (!cloud.source.empty()) out.source[slot] = cloud.source[i];
                const D3 point{cloud.at[i].x - base[0], cloud.at[i].y - base[1], cloud.at[i].z - base[2]};
                const Direction d = beam.empty() ? Direction{0, 0, 0} : beam[i];
                const D3 ray{d.x / 127.0, d.y / 127.0, d.z / 127.0};
                // direction of the surface: least spread of the middle patch, or a wider one where points are few
                Surface tried[4];
                int first = -1;
                for (int size = 1; size < rule.patches || size < 2; ++size) {
                    select_ball(near[PATCH_LEVEL[size]], point, PATCH_M[size], bench);
                    const Samples& s = bench.some;
                    if (s.count < 8) continue;
                    float total = 0, moment1[3] = {}, moment2[6] = {};
                    const float x0 = float(point.x), y0 = float(point.y), z0 = float(point.z), ir2 = float(1 / (PATCH_M[size] * PATCH_M[size]));
                    const float rx = float(10 * ray.x), ry = float(10 * ray.y), rz = float(10 * ray.z);
                    const float *sx = s.x.data(), *sy = s.y.data(), *sz = s.z.data(), *sw = s.w.data(), *dx = s.dx.data(), *dy = s.dy.data(), *dz = s.dz.data();
                    for (size_t j = 0; j < s.count; ++j) {
                        const float x = sx[j] - x0, y = sy[j] - y0, z = sz[j] - z0;
                        const float t = std::max(0.0f, 1 - (x * x + y * y + z * z) * ir2);
                        const float same = std::min(1.0f, std::max(0.0f, 3 + dx[j] * rx + dy[j] * ry + dz[j] * rz));
                        const float w = t * t * same * sw[j], wx = w * x, wy = w * y, wz = w * z;
                        total += w; moment1[0] += wx; moment1[1] += wy; moment1[2] += wz;
                        moment2[0] += wx * x; moment2[1] += wx * y; moment2[2] += wx * z; moment2[3] += wy * y; moment2[4] += wy * z; moment2[5] += wz * z;
                    }
                    if (total <= 0) continue;
                    double mean[3], m[6];
                    for (int q = 0; q < 3; ++q) mean[q] = double(moment1[q]) / total;
                    const int pairs[6][2] = {{0, 0}, {0, 1}, {0, 2}, {1, 1}, {1, 2}, {2, 2}};
                    for (int q = 0; q < 6; ++q) m[q] = double(moment2[q]) / total - mean[pairs[q][0]] * mean[pairs[q][1]];
                    const D3 normal = least_axis(m), centre = point + normal * dot({mean[0], mean[1], mean[2]}, normal);
                    Surface surface = fit(s, point, ray, centre, normal, PATCH_M[size], nullptr, bench);
                    if (!surface.good) continue;
                    Surface again = fit(s, point, ray, surface.foot, surface.normal, PATCH_M[size], &surface, bench);
                    tried[size] = again.good ? again : surface;
                    first = size;
                    break;
                }
                if (first < 0) { ++mine.used[0]; continue; }
                if (first == 1) {                    // finer
                    select_ball(near[0], tried[1].foot, PATCH_M[0], bench);
                    if (bench.some.count >= 14) {
                        Surface surface = fit(bench.some, point, ray, tried[1].foot, tried[1].normal, PATCH_M[0], &tried[1], bench);
                        if (surface.good) {
                            Surface again = fit(bench.some, point, ray, surface.foot, surface.normal, PATCH_M[0], &surface, bench);
                            tried[0] = again.good ? again : surface;
                        }
                    }
                }
                for (int size = first + 1; size < rule.patches; ++size) {      // coarser, the widest only where needed
                    const Surface& last = tried[size - 1];
                    if (!last.good) break;
                    if (size == 3 && last.error < rule.wide) break;
                    select_ball(near[PATCH_LEVEL[size]], last.foot, PATCH_M[size], bench);
                    tried[size] = fit(bench.some, point, ray, last.foot, last.normal, PATCH_M[size], &last, bench);
                }
                // grow the patch while its answer agrees with all the smaller ones
                double low = -1e9, high = 1e9, weight = 0;
                D3 to{0, 0, 0};
                int best = -1;
                D3 axis{};
                for (int size = 0; size < rule.patches; ++size) {
                    const Surface& s = tried[size];
                    if (!s.good) continue;
                    if (best < 0) axis = s.normal;
                    const double height = dot(s.answer - point, axis), margin = rule.agree * s.error + 0.0003;
                    low = std::max(low, height - margin);
                    high = std::min(high, height + margin);
                    if (low > high) break;
                    const double w = 1 / (s.error * s.error + 1e-8);
                    to = to + s.answer * w;
                    weight += w;
                    best = size;
                }
                if (best < 0) { ++mine.used[0]; continue; }
                // leaves and cables fill the patch instead of lying on a surface: leave them as measured
                double strength = 0;
                for (int size = 0; size < rule.patches; ++size)
                    if (tried[size].good) strength = std::max(strength, std::min(1.0, (0.80 - tried[size].noise / (0.354 * PATCH_M[size])) / 0.25));
                if (strength <= 0) { ++mine.used[0]; continue; }
                D3 move = (to * (1 / weight) - point) * strength;
                const double length = std::sqrt(dot(move, move));
                if (length > rule.max_move) {
                    move = move * (rule.max_move / length);
                    if (keep) {
                        select_ball(near[0], point, PATCH_M[0], bench);
                        (*keep)[slot] = bench.some.count * LOOSE >= nearby[size_t(middle.find(key >> 3 * (CUBE_5CM - CUBE_25MM)))];
                    }
                }
                ++mine.used[best + 1];
                mine.total += std::min(length, rule.max_move);
                mine.moved += length > 1e-3;
                out.at[slot] = {float(point.x + move.x + base[0]), float(point.y + move.y + base[1]), float(point.z + move.z + base[2])};
            }
        }
        }
        const size_t now = done += end - begin;
        std::lock_guard<std::mutex> lock(guard);
        stats.moved += mine.moved;
        stats.total += mine.total;
        for (int k = 0; k < 5; ++k) stats.used[k] += mine.used[k];
        const int percent = int(100 * now / rooms.size());
        if (percent != shown) { shown = percent; progress(percent / 100.0, "Smoothing"); }
    });
    return out;
}

// ---------------------------------------------------------------- thinning

/// Where the cubes start: the first use sets it. Thinning after smoothing has to use the cubes from before it,
/// because the points picked near their centres would share the cubes of another grid and leave others empty.
struct Grid { double corner[3]; bool set = false; };

/// Marks one point in every cube of `spacing` metres: the one nearest to its centre.
static Mask one_per_cube(const Array<Vec>& at, double spacing, Grid& grid) {
    const Order order = sort_points(at, spacing, grid.set ? grid.corner : nullptr);
    std::copy(order.low, order.low + 3, grid.corner);
    grid.set = true;
    Mask keep(at.size(), 0);
    parallel(at.size(), 1 << 18, [&](size_t begin, size_t end) {
        while (begin && begin < end && order.key[begin] == order.key[begin - 1]) ++begin;            // the part before does it
        for (size_t i = begin; i < end;) {
            const uint64_t key = order.key[i];
            const double c[3] = {order.low[0] + (gather_bits(key >> 2) + 0.5) * spacing, order.low[1] + (gather_bits(key >> 1) + 0.5) * spacing,
                                 order.low[2] + (gather_bits(key) + 0.5) * spacing};
            double nearest = 1e30;
            uint32_t best = 0;
            for (; i < at.size() && order.key[i] == key; ++i) {
                const Vec& p = at[order.index[i]];
                const double x = p.x - c[0], y = p.y - c[1], z = p.z - c[2], d = x * x + y * y + z * z;
                if (d < nearest) { nearest = d; best = order.index[i]; }
            }
            keep[best] = 1;
        }
    });
    return keep;
}

// ---------------------------------------------------------------- command line

static std::string number(double value, const char* format = "%.0f") {
    char text[64];
    std::snprintf(text, sizeof text, format, value);
    return text;
}

static int run(int argc, char** argv) {
    if (argc == 2 && std::string(argv[1]) == "--version") { std::puts("cloud_refine 1.0"); return 0; }
    std::map<std::string, std::string> option;
    for (int i = 1; i < argc; i += 2) {
        const std::string name = argv[i];
        if (name.rfind("--", 0) != 0 || i + 1 >= argc) throw std::runtime_error("Unknown or incomplete option: " + name);
        option[name.substr(2)] = argv[i + 1];
    }
    for (const char* needed : {"in", "out"}) if (!option.count(needed)) throw std::runtime_error(std::string("--") + needed + " is required");
    auto rule = [&](const char* name, const auto& levels) {      // the chosen level, or null when the step is off
        if (!option.count(name) || option[name] == "off") return decltype(&levels.begin()->second)(nullptr);
        const auto found = levels.find(option[name]);
        if (found == levels.end()) throw std::runtime_error("Unknown level for --" + std::string(name) + ": " + option[name]);
        return &found->second;
    };
    const SteamRule* steam = rule("steam", STEAM);
    const MovingRule* moving = rule("moving", MOVING);
    const NoiseRule* noise = rule("noise", NOISE);
    const SmoothRule* smoothing = rule("smooth", SMOOTH);
    const double spacing = option.count("thin") ? std::atof(option["thin"].c_str()) : 0;
    g_threads = option.count("threads") ? std::atoi(option["threads"].c_str()) : 0;
    if (g_threads < 1) g_threads = int(std::max(1u, std::thread::hardware_concurrency()));
    if ((steam || moving) && !option.count("scans")) throw std::runtime_error("The steam and moving-things filters need the scan table");

    const auto started = std::chrono::steady_clock::now();
    auto lap = started;
    auto seconds = [&] {
        const auto now = std::chrono::steady_clock::now();
        const double s = std::chrono::duration<double>(now - lap).count();
        lap = now;
        return number(s, "%.2f");
    };
    // the steps with their rough share of the time
    const double all = 6 + (steam ? 2 : 0) + (moving ? 8 : 0) + (noise ? 3 : 0) + (smoothing ? 60 : 0) + (spacing > 0 ? 3 : 0);
    double until = 0;
    auto step = [&](double share, const std::string& message) { g_from = until / all; g_to = (until += share) / all; progress(0, message); };
    std::string summary;
    auto left = [](const Cloud& cloud) { if (!cloud.size()) throw std::runtime_error("The filters removed every point; choose a lighter level"); };

    step(6, "Reading the cloud");
    Cloud cloud = read_ply(option["in"]);
    summary = "{\"points_before\": " + number(double(cloud.size()));
    left(cloud);
    Scans scans;
    if (option.count("scans")) {
        scans = read_scans(option["scans"], option["path"]);
        if (steam || scans.start.back() != cloud.size()) {
            if (!option.count("map")) throw std::runtime_error("The scan table does not match this cloud; process the capture again");
            read_map(option["map"], cloud, scans, steam != nullptr);
        }
    }
    sort_cloud(cloud, scans, option.count("source"));
    summary += ", \"read_seconds\": " + seconds();
    size_t removed = 0;
    if (steam) {
        step(2, "Removing steam");
        keep_only(cloud, keep_without_steam(cloud, scans, *steam, removed));
        cloud.light = Array<float>();
        left(cloud);
        summary += ", \"steam_filter\": {\"level\": \"" + option["steam"] + "\", \"steam_points\": " + number(double(removed)) + ", \"seconds\": " + seconds() + "}";
    }
    if (moving) {
        step(8, "Looking for moving things");
        keep_only(cloud, keep_without_moving(cloud, scans, *moving, removed));
        left(cloud);
        summary += ", \"moving_filter\": {\"level\": \"" + option["moving"] + "\", \"moving_points\": " + number(double(removed)) + ", \"seconds\": " + seconds() + "}";
    }
    if (noise) {
        step(3, "Removing stray points");
        keep_only(cloud, keep_without_strays(cloud, *noise, removed));
        left(cloud);
        summary += ", \"noise_filter\": {\"level\": \"" + option["noise"] + "\", \"stray_points\": " + number(double(removed));
        removed = 0;
        if (noise->clump) keep_only(cloud, keep_without_clumps(cloud, *noise, removed));
        left(cloud);
        summary += ", \"clump_points\": " + number(double(removed)) + ", \"seconds\": " + seconds() + "}";
    }
    Grid grid;
    if (smoothing) {
        step(60, "Smoothing");
        // when thinning follows, only the points that can stay are smoothed, but every point helps to find the surfaces
        const Mask wanted = spacing > 0 ? one_per_cube(cloud.at, spacing, grid) : Mask();
        const bool drop_loose = noise && option["smooth"] != "gentle";
        const Array<Direction> beam = directions(cloud, scans);
        cloud.scan = Array<uint32_t>();
        SmoothStats stats;
        Mask keep;
        cloud = smooth(cloud, beam, wanted, *smoothing, drop_loose ? &keep : nullptr, stats);
        summary += ", \"smooth\": {\"level\": \"" + option["smooth"] + "\", \"points\": " + number(double(cloud.size())) + ", \"points_moved_over_1mm\": " + number(stats.moved) +
                   ", \"mean_move_mm\": " + number(1000 * stats.total / std::max<size_t>(1, cloud.size()), "%.2f") + ", \"patch_sizes\": [";
        for (int k = 0; k < 5; ++k) summary += (k ? ", " : "") + number(double(stats.used[k]));
        removed = cloud.size();
        if (drop_loose) keep_only(cloud, keep);
        left(cloud);
        summary += "], \"loose_points_dropped\": " + number(double(removed - cloud.size())) + ", \"seconds\": " + seconds() + "}";
    }
    if (spacing > 0) {
        step(3, "Thinning to one point per " + number(100 * spacing, "%g") + " cm");
        keep_only(cloud, one_per_cube(cloud.at, spacing, grid));
        summary += ", \"thin_spacing_cm\": " + number(100 * spacing, "%g") + ", \"thin_seconds\": " + seconds();
    }
    write_ply(option["out"], cloud);
    if (option.count("source")) {
        FILE* file = open_file(option["source"], "wb");
        const bool good = std::fwrite(cloud.source.data(), 4, cloud.size(), file) == cloud.size();
        if (std::fclose(file) != 0 || !good) throw std::runtime_error("Cannot write " + option["source"]);
    }
    summary += ", \"write_seconds\": " + seconds() + ", \"points_after\": " + number(double(cloud.size())) + ", \"seconds\": " +
               number(std::chrono::duration<double>(std::chrono::steady_clock::now() - started).count(), "%.1f") + "}";
    std::printf("SUMMARY %s\n", summary.c_str());
    return 0;
}

#ifdef _WIN32
#include <windows.h>
int wmain(int argc, wchar_t** wide) {
    std::vector<std::string> args;
    for (int i = 0; i < argc; ++i) {
        const int n = WideCharToMultiByte(CP_UTF8, 0, wide[i], -1, nullptr, 0, nullptr, nullptr);
        std::string s(size_t(n), '\0');
        WideCharToMultiByte(CP_UTF8, 0, wide[i], -1, &s[0], n, nullptr, nullptr);
        s.pop_back();
        args.push_back(s);
    }
    std::vector<char*> argv;
    for (auto& s : args) argv.push_back(&s[0]);
    try { return run(argc, argv.data()); } catch (const std::exception& e) { std::printf("ERROR %s\n", e.what()); return 1; }
}
#else
int main(int argc, char** argv) {
    try { return run(argc, argv); } catch (const std::exception& e) { std::printf("ERROR %s\n", e.what()); return 1; }
}
#endif
