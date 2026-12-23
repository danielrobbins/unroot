#include "archive_engine.hpp"

#include <string>

#include <algorithm>
#include <array>
#include <archive.h>
#include <archive_entry.h>
#include <dirent.h>
#include <fcntl.h>
#include <map>
#include <memory>
#include <sys/stat.h>
#include <unistd.h>
#include <vector>

#include "archive_fd.hpp"
#include "archive_exclusions.hpp"
#include "archive_progress.hpp"
#include "util/rootfs.hpp"

namespace util {

namespace {

using ArchiveReader =
    std::unique_ptr<struct archive, decltype(&archive_read_free)>;
using ArchiveWriter =
    std::unique_ptr<struct archive, decltype(&archive_write_free)>;
using ArchiveEntry =
    std::unique_ptr<struct archive_entry, decltype(&archive_entry_free)>;

std::string archiveMessage(struct archive* object) {
  const char* message = archive_error_string(object);
  return message ? message : "libarchive operation failed";
}

int archiveFailure(struct archive* object, std::string& error) {
  error = archiveMessage(object);
  return 1;
}

bool acceptWarning(struct archive* object, int status, bool force,
                   std::string& message) {
  if (status >= ARCHIVE_OK) return true;
  const std::string detail = archiveMessage(object);
  if (status < ARCHIVE_WARN || !force) {
    message = detail;
    if (status == ARCHIVE_WARN)
      message += "; use --force to accept metadata loss";
    return false;
  }
  if (message.empty()) message = detail;
  return true;
}

std::string normalized(const char* name) {
  if (!name) return {};
  std::string path(name);
  while (path.rfind("./", 0) == 0) path.erase(0, 2);
  return path;
}

bool excluded(const char* name, const std::vector<std::string>& excludes) {
  const std::string path = normalized(name);
  return path == ".unroot" || path.rfind(".unroot/", 0) == 0 ||
         std::any_of(excludes.begin(), excludes.end(), [&](const auto& item) {
           return path == item || path.rfind(item + "/", 0) == 0;
         });
}

bool writeData(struct archive* destination, const void* data, size_t size,
               std::string& message) {
  const auto written = archive_write_data(destination, data, size);
  if (written < 0) {
    archiveFailure(destination, message);
    return false;
  }
  if (static_cast<size_t>(written) != size) {
    message = "archive data write was truncated";
    return false;
  }
  return true;
}

int copyData(struct archive* source, struct archive* destination,
             ArchiveProgress& progress, std::string& message,
             struct archive* progressSource = nullptr) {
  static constexpr std::array<char, 64 * 1024> zeros{};
  const void* data = nullptr;
  size_t size = 0;
  la_int64_t offset = 0;
  la_int64_t position = 0;
  int status;
  while ((status = archive_read_data_block(source, &data, &size, &offset)) ==
         ARCHIVE_OK) {
    if (offset < position) {
      message = "archive disk reader returned overlapping data";
      return 1;
    }
    while (position < offset) {
      const size_t amount = static_cast<size_t>(
          std::min<la_int64_t>(offset - position, zeros.size()));
      if (!writeData(destination, zeros.data(), amount, message)) return 1;
      position += static_cast<la_int64_t>(amount);
    }
    if (!writeData(destination, data, size, message)) return 1;
    position += static_cast<la_int64_t>(size);
    progress.update(progressSource ? progressSource : destination);
  }
  return status == ARCHIVE_EOF ? 0 : archiveFailure(source, message);
}

using FileId = std::pair<la_int64_t, la_int64_t>;
using FileLinks = std::map<FileId, std::string>;

bool rootOnlyOwnership(struct archive_entry* entry) {
  if (archive_entry_uid(entry) != 0 || archive_entry_gid(entry) != 0)
    return false;
  const int aclTypes = ARCHIVE_ENTRY_ACL_TYPE_ACCESS |
                       ARCHIVE_ENTRY_ACL_TYPE_DEFAULT;
  archive_entry_acl_reset(entry, aclTypes);
  int type, permissions, tag, qualifier;
  const char* name;
  while (archive_entry_acl_next(entry, aclTypes, &type, &permissions, &tag,
                                &qualifier, &name) == ARCHIVE_OK) {
    if ((tag == ARCHIVE_ENTRY_ACL_USER || tag == ARCHIVE_ENTRY_ACL_GROUP) &&
        qualifier != 0)
      return false;
  }
  return true;
}

bool writeEntry(struct archive* disk, struct archive* writer,
                struct archive_entry* entry, const std::string& name,
                FileLinks& links, ArchiveProgress& progress, bool force, bool rootOnly,
                std::string& message) {
  // The single-ID namespace exposes unmapped owners as overflow IDs. Never
  // publish those IDs as if they described the original rootfs ownership.
  if (rootOnly && !rootOnlyOwnership(entry)) {
    message = "--single cannot represent file or ACL ownership: " + name;
    return false;
  }
  archive_entry_set_pathname(entry, name.c_str());
  if (archive_entry_filetype(entry) != AE_IFREG)
    archive_entry_set_size(entry, 0);
  else if (archive_entry_nlink(entry) > 1) {
    const FileId id{archive_entry_dev(entry), archive_entry_ino64(entry)};
    auto [found, inserted] = links.emplace(id, name);
    if (!inserted) {
      archive_entry_set_hardlink(entry, found->second.c_str());
      archive_entry_set_size(entry, 0);
    }
  }
  if (!acceptWarning(writer, archive_write_header(writer, entry), force,
                     message) ||
      (archive_entry_size(entry) != 0 &&
       copyData(disk, writer, progress, message) != 0))
    return false;
  progress.update(writer);
  return true;
}

bool validRelativePath(const std::string& path) {
  if (path.empty() || path.front() == '/') return false;
  size_t start = 0;
  while (start <= path.size()) {
    const size_t end = path.find('/', start);
    const std::string component = path.substr(
        start, (end == std::string::npos ? path.size() : end) - start);
    if (component.empty() || component == "." || component == "..")
      return false;
    if (end == std::string::npos) break;
    start = end + 1;
  }
  return true;
}

bool configureWriterFilter(struct archive* writer, const std::string& filter,
                           std::string& message) {
  if (filter.empty() || filter == "none") return true;
  if (archive_write_add_filter_by_name(writer, filter.c_str()) != ARCHIVE_OK) {
    archiveFailure(writer, message);
    return false;
  }
  if (filter == "xz" &&
      archive_write_set_filter_option(writer, "xz", "threads", "0") !=
          ARCHIVE_OK) {
    archiveFailure(writer, message);
    return false;
  }
  return true;
}

bool writeSubstitution(
    struct archive* writer,
    const archiveio::Substitution& substitution, FileLinks& links,
    ArchiveProgress& progress, bool force, bool rootOnly, std::string& message) {
  if (!validRelativePath(substitution.source) ||
      !validRelativePath(substitution.destination)) {
    message = "invalid archive substitution path";
    return false;
  }
  ArchiveReader disk(archive_read_disk_new(), archive_read_free);
  ArchiveEntry entry(archive_entry_new(), archive_entry_free);
  if (!disk || !entry) {
    message = "unable to allocate archive substitution reader";
    return false;
  }
  Rootfs root(".");
  UniqueFd pinned = root.file(substitution.source, O_PATH);
  struct stat original {};
  if (!pinned || ::fstat(pinned.get(), &original) != 0 ||
      (!S_ISREG(original.st_mode) && !S_ISLNK(original.st_mode))) {
    message = "unable to pin preserved injection original: " + substitution.source;
    return false;
  }
  UniqueFd parent;
  std::string source;
  if (S_ISREG(original.st_mode)) {
    // Follow only our descriptor, never reopen the mutable backup pathname.
    pinned = reopenArchiveDescriptor(pinned.get(), O_RDONLY, message);
    if (!pinned) return false;
    source = Rootfs::fdPath(pinned.get());
    archive_read_disk_set_symlink_logical(disk.get());
  } else {
    const auto separator = substitution.source.rfind('/');
    parent = root.directory(separator == std::string::npos
                                ? "/" : substitution.source.substr(0, separator));
    if (!parent) {
      message = "unable to pin preserved symlink parent";
      return false;
    }
    source = Rootfs::fdPath(parent.get()) + "/" +
             substitution.source.substr(separator == std::string::npos ? 0 : separator + 1);
    archive_read_disk_set_symlink_physical(disk.get());
  }
  archive_read_disk_set_behavior(disk.get(), ARCHIVE_READDISK_RESTORE_ATIME);
  if (archive_read_disk_open(disk.get(), source.c_str()) != ARCHIVE_OK) {
    archiveFailure(disk.get(), message);
    return false;
  }
  const int status = archive_read_next_header2(disk.get(), entry.get());
  if (!acceptWarning(disk.get(), status, force, message) || status == ARCHIVE_EOF) {
    if (status == ARCHIVE_EOF && message.empty())
      message = "archive substitution source is missing";
    archive_read_close(disk.get());
    return false;
  }
  if (archive_entry_dev(entry.get()) != original.st_dev ||
      archive_entry_ino64(entry.get()) != static_cast<la_int64_t>(original.st_ino) ||
      archive_entry_filetype(entry.get()) != (original.st_mode & S_IFMT)) {
    message = "preserved injection original changed while packing";
    return false;
  }
  if (S_ISLNK(original.st_mode)) {
    // Keep the original link text even if its directory entry is replaced.
    std::vector<char> target(static_cast<size_t>(original.st_size) + 1);
    const ssize_t size = ::readlinkat(pinned.get(), "", target.data(), target.size());
    if (size < 0 || static_cast<size_t>(size) >= target.size()) {
      message = "unable to read preserved symlink";
      return false;
    }
    target[static_cast<size_t>(size)] = '\0';
    archive_entry_set_symlink(entry.get(), target.data());
  }
  if (!writeEntry(disk.get(), writer, entry.get(), substitution.destination,
                  links, progress, force, rootOnly, message)) return false;
  archive_read_close(disk.get());
  return true;
}

struct ExtractionProgress {
  ArchiveProgress& output;
  struct archive* reader;
};

void extractionProgress(void* data) {
  auto* progress = static_cast<ExtractionProgress*>(data);
  progress->output.update(progress->reader);
}

bool safePath(const char* raw, std::vector<std::string>& components,
              bool allowRoot = false) {
  if (!raw || !*raw || *raw == '/') return false;
  components.clear();
  const std::string path(raw);
  size_t start = 0;
  while (start <= path.size()) {
    const size_t end = path.find('/', start);
    const std::string component = path.substr(
        start, (end == std::string::npos ? path.size() : end) - start);
    if (!component.empty() && component != ".") {
      if (component == "..") return false;
      components.push_back(component);
    }
    if (end == std::string::npos) break;
    start = end + 1;
  }
  return allowRoot || !components.empty();
}

bool reservedPath(const std::vector<std::string>& components,
                  const std::vector<std::string>& rootPrefix = {}) {
  return (!components.empty() && components.front() == ".unroot") ||
         (!rootPrefix.empty() && components.size() > rootPrefix.size() &&
          std::equal(rootPrefix.begin(), rootPrefix.end(), components.begin()) &&
          components[rootPrefix.size()] == ".unroot");
}

bool archivePath(struct archive_entry* entry, std::vector<std::string>& path,
                 std::string& message,
                 const std::vector<std::string>& rootPrefix = {}) {
  if (!safePath(archive_entry_pathname(entry), path, true) ||
      reservedPath(path, rootPrefix) ||
      (path.empty() && (archive_entry_filetype(entry) != AE_IFDIR ||
                        archive_entry_hardlink(entry)))) {
    message = "archive contains an unsafe or reserved path";
    return false;
  }
  if (const char* target = archive_entry_hardlink(entry)) {
    std::vector<std::string> link;
    if (!safePath(target, link) || reservedPath(link, rootPrefix)) {
      message = "archive contains an unsafe or reserved hard-link target";
      return false;
    }
  }
  return true;
}

std::string canonicalPath(const char* raw) {
  std::vector<std::string> parts;
  if (!safePath(raw, parts)) return {};
  std::string path;
  for (const auto& part : parts) {
    if (!path.empty()) path += '/';
    path += part;
  }
  return path;
}

// Copy archive entries without materializing them on disk. In particular,
// device headers require no mknod privilege and keep their original IDs.
bool copyEntry(struct archive* reader, struct archive* writer,
               struct archive_entry* entry, ArchiveProgress& progress,
               std::string& message, bool extracting = false) {
  return acceptWarning(writer, archive_write_header(writer, entry), false, message) &&
         copyData(reader, writer, progress, message, extracting ? reader : writer) == 0 &&
         acceptWarning(writer, archive_write_finish_entry(writer), false, message);
}

class DeviceArchive {
 public:
  explicit DeviceArchive(const archiveio::DeviceTree& options) : options_(options) {}

