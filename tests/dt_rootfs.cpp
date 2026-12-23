#include "doctest.h"
#include "test_support.hpp"

#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <string>

#include <sys/stat.h>

#include "util/rootfs.hpp"

namespace fs = std::filesystem;

namespace {

struct TemporaryTree {
  TemporaryTree() {
    root = base / "root";
    outside = base / "outside";
    fs::create_directories(root);
    fs::create_directories(outside);
  }

  test::TempDirectory temporary;
  fs::path base = temporary.root;
  fs::path root;
  fs::path outside;
};

}  // namespace

TEST_CASE("Rootfs creates paths beneath its pinned root") {
  TemporaryTree tree;
  util::Rootfs root(tree.root.string());

  CHECK(root);
  CHECK(root.directory("/.unroot/bin", true));
  CHECK(fs::is_directory(tree.root / ".unroot" / "bin"));
}

TEST_CASE("Rootfs rejects a symlinked parent") {
  TemporaryTree tree;
  fs::create_directory_symlink(tree.outside, tree.root / ".unroot");
  util::Rootfs root(tree.root.string());

  CHECK_FALSE(root.directory("/.unroot/bin", true));
  CHECK_FALSE(fs::exists(tree.outside / "bin"));
  CHECK_FALSE(root.writeTextAtomic("/.unroot/meta.json", "unsafe"));
  CHECK_FALSE(fs::exists(tree.outside / "meta.json"));
}

TEST_CASE("Rootfs atomic writes replace rather than follow final symlinks") {
  TemporaryTree tree;
  fs::path sentinel = tree.outside / "sentinel";
  std::ofstream(sentinel) << "unchanged";
  fs::create_directories(tree.root / ".unroot");
  fs::create_symlink(sentinel, tree.root / ".unroot" / "meta.json");
  util::Rootfs root(tree.root.string());

  CHECK(root.writeTextAtomic("/.unroot/meta.json", "metadata"));
  CHECK(fs::is_regular_file(tree.root / ".unroot" / "meta.json"));
  std::ifstream input(sentinel);
  std::string value;
  input >> value;
  CHECK(value == "unchanged");
}

TEST_CASE("Rootfs atomically installs symlinks") {
  TemporaryTree tree;
  fs::create_directories(tree.root / "etc");
  std::ofstream(tree.root / "etc" / "mtab") << "portable";
  util::Rootfs root(tree.root.string());

  REQUIRE(root.symlinkAtomic("/proc/self/mounts", "/etc/mtab", ::getuid(),
                             ::getgid()));
  CHECK(fs::is_symlink(tree.root / "etc" / "mtab"));
  CHECK(fs::read_symlink(tree.root / "etc" / "mtab") ==
        fs::path("/proc/self/mounts"));
}

TEST_CASE("Rootfs mount targets reject final symlinks") {
  TemporaryTree tree;
  fs::path sentinel = tree.outside / "sentinel";
  std::ofstream(sentinel) << "unchanged";
  fs::create_directories(tree.root / "tmp");
  fs::create_symlink(sentinel, tree.root / "tmp" / "mapped");
  util::Rootfs root(tree.root.string());

  CHECK_FALSE(root.mountTarget("/tmp/mapped", false));
}

TEST_CASE("Rootfs atomic copies replace rather than modify hard links") {
  TemporaryTree tree;
  fs::path source = tree.base / "source";
  fs::path sentinel = tree.outside / "sentinel";
  std::ofstream(source) << "replacement";
  std::ofstream(sentinel) << "unchanged";
  fs::create_directories(tree.root / ".unroot" / "bin");
  fs::create_hard_link(sentinel, tree.root / ".unroot" / "bin" / "wrapper");
  util::Rootfs root(tree.root.string());

  CHECK(root.copyHostFileAtomic(source.string(), "/.unroot/bin/wrapper"));

  std::string sentinelValue;
  std::ifstream(sentinel) >> sentinelValue;
  CHECK(sentinelValue == "unchanged");
  std::string wrapperValue;
  std::ifstream(tree.root / ".unroot" / "bin" / "wrapper") >> wrapperValue;
  CHECK(wrapperValue == "replacement");
}

