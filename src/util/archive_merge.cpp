#include "archive_merge.hpp"

#include <archive.h>
#include <archive_entry.h>
#include <array>
#include <cerrno>
#include <filesystem>
#include <fcntl.h>
#include <iomanip>
#include <iostream>
#include <map>
#include <memory>
#include <set>
#include <sstream>
#include <stdexcept>
#include <sys/stat.h>
#include <sys/xattr.h>
#include <unistd.h>

#include "archive_fd.hpp"
#include "archive_progress.hpp"
#include "util/rootfs.hpp"

namespace util {
namespace {
namespace fs = std::filesystem;

using Reader = std::unique_ptr<struct archive, decltype(&archive_read_free)>;
using Writer = std::unique_ptr<struct archive, decltype(&archive_write_free)>;
using Entry = std::unique_ptr<struct archive_entry, decltype(&archive_entry_free)>;
struct Member {
  mode_t type;
  std::string link;
};
using Members = std::map<std::string, Member>;

[[noreturn]] void fail(const std::string& message) {
  throw std::runtime_error(message);
}

std::string archiveError(struct archive* reader) {
  const char* error = archive_error_string(reader);
  return error ? error : "unable to read merge archive";
}

std::string pathName(const char* raw) {
  if (!raw || !*raw || *raw == '/') fail("merge archive contains an unsafe path");
  fs::path result;
  for (const auto& part : fs::path(raw)) {
    if (part == "..") fail("merge archive contains an unsafe path");
    if (part != "." && !part.empty()) result /= part;
  }
  return result.empty() ? "." : result.string();
}

bool within(const std::string& path, const std::string& directory) {
  return path == directory || path.rfind(directory + "/", 0) == 0;
}

bool reserved(const std::string& path, const std::string& prefix) {
  return within(path, ".unroot") ||
         (!prefix.empty() && within(path, prefix + "/.unroot"));
}

Members inspect(int descriptor, const std::string& prefix,
                const std::vector<std::string>& protectedPaths) {
  std::string error;
  UniqueFd input = reopenArchiveDescriptor(descriptor, O_RDONLY, error);
  if (!input) fail(error);
  Reader reader(archive_read_new(), archive_read_free);
  if (!reader) fail("unable to allocate merge reader");
  archive_read_support_filter_all(reader.get());
  archive_read_support_format_all(reader.get());
  if (archive_read_open_fd(reader.get(), input.get(), 10240) != ARCHIVE_OK)
    fail(archiveError(reader.get()));
  const std::string dev = prefix.empty() ? "dev" : prefix + "/dev";
  Members members;
  struct archive_entry* entry;
  int status;
  while ((status = archive_read_next_header(reader.get(), &entry)) != ARCHIVE_EOF) {
    if (status != ARCHIVE_OK) fail(archiveError(reader.get()));
    const auto path = pathName(archive_entry_pathname(entry));
    const char* link = archive_entry_hardlink(entry);
    Member member{archive_entry_filetype(entry), link ? pathName(link) : ""};
    if (reserved(path, prefix) || (!member.link.empty() && reserved(member.link, prefix)))
      fail("merge archive contains the reserved .unroot metadata tree");
    if (within(path, dev) && (path != dev || member.type != AE_IFDIR || link))
      fail("merging additional /dev contents is not supported yet: " + path);
    if (!member.link.empty() && within(member.link, dev))
      fail("merge hard link crosses the /dev boundary: " + path);
    for (const auto& protectedPath : protectedPaths)
      if (within(path, protectedPath))
        fail("merge would overwrite an active injection: " + path + "; remove the injection first");
    if (path == "." && (member.type != AE_IFDIR || link))
      fail("merge archive root must be a directory");
    if (!members.emplace(path, std::move(member)).second)
      fail("merge archive contains a duplicate path: " + path);
    if (archive_read_data_skip(reader.get()) != ARCHIVE_OK)
      fail(archiveError(reader.get()));
  }
  for (const auto& [path, member] : members) {
    auto parent = fs::path(path).parent_path();
    while (!parent.empty()) {
      auto found = members.find(parent.string());
      if (found != members.end() &&
          (found->second.type != AE_IFDIR || !found->second.link.empty()))
        fail("merge archive has a non-directory parent: " + parent.string());
      parent = parent.parent_path();
    }
    if (member.link.empty()) continue;
    std::set<std::string> seen{path};
    std::string target = member.link;
    while (true) {
      if (!seen.insert(target).second) fail("merge archive has a hard-link cycle: " + path);
      const auto found = members.find(target);
      if (found == members.end())
        fail("merge hard-link target must be in the same archive: " + target);
      if (found->second.link.empty()) {
        if (found->second.type != AE_IFREG)
          fail("merge hard-link target must be a regular file: " + target);
        break;
      }
      target = found->second.link;
    }
  }
  return members;
}

void extractStaged(int descriptor, bool force, const Members& members,
                   const std::string& dev, std::string& warning,
                   int progressDescriptor, ProgressStyle progressStyle) {
  std::string error;
  UniqueFd input = reopenArchiveDescriptor(descriptor, O_RDONLY, error);
  if (!input) fail(error);
  Reader reader(archive_read_new(), archive_read_free);
  if (!reader) fail("unable to allocate merge extraction reader");
  archive_read_support_filter_all(reader.get());
  archive_read_support_format_all(reader.get());
  if (archive_read_open_fd(reader.get(), input.get(), 10240) != ARCHIVE_OK)
    fail(archiveError(reader.get()));
  const auto require = [&](int status) {
    if (status >= ARCHIVE_OK) return;
    const std::string detail = archiveError(reader.get());
    if (status < ARCHIVE_WARN || !force) fail(detail);
    warning = detail;
  };
  ArchiveProgress progress(progressDescriptor, "Staging merge", progressStyle,
                           archiveDescriptorSize(input.get()));
  struct ProgressContext { ArchiveProgress& progress; struct archive* reader; } context{progress, reader.get()};
  archive_read_extract_set_progress_callback(reader.get(), [](void* value) {
    auto& context = *static_cast<ProgressContext*>(value);
    context.progress.update(context.reader);
  }, &context);
  const int options = ARCHIVE_EXTRACT_OWNER | ARCHIVE_EXTRACT_PERM |
      ARCHIVE_EXTRACT_TIME | ARCHIVE_EXTRACT_ACL | ARCHIVE_EXTRACT_FFLAGS |
      ARCHIVE_EXTRACT_XATTR | ARCHIVE_EXTRACT_SPARSE |
      ARCHIVE_EXTRACT_SECURE_SYMLINKS | ARCHIVE_EXTRACT_SECURE_NODOTDOT |
      ARCHIVE_EXTRACT_SECURE_NOABSOLUTEPATHS | ARCHIVE_EXTRACT_NO_OVERWRITE;
  std::vector<Entry> links;
  Entry rootEntry(nullptr, archive_entry_free);
  struct archive_entry* entry;
  int status;
  while ((status = archive_read_next_header(reader.get(), &entry)) != ARCHIVE_EOF) {
    require(status);
    const auto path = pathName(archive_entry_pathname(entry));
    if (path == dev) continue;
    // The staging root already exists; restore its archived metadata last.
    if (path == ".") {
      rootEntry.reset(archive_entry_clone(entry));
      if (!rootEntry) fail("unable to retain merge root metadata");
      archive_entry_set_pathname(rootEntry.get(), ".");
      require(archive_read_data_skip(reader.get()));
      continue;
    }
    // Tar can name the link before its data. Defer links until all bodies exist;
    // cpio has its own data-placement rules, which libarchive handles directly.
    if ((archive_format(reader.get()) & ARCHIVE_FORMAT_BASE_MASK) == ARCHIVE_FORMAT_TAR &&
        archive_entry_hardlink(entry)) {
      std::string target = members.at(path).link;
      while (!members.at(target).link.empty()) target = members.at(target).link;
      links.emplace_back(archive_entry_clone(entry), archive_entry_free);
      if (!links.back()) fail("unable to retain merge hard-link header");
      archive_entry_set_hardlink(links.back().get(), target.c_str());
      require(archive_read_data_skip(reader.get()));
    } else {
      // Children may have created a parent before its directory header. This
      // private, initially empty tree must take the explicitly archived metadata.
      const int entryOptions = archive_entry_filetype(entry) == AE_IFDIR
          ? options & ~ARCHIVE_EXTRACT_NO_OVERWRITE : options;
      require(archive_read_extract(reader.get(), entry, entryOptions));
    }
    progress.update(reader.get());
  }
  for (const auto& link : links)
    require(archive_read_extract(reader.get(), link.get(), options));
  if (rootEntry)
    require(archive_read_extract(reader.get(), rootEntry.get(),
                                options & ~ARCHIVE_EXTRACT_NO_OVERWRITE));
  require(archive_read_close(reader.get()));
  progress.complete();
}

class Staging {
 public:
  Staging() : root(::open(".", O_RDONLY | O_DIRECTORY | O_CLOEXEC)),
              metadata(Rootfs(".").directory(".unroot")) {
    if (!root || !metadata) fail("unable to open managed root for merging");
    std::string pattern = "/proc/self/fd/" + std::to_string(metadata.get()) + "/merge-XXXXXX";
    std::vector<char> buffer(pattern.begin(), pattern.end());
    buffer.push_back('\0');
    if (!::mkdtemp(buffer.data())) fail("unable to create merge staging directory");
    path = buffer.data();
  }
  ~Staging() {
    (void)::fchdir(root.get());
    std::error_code ignored;
    fs::remove_all(path, ignored);
  }
  UniqueFd root;
  UniqueFd metadata;
  fs::path path;
};

std::map<std::string, std::string> attributes(int fd) {
  const auto size = ::flistxattr(fd, nullptr, 0);
  if (size < 0) {
    if (errno == ENOTSUP) return {};
    fail("unable to inspect directory extended attributes");
  }
  std::vector<char> names(static_cast<size_t>(size));
  if (::flistxattr(fd, names.data(), names.size()) != size)
    fail("directory extended attributes changed during merge");
  std::map<std::string, std::string> result;
  for (size_t offset = 0; offset < names.size();) {
    std::string name(names.data() + offset);
    offset += name.size() + 1;
    const auto length = ::fgetxattr(fd, name.c_str(), nullptr, 0);
    if (length < 0) fail("unable to read directory extended attribute: " + name);
    std::string value(static_cast<size_t>(length), '\0');
    if (::fgetxattr(fd, name.c_str(), value.data(), value.size()) != length)
      fail("directory extended attribute changed during merge: " + name);
    result.emplace(std::move(name), std::move(value));
  }
  return result;
}

UniqueFd readableDirectory(const Rootfs& root, const std::string& path) {
  auto pinned = root.directory(path);
  if (!pinned) fail("unable to open merge directory: " + path);
  UniqueFd fd(::openat(pinned.get(), ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC));
  if (!fd) fail("unable to read merge directory: " + path);
  return fd;
}

class Merge {
 public:
  Merge(const fs::path& staged, const Members& members, const std::string& prefix)
      : source(staged.string()), destination("."), stagedPath(staged), members(members),
        dev(prefix.empty() ? "dev" : prefix + "/dev") {}