  bool valid(std::string& message) const {
    if ((options_.path.empty() && options_.descriptor >= 0) ||
        (!options_.path.empty() && !validRelativePath(options_.path))) {
      message = "invalid preserved /dev archive configuration";
      return false;
    }
    return true;
  }

  bool contains(const std::string& path) const {
    return !options_.path.empty() &&
           (path == options_.path || path.rfind(options_.path + "/", 0) == 0);
  }

  bool checkLink(struct archive_entry* entry, std::string& message) const {
    if (options_.path.empty()) return true;
    if (const char* target = archive_entry_hardlink(entry)) {
      const auto path = canonicalPath(archive_entry_pathname(entry));
      const auto link = canonicalPath(target);
      if (link.empty() || contains(path) != contains(link)) {
        message = "hard link crosses the preserved /dev boundary: " + path;
        return false;
      }
    }
    return true;
  }

  bool begin(std::string& message) {
    if (!valid(message)) return false;
    if (options_.descriptor < 0) return true;
    descriptor_ = reopenArchiveDescriptor(options_.descriptor, O_WRONLY | O_TRUNC, message);
    if (!descriptor_) return false;
    writer_.reset(archive_write_new());
    if (!writer_) { message = "unable to allocate /dev archive writer"; return false; }
    if (archive_write_set_format_pax(writer_.get()) != ARCHIVE_OK ||
        archive_write_open_fd(writer_.get(), descriptor_.get()) != ARCHIVE_OK) {
      archiveFailure(writer_.get(), message);
      return false;
    }
    return true;
  }

