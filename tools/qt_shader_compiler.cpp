// Compile a GLSL compute shader to SPIR-V, and with a third argument also to Metal, with the compiler inside
// Qt's ShaderTools library, which comes with PyQt6. Built and run by tools/compile_shaders.py on a Mac.
//
// PyQt6 has neither headers nor a Python interface for that library, so the few classes needed are declared here
// the way Qt 6 lays them out in memory. Their destructors do nothing: a run ends after one shader.
#include <fstream>
#include <iostream>
#include <iterator>
#include <string>
#include <utility>

template <typename T> struct Block {  // what QByteArray, QString and QList look like inside
  void* owner = nullptr;
  const T* data = nullptr;
  long long size = 0;
  Block() {}
  Block(const T* d, long long n) : data(d), size(n) {}
  Block(const Block& o) : owner(o.owner), data(o.data), size(o.size) {}
  ~Block() {}
};
struct QByteArray : Block<char> { using Block::Block; };
struct QString : Block<char16_t> { using Block::Block; };
template <typename T> class QList : public Block<T> { public: using Block<T>::Block; };

class QShaderVersion { public: int version, flags; };
class QShaderCode { public: QByteArray shader, entry; };
class QShaderKey;
class QShader {
public:
  enum Stage { ComputeStage = 5 };
  enum Source { SpirvShader = 0, MslShader = 4 };
  enum Variant { StandardShader = 0 };
  QShader(const QShader&);
  ~QShader();
  bool isValid() const;
  QShaderCode shader(const QShaderKey&) const;
private:
  void* d;
};
class QShaderKey { public: QShader::Source source; QShaderVersion version; QShader::Variant variant; };
class QShaderBaker {
public:
  QShaderBaker();
  ~QShaderBaker();
  void setSourceString(const QByteArray&, QShader::Stage, const QString&);
  void setGeneratedShaders(const QList<std::pair<QShader::Source, QShaderVersion>>&);
  void setGeneratedShaderVariants(const QList<QShader::Variant>&);
  QShader bake();
  QString errorMessage() const;
private:
  void* d;
};

int main(int argc, char** argv) {
  if (argc < 3) { std::cerr << "qt_shader_compiler SHADER.comp OUT.spv [OUT.metal]\n"; return 2; }
  std::ifstream in(argv[1], std::ios::binary);
  const std::string text((std::istreambuf_iterator<char>(in)), {});
  const std::pair<QShader::Source, QShaderVersion> wanted[] = {{QShader::SpirvShader, {100, 0}}, {QShader::MslShader, {21, 0}}};
  const QShader::Variant variant = QShader::StandardShader;
  const int outputs = argc > 3 ? 2 : 1;
  QShaderBaker baker;
  baker.setGeneratedShaders({wanted, outputs});
  baker.setGeneratedShaderVariants({&variant, 1});
  baker.setSourceString({text.data(), (long long)text.size()}, QShader::ComputeStage, QString());
  const QShader shader = baker.bake();
  if (!shader.isValid()) {
    const QString why = baker.errorMessage();
    for (long long i = 0; i < why.size; ++i) std::cerr << char(why.data[i] < 128 ? why.data[i] : '?');
    std::cerr << "\n";
    return 1;
  }
  for (int i = 0; i < outputs; ++i) {
    const QShaderCode code = shader.shader({wanted[i].first, wanted[i].second, variant});
    if (code.shader.size <= 0) { std::cerr << "nothing generated\n"; return 1; }
    std::ofstream(argv[2 + i], std::ios::binary).write(code.shader.data, code.shader.size);
  }
}