  ~Merge() {
    // Adding children changes parent mtimes, not their declared metadata.
    // Restore existing directory timestamps even after a partial I/O failure.
    for (const auto& [path, times] : timestamps) {
      auto fd = destination.directory(path);
      if (fd) (void)::utimensat(fd.get(), ".", times.data(), 0);
    }
  }

  void plan(const std::string& path = ".") {
    if (path == dev) return;
    struct stat incoming {}, existing {};
    const auto inspectPath = [&](const Rootfs& root, struct stat& info) {
      if (path == ".") {
        auto fd = root.directory("");
        return fd && ::fstat(fd.get(), &info) == 0;
      }
      return root.lstat(path, info);
    };
    if (!inspectPath(source, incoming)) fail("unable to inspect staged path: " + path);
    if (!inspectPath(destination, existing)) {
      if (errno != ENOENT) fail("merge destination has an inaccessible or symlinked parent: " + path);
      moves.push_back(path);
      return;
    }
    if (S_ISDIR(incoming.st_mode) != S_ISDIR(existing.st_mode))
      fail("merge directory/file conflict: " + path);
    if (incoming.st_dev != existing.st_dev)
      fail("merge cannot cross a mounted filesystem: " + path);
    if (!S_ISDIR(incoming.st_mode)) {
      moves.push_back(path);
      replaced.insert(path);
      return;
    }
    auto old = readableDirectory(destination, path);
    if (members.count(path)) {
      auto fresh = readableDirectory(source, path);
      const auto before = attributes(old.get()), after = attributes(fresh.get());
      std::ostringstream changes;
      const auto label = path == "." ? "/" : "/" + path;
      if ((incoming.st_mode & 07777) != (existing.st_mode & 07777))
        changes << "Warning: " << label << " permissions changed from "
                << std::oct << std::setfill('0') << std::setw(4) << (existing.st_mode & 07777)
                << " to " << std::setw(4) << (incoming.st_mode & 07777) << std::dec << '\n';
      if (incoming.st_uid != existing.st_uid || incoming.st_gid != existing.st_gid)
        changes << "Warning: " << label << " ownership changed from "
                << existing.st_uid << ':' << existing.st_gid << " to "
                << incoming.st_uid << ':' << incoming.st_gid << '\n';
      if (before != after)
        changes << "Warning: " << label << " ACLs or extended attributes changed\n";
      if (!changes.str().empty()) {
        Reader disk(archive_read_disk_new(), archive_read_free);
        Entry entry(archive_entry_new(), archive_entry_free);
        if (!disk || !entry) fail("unable to allocate directory metadata reader");
        archive_entry_set_pathname(entry.get(), (stagedPath / path).c_str());
        if (archive_read_disk_entry_from_file(disk.get(), entry.get(), fresh.get(), &incoming) != ARCHIVE_OK)
          fail(archiveError(disk.get()));
        archive_entry_set_pathname(entry.get(), path.c_str());
        std::vector<std::string> removed;
        for (const auto& [name, value] : before)
          if (!after.count(name)) removed.push_back(name);
        directories.push_back({std::move(entry), std::move(removed), changes.str()});
      }
    }
    timestamps.emplace(path, std::array<timespec, 2>{existing.st_atim, existing.st_mtim});
    for (const auto& child : fs::directory_iterator(stagedPath / path)) {
      const auto name = child.path().filename().string();
      plan(path == "." ? name : path + "/" + name);
    }
  }