  bool save(struct archive* reader, struct archive_entry* entry,
            ArchiveProgress& progress, std::string& message) {
    if (!writer_)
      return acceptWarning(reader, archive_read_data_skip(reader), false, message);
    if ((archive_format(reader) & ARCHIVE_FORMAT_BASE_MASK) == ARCHIVE_FORMAT_CPIO &&
        archive_entry_filetype(entry) == AE_IFREG && archive_entry_nlink(entry) > 1) {
      const char* target = archive_entry_hardlink(entry);
      const std::string first = target ? target : archive_entry_pathname(entry);
      auto pending = cpioLinks_.find(first);
      // New cpio can put the body on the last link; tar needs it on the first.
      // Retain only headers until that body arrives, never the file contents.
      if ((!target && archive_entry_size(entry) == 0) || pending != cpioLinks_.end()) {
        ArchiveEntry saved(archive_entry_clone(entry), archive_entry_free);
        if (!saved) { message = "unable to preserve cpio hard link"; return false; }
        auto& entries = cpioLinks_[first];
        entries.push_back(std::move(saved));
        if (archive_entry_size(entry) == 0)
          return acceptWarning(reader, archive_read_data_skip(reader), false, message);
        archive_entry_set_size(entries.front().get(), archive_entry_size(entry));
        if (!copyEntry(reader, writer_.get(), entries.front().get(), progress, message, true) ||
            !writeCpioLinks(entries, 1, message)) return false;
        cpioLinks_.erase(first);
        return true;
      }
      if (target) {
        // Old cpio repeats the body on each link; tar stores it only once.
        archive_entry_set_size(entry, 0);
        return writeHeader(entry, message) &&
               acceptWarning(reader, archive_read_data_skip(reader), false, message);
      }
    }
    return copyEntry(reader, writer_.get(), entry, progress, message, true);
  }