TEST_CASE("Rootfs resolves absolute symlinks inside the pinned root") {
  TemporaryTree tree;
  fs::create_directories(tree.root / "bin");
  std::ofstream(tree.root / "inside") << "inside";
  std::ofstream(tree.base / "inside") << "outside";
  fs::create_symlink("/inside", tree.root / "bin" / "tool");
  util::Rootfs root(tree.root.string());

  UniqueFd file = root.resolvedFile("/bin/tool");
  REQUIRE(file);
  char content[7]{};
  REQUIRE(::read(file.get(), content, 6) == 6);
  CHECK(std::string(content) == "inside");
}

TEST_CASE("Rootfs clamps parent traversal from symlink targets") {
  TemporaryTree tree;
  fs::create_directories(tree.root / "bin");
  std::ofstream(tree.base / "outside-secret") << "outside";
  fs::create_symlink("../../outside-secret", tree.root / "bin" / "tool");
  util::Rootfs root(tree.root.string());

  CHECK_FALSE(root.resolvedFile("/bin/tool"));
}

TEST_CASE("Rootfs detects symlink loops") {
  TemporaryTree tree;
  fs::create_symlink("/second", tree.root / "first");
  fs::create_symlink("/first", tree.root / "second");
  util::Rootfs root(tree.root.string());

  CHECK_FALSE(root.resolvedFile("/first"));
  CHECK(errno == ELOOP);
}

TEST_CASE("Rootfs identifies the host root by inode") {
  util::Rootfs root("/");

  REQUIRE(root);
  CHECK(root.isHostRoot());
}

namespace {

struct timespec directoryMtime(const fs::path& path) {
  struct stat info {};
  REQUIRE(::stat(path.c_str(), &info) == 0);
  return info.st_mtim;
}

}  // namespace

TEST_CASE("PreservedMtime puts a directory's modification time back") {
  TemporaryTree tree;
  fs::create_directories(tree.root / "etc");
  const struct timespec old[2] = {{1000000000, 0}, {1000000000, 123456789}};
  REQUIRE(::utimensat(AT_FDCWD, (tree.root / "etc").c_str(), old, 0) == 0);
  util::Rootfs root(tree.root.string());
  {
    const auto saved = root.preserveParentMtime("/etc/hosts");
    CHECK(root.touch("/etc/hosts"));
    CHECK(root.move("/etc/hosts", "/etc/hosts.orig"));
    CHECK(root.remove("/etc/hosts.orig"));
    CHECK(directoryMtime(tree.root / "etc").tv_sec != 1000000000);
  }
  const auto restored = directoryMtime(tree.root / "etc");
  CHECK(restored.tv_sec == 1000000000);
  CHECK(restored.tv_nsec == 123456789);
}

TEST_CASE("PreservedMtime leaves later changes alone once it has restored the time") {
  TemporaryTree tree;
  fs::create_directories(tree.root / "etc");
  util::Rootfs root(tree.root.string());
  { const auto saved = root.preserveParentMtime("/etc/hosts"); }
  const struct timespec later[2] = {{1100000000, 0}, {1100000000, 0}};
  REQUIRE(::utimensat(AT_FDCWD, (tree.root / "etc").c_str(), later, 0) == 0);
  CHECK(root.touch("/etc/new"));
  CHECK(directoryMtime(tree.root / "etc").tv_sec != 1100000000);
}

TEST_CASE("PreservedMtime does nothing when the parent directory is missing") {
  TemporaryTree tree;
  util::Rootfs root(tree.root.string());
  { const auto saved = root.preserveParentMtime("/missing/dir/file"); }
  CHECK_FALSE(fs::exists(tree.root / "missing"));
}