  void apply() {
    for (const auto& path : moves) {
      const auto parent = fs::path(path).parent_path().string();
      const auto name = fs::path(path).filename().string();
      auto from = source.directory(parent);
      auto to = destination.directory(parent);
      if (!from || !to ||
          ::renameat(from.get(), name.c_str(), to.get(), name.c_str()) != 0)
        fail("unable to merge path: " + path);
      if (replaced.count(path)) std::cerr << "Replaced: /" << path << '\n';
    }
    if (directories.empty()) return;
    Writer disk(archive_write_disk_new(), archive_write_free);
    if (!disk) fail("unable to allocate directory metadata writer");
    const auto require = [&](int status) {
      if (status != ARCHIVE_OK) fail(archiveError(disk.get()));
    };
    require(archive_write_disk_set_options(disk.get(),
        ARCHIVE_EXTRACT_OWNER | ARCHIVE_EXTRACT_PERM | ARCHIVE_EXTRACT_ACL |
        ARCHIVE_EXTRACT_XATTR | ARCHIVE_EXTRACT_FFLAGS | ARCHIVE_EXTRACT_SECURE_SYMLINKS |
        ARCHIVE_EXTRACT_SECURE_NODOTDOT | ARCHIVE_EXTRACT_SECURE_NOABSOLUTEPATHS));
    // Apply children before parents, after all moves. Libarchive sets metadata
    // but does not remove obsolete xattrs (including POSIX ACLs) for us.
    for (auto it = directories.rbegin(); it != directories.rend(); ++it) {
      auto fd = readableDirectory(destination, archive_entry_pathname(it->entry.get()));
      for (const auto& name : it->removed)
        if (::fremovexattr(fd.get(), name.c_str()) != 0)
          fail("unable to remove superseded directory attribute: " + name);
      require(archive_write_header(disk.get(), it->entry.get()));
      require(archive_write_finish_entry(disk.get()));
    }
    require(archive_write_close(disk.get()));
    for (const auto& directory : directories) std::cerr << directory.warning;
  }