  bool finish(std::string& message) {
    // Groups without a body describe empty files (possibly only some links).
    for (auto& group : cpioLinks_)
      if (!writeCpioLinks(group.second, 0, message)) return false;
    cpioLinks_.clear();
    if (writer_ && !acceptWarning(writer_.get(), archive_write_close(writer_.get()),
                                  false, message)) return false;
    if (!options_.path.empty() &&
        !Rootfs(".").directory("/" + options_.path, true)) {
      message = "unable to create runtime /dev directory";
      return false;
    }
    return true;
  }

  bool restore(struct archive* output, const std::vector<std::string>& patterns,
               ArchiveProgress& progress, bool rootOnly, std::string& message) {
    if (options_.descriptor < 0) return true;
    descriptor_ = reopenArchiveDescriptor(options_.descriptor, O_RDONLY, message);
    if (!descriptor_) return false;
    ArchiveReader reader(archive_read_new(), archive_read_free);
    if (!reader) { message = "unable to allocate /dev archive reader"; return false; }
    archive_read_support_format_tar(reader.get());
    if (archive_read_open_fd(reader.get(), descriptor_.get(), 10240) != ARCHIVE_OK) {
      archiveFailure(reader.get(), message);
      return false;
    }
    struct archive_entry* entry = nullptr;
    int status;
    while ((status = archive_read_next_header(reader.get(), &entry)) != ARCHIVE_EOF) {
      if (!acceptWarning(reader.get(), status, false, message)) return false;
      const auto path = canonicalPath(archive_entry_pathname(entry));
      if (!contains(path) || !checkLink(entry, message)) {
        if (message.empty()) message = "preserved /dev archive contains an invalid path";
        return false;
      }
      if (archiveio::excludedByPattern(path, patterns)) continue;
      if (const char* target = archive_entry_hardlink(entry)) {
        if (archiveio::excludedByPattern(canonicalPath(target), patterns)) {
          message = "preserved /dev hard link refers to an excluded path: " + path;
          return false;
        }
      }
      if (rootOnly && !rootOnlyOwnership(entry)) {
        message = "--single cannot represent preserved /dev ownership: " + path;
        return false;
      }
      if (!copyEntry(reader.get(), output, entry, progress, message)) return false;
    }
    return true;
  }

 private:
  bool writeHeader(struct archive_entry* entry, std::string& message) {
    return acceptWarning(writer_.get(), archive_write_header(writer_.get(), entry), false, message) &&
           acceptWarning(writer_.get(), archive_write_finish_entry(writer_.get()), false, message);
  }

  bool writeCpioLinks(std::vector<ArchiveEntry>& entries, size_t begin,
                      std::string& message) {
    for (size_t index = begin; index < entries.size(); ++index) {
      archive_entry_set_size(entries[index].get(), 0);
      if (!writeHeader(entries[index].get(), message)) return false;
    }
    return true;
  }

  const archiveio::DeviceTree& options_;
  UniqueFd descriptor_;
  ArchiveWriter writer_{nullptr, archive_write_free};
  std::map<std::string, std::vector<ArchiveEntry>> cpioLinks_;
};

UniqueFd openDirectory(int parent, const std::string& name) {
  return UniqueFd(::openat(parent, name.c_str(),
                           O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC));
}

UniqueFd openParent(const std::vector<std::string>& components) {
  UniqueFd current(::open(".", O_RDONLY | O_DIRECTORY | O_CLOEXEC));
  for (size_t index = 0; current && index + 1 < components.size(); ++index)
    current = openDirectory(current.get(), components[index]);
  return current;
}

bool removeChild(int directory, const std::string& name) {
  struct stat info {};
  if (::fstatat(directory, name.c_str(), &info, AT_SYMLINK_NOFOLLOW) != 0)
    return errno == ENOENT;
  if (!S_ISDIR(info.st_mode)) return ::unlinkat(directory, name.c_str(), 0) == 0;

  UniqueFd child = openDirectory(directory, name);
  if (!child) return errno == ENOENT;
  const int scanDescriptor = ::fcntl(child.get(), F_DUPFD_CLOEXEC, 0);
  DIR* stream = scanDescriptor >= 0 ? ::fdopendir(scanDescriptor) : nullptr;
  if (!stream) {
    if (scanDescriptor >= 0) ::close(scanDescriptor);
    return false;
  }
  std::vector<std::string> children;
  errno = 0;
  while (dirent* entry = ::readdir(stream)) {
    const std::string childName(entry->d_name);
    if (childName != "." && childName != "..")
      children.push_back(childName);
  }
  const bool listed = errno == 0;
  ::closedir(stream);
  if (!listed) return false;
  for (const auto& childName : children)
    if (!removeChild(child.get(), childName)) return false;
  child.reset();
  return ::unlinkat(directory, name.c_str(), AT_REMOVEDIR) == 0;
}

bool clearDirectory(const std::vector<std::string>& components) {
  UniqueFd directory(::open(".", O_RDONLY | O_DIRECTORY | O_CLOEXEC));
  for (const auto& component : components) {
    directory = openDirectory(directory.get(), component);
    if (!directory) return errno == ENOENT;
  }
  const int scanDescriptor = ::fcntl(directory.get(), F_DUPFD_CLOEXEC, 0);
  DIR* stream = scanDescriptor >= 0 ? ::fdopendir(scanDescriptor) : nullptr;
  if (!stream) {
    if (scanDescriptor >= 0) ::close(scanDescriptor);
    return false;
  }
  std::vector<std::string> children;
  errno = 0;
  while (dirent* entry = ::readdir(stream)) {
    const std::string name(entry->d_name);
    if (name != "." && name != ".." &&
        !(components.empty() && name == ".unroot"))
      children.push_back(name);
  }
  const bool listed = errno == 0;
  ::closedir(stream);
  if (!listed) return false;
  for (const auto& name : children)
    if (!removeChild(directory.get(), name)) return false;
  return true;
}

struct Whiteout {
  std::vector<std::string> path;
  bool opaque = false;
};

bool whiteoutEntry(struct archive_entry* entry,
                   const std::vector<std::string>& path,
                   Whiteout& whiteout, bool& marker,
                   std::string& message) {
  const std::string& name = path.back();
  marker = name.rfind(".wh.", 0) == 0;
  if (!marker) return true;
  const bool regular = archive_entry_filetype(entry) == AE_IFREG;
  const bool device = archive_entry_filetype(entry) == AE_IFCHR &&
                      archive_entry_devmajor(entry) == 0 &&
                      archive_entry_devminor(entry) == 0;
  if (!regular && !device) {
    message = "OCI whiteout marker has an invalid file type";
    return false;
  }
  whiteout.path.assign(path.begin(), path.end() - 1);
  if (name == ".wh..wh..opq") {
    whiteout.opaque = true;
    return true;
  }
  const std::string target = name.substr(4);
  if (target.empty() || target == "." || target == ".." ||
      (whiteout.path.empty() && target == ".unroot")) {
    message = "OCI whiteout marker has an invalid target";
    return false;
  }
  whiteout.path.push_back(target);
  return true;
}

bool scanAndApplyWhiteouts(int descriptor, std::string& message) {
  UniqueFd input = reopenArchiveDescriptor(descriptor, O_RDONLY, message);
  if (!input) return false;
  ArchiveReader reader(archive_read_new(), archive_read_free);
  if (!reader) {
    message = "unable to allocate OCI layer reader";
    return false;
  }
  archive_read_support_filter_all(reader.get());
  archive_read_support_format_all(reader.get());
  if (archive_read_open_fd(reader.get(), input.get(), 10240) != ARCHIVE_OK) {
    archiveFailure(reader.get(), message);
    return false;
  }

  std::vector<Whiteout> whiteouts;
  struct archive_entry* entry = nullptr;
  int status;
  while ((status = archive_read_next_header(reader.get(), &entry)) !=
         ARCHIVE_EOF) {
    if (status == ARCHIVE_RETRY) continue;
    if (status < ARCHIVE_WARN) {
      archiveFailure(reader.get(), message);
      return false;
    }
    std::vector<std::string> path;
    if (!archivePath(entry, path, message)) return false;
    Whiteout whiteout;
    bool marker = false;
    if (!path.empty() &&
        !whiteoutEntry(entry, path, whiteout, marker, message)) return false;
    if (marker) whiteouts.push_back(std::move(whiteout));
    if (archive_read_data_skip(reader.get()) < ARCHIVE_WARN) {
      archiveFailure(reader.get(), message);
      return false;
    }
  }
  if (status != ARCHIVE_EOF) {
    archiveFailure(reader.get(), message);
    return false;
  }
  archive_read_close(reader.get());

  for (const auto& whiteout : whiteouts) {
    if (whiteout.opaque && !clearDirectory(whiteout.path)) {
      message = "unable to apply OCI opaque-directory marker";
      return false;
    }
  }
  for (const auto& whiteout : whiteouts) {
    if (whiteout.opaque) continue;
    UniqueFd parent = openParent(whiteout.path);
    if (!parent) {
      if (errno == ENOENT) continue;
      message = "unable to resolve OCI whiteout target";
      return false;
    }
    if (!removeChild(parent.get(), whiteout.path.back())) {
      message = "unable to apply OCI whiteout";
      return false;
    }
  }
  return true;
}

bool prepareLayerPath(struct archive_entry* entry,
                      const std::vector<std::string>& path,
                      bool& marker, bool& rootDirectory,
                      std::string& message) {
  rootDirectory = path.empty();
  if (rootDirectory) return true;
  Whiteout whiteout;
  if (!whiteoutEntry(entry, path, whiteout, marker, message)) return false;
  if (marker) return true;
  UniqueFd parent = openParent(path);
  if (!parent) {
    if (errno == ENOENT) return true;
    message = "unable to resolve OCI layer destination";
    return false;
  }
  struct stat existing {};
  if (::fstatat(parent.get(), path.back().c_str(), &existing,
                AT_SYMLINK_NOFOLLOW) != 0)
    return errno == ENOENT;
  if (archive_entry_filetype(entry) == AE_IFDIR && S_ISDIR(existing.st_mode))
    return true;
  if (!removeChild(parent.get(), path.back())) {
    message = "unable to replace a lower OCI layer path";
    return false;
  }
  return true;
}

int extractArchive(int descriptor, bool force, bool layer,
                   std::string& message, int progressDescriptor,
                   ProgressStyle progressStyle,
                   const archiveio::DeviceTree& devices,
                   const std::string& rootPrefix = {}) {
  std::vector<std::string> prefix;
  if (!rootPrefix.empty() && !safePath(rootPrefix.c_str(), prefix)) {
    message = "invalid archive root prefix";
    return 1;
  }
  DeviceArchive dev(devices);
  if (!dev.begin(message)) return 1;
  if (layer && !scanAndApplyWhiteouts(descriptor, message)) return 1;
  UniqueFd input = reopenArchiveDescriptor(descriptor, O_RDONLY, message);
  if (!input) return 1;
  ArchiveReader reader(archive_read_new(), archive_read_free);
  if (!reader) {
    message = "unable to allocate libarchive reader";
    return 1;
  }
  archive_read_support_filter_all(reader.get());
  archive_read_support_format_all(reader.get());
  if (archive_read_open_fd(reader.get(), input.get(), 10240) != ARCHIVE_OK)
    return archiveFailure(reader.get(), message);

  ArchiveProgress progress(progressDescriptor,
                           layer ? "Applying OCI layer" : "Extracting rootfs",
                           progressStyle, archiveDescriptorSize(input.get()));
  ExtractionProgress extraction{progress, reader.get()};
  archive_read_extract_set_progress_callback(reader.get(),
                                             extractionProgress, &extraction);

  int options =
      ARCHIVE_EXTRACT_OWNER | ARCHIVE_EXTRACT_PERM | ARCHIVE_EXTRACT_TIME |
      ARCHIVE_EXTRACT_ACL | ARCHIVE_EXTRACT_FFLAGS | ARCHIVE_EXTRACT_XATTR |
      ARCHIVE_EXTRACT_SPARSE | ARCHIVE_EXTRACT_SECURE_SYMLINKS |
      ARCHIVE_EXTRACT_SECURE_NODOTDOT |
      ARCHIVE_EXTRACT_SECURE_NOABSOLUTEPATHS;
  if (!layer) options |= ARCHIVE_EXTRACT_NO_OVERWRITE;
  ArchiveEntry rootEntry(nullptr, archive_entry_free);
  struct archive_entry* entry = nullptr;
  int status;
  while ((status = archive_read_next_header(reader.get(), &entry)) !=
         ARCHIVE_EOF) {
    if (status == ARCHIVE_RETRY) continue;
    std::vector<std::string> path;
    if (!acceptWarning(reader.get(), status, force, message) ||
        !archivePath(entry, path, message, prefix) ||
        !dev.checkLink(entry, message)) return 1;
    if (dev.contains(canonicalPath(archive_entry_pathname(entry)))) {
      if (!dev.save(reader.get(), entry, progress, message)) return 1;
      progress.update(reader.get());
      continue;
    }
    bool marker = false;
    bool rootDirectory = path.empty();
    if (layer && !prepareLayerPath(entry, path, marker, rootDirectory, message)) {
      archive_read_close(reader.get());
      return 1;
    }
    if (rootDirectory) {
      // libarchive restores existing-directory timestamps immediately. Save the
      // root attributes until its children are written, including restrictive modes.
      rootEntry.reset(archive_entry_clone(entry));
      if (!rootEntry) {
        message = "unable to preserve archive root directory metadata";
        return 1;
      }
      archive_entry_set_pathname(rootEntry.get(), ".");
      marker = true;
    }
    if (marker) {
      if (archive_read_data_skip(reader.get()) < ARCHIVE_WARN) {
        archiveFailure(reader.get(), message);
        archive_read_close(reader.get());
        return 1;
      }
      continue;
    }
    if (!acceptWarning(reader.get(),
                       archive_read_extract(reader.get(), entry, options),
                       force, message)) {
      archive_read_close(reader.get());
      return 1;
    }
    progress.update(reader.get());
  }
  if (!dev.finish(message)) return 1;
  if (rootEntry && !acceptWarning(
          reader.get(), archive_read_extract(reader.get(), rootEntry.get(),
                                             options & ~ARCHIVE_EXTRACT_NO_OVERWRITE),
          force, message)) return 1;
  progress.update(reader.get());
  progress.complete();
  archive_read_close(reader.get());
  return 0;
}

}  // namespace

int unpackArchive(int descriptor, bool force, std::string& message,
                   int progressDescriptor, ProgressStyle progressStyle,
                   const archiveio::DeviceTree& devices,
                   const std::string& rootPrefix) {
  return extractArchive(descriptor, force, false, message,
                        progressDescriptor, progressStyle, devices, rootPrefix);
}

int applyOciLayer(int descriptor, bool force, std::string& message,
                  int progressDescriptor, ProgressStyle progressStyle,
                  const archiveio::DeviceTree& devices) {
  return extractArchive(descriptor, force, true, message,
                        progressDescriptor, progressStyle, devices);
}

int packArchive(int descriptor, const std::string& filter,
                const std::vector<std::string>& excludes,
                const std::vector<std::string>& patterns,
                const std::vector<archiveio::Substitution>& substitutions,
                bool force, bool rootOnly,
                std::string& message, int progressDescriptor,
                ProgressStyle progressStyle,
                const archiveio::DeviceTree& devices) {
  DeviceArchive dev(devices);
  if (!dev.valid(message)) return 1;
  UniqueFd output =
      reopenArchiveDescriptor(descriptor, O_WRONLY | O_TRUNC, message);
  if (!output) return 1;
  ArchiveWriter writer(archive_write_new(), archive_write_free);
  ArchiveReader disk(archive_read_disk_new(), archive_read_free);
  if (!writer || !disk) {
    message = "unable to allocate libarchive writer";
    return 1;
  }
  if (archive_write_set_format_pax(writer.get()) != ARCHIVE_OK ||
      !configureWriterFilter(writer.get(), filter, message) ||
      archive_write_open_fd(writer.get(), output.get()) != ARCHIVE_OK)
    return archiveFailure(writer.get(), message);
  archive_read_disk_set_symlink_physical(disk.get());
  archive_read_disk_set_behavior(disk.get(), ARCHIVE_READDISK_RESTORE_ATIME);
  if (archive_read_disk_open(disk.get(), ".") != ARCHIVE_OK) {
    return archiveFailure(disk.get(), message);
  }

  ArchiveProgress progress(progressDescriptor, "Packing rootfs",
                           progressStyle);
  FileLinks links;
  ArchiveEntry entry(archive_entry_new(), archive_entry_free);
  int status;
  while ((status = archive_read_next_header2(disk.get(), entry.get())) !=
         ARCHIVE_EOF) {
    if (status == ARCHIVE_RETRY) continue;
    if (!acceptWarning(disk.get(), status, force, message)) {
      archive_read_close(disk.get());
      archive_write_close(writer.get());
      return 1;
    }
    const char* name = archive_entry_pathname(entry.get());
    const auto path = canonicalPath(name);
    if (dev.contains(path) &&
        (devices.descriptor >= 0 || path != devices.path)) {
      archive_entry_clear(entry.get());
      continue;
    }
    if (excluded(name, excludes) ||
        archiveio::excludedByPattern(normalized(name), patterns)) {
      archive_entry_clear(entry.get());
      continue;
    }
    if (!dev.contains(path) && archive_read_disk_can_descend(disk.get()))
      archive_read_disk_descend(disk.get());
    if (!writeEntry(disk.get(), writer.get(), entry.get(),
                    name ? name : "", links, progress, force, rootOnly, message)) {
      if (message.empty()) archiveFailure(writer.get(), message);
      archive_read_close(disk.get());
      archive_write_close(writer.get());
      return 1;
    }
    archive_entry_clear(entry.get());
  }
  for (const auto& substitution : substitutions) {
    if (dev.contains(substitution.destination)) continue;
    if (archiveio::excludedByPattern(substitution.destination, patterns)) continue;
    if (!writeSubstitution(writer.get(), substitution, links, progress, force, rootOnly,
                           message)) {
      archive_read_close(disk.get());
      archive_write_close(writer.get());
      return 1;
    }
  }
  if (!dev.restore(writer.get(), patterns, progress, rootOnly, message)) return 1;
  const int closeStatus = archive_write_close(writer.get());
  if (!acceptWarning(writer.get(), closeStatus, force, message)) {
    const int result = 1;
    archive_read_close(disk.get());
    return result;
  }
  progress.update(writer.get());
  progress.complete();
  archive_read_close(disk.get());
  return 0;
}

}  // namespace util