 private:
  Rootfs source;
  Rootfs destination;
  fs::path stagedPath;
  const Members& members;
  std::string dev;
  std::vector<std::string> moves;
  std::set<std::string> replaced;
  struct DirectoryUpdate {
    Entry entry;
    std::vector<std::string> removed;
    std::string warning;
  };
  std::vector<DirectoryUpdate> directories;
  std::map<std::string, std::array<timespec, 2>> timestamps;
};

}  // namespace

int mergeArchive(int descriptor, bool force, const std::string& rootPrefix,
                 const std::vector<std::string>& protectedPaths,
                 std::string& error, int progressDescriptor,
                 ProgressStyle progressStyle) {
  try {
    const auto members = inspect(descriptor, rootPrefix, protectedPaths);
    Staging staging;
    const auto tree = staging.path / "tree";
    fs::create_directory(tree);
    if (::chdir(tree.c_str()) != 0) fail("unable to enter merge staging directory");
    extractStaged(descriptor, force, members,
                  rootPrefix.empty() ? "dev" : rootPrefix + "/dev",
                  error, progressDescriptor, progressStyle);
    if (::fchdir(staging.root.get()) != 0) fail("unable to return to merge destination");
    Merge merge(tree, members, rootPrefix);
    merge.plan();
    merge.apply();
    return 0;
  } catch (const std::exception& exception) {
    error = exception.what();
    return 1;
  }
}

}  // namespace util
