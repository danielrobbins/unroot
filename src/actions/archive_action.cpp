#include "archive_action.hpp"

#include <algorithm>
#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <fcntl.h>
#include <iostream>
#include <unistd.h>
#include <vector>

#include "app_exception.hpp"
#include "archive_backend.hpp"
#include "archive_config.hpp"
#include "archive_input.hpp"
#include "archive_inspector.hpp"
#include "filesystem_inspector.hpp"
#include "meta.hpp"
#include "exclusions.hpp"
#include "injections.hpp"
#include "oci.hpp"
#include "util/archive_lock.hpp"
#include "util/error_map.hpp"
#include "util/fd.hpp"
#include "util/rootfs.hpp"

namespace actions {
namespace {
namespace fs = std::filesystem;

[[noreturn]] void fail(const std::string& message) {
  throw AppException(util::make_error(util::LibErr::Invalid, 0, message),
                     "archive");
}

fs::path absolutePath(const fs::path& path) {
  std::error_code error;
  fs::path absolute = fs::absolute(path, error);
  if (error) fail("unable to resolve path: " + path.string());
  fs::path result = fs::weakly_canonical(absolute, error);
  if (error) fail("unable to resolve path: " + path.string());
  return result;
}

bool isWithin(const fs::path& root, const fs::path& path) {
  const fs::path relative = path.lexically_relative(root);
  if (relative.empty() || relative == ".") return true;
  return *relative.begin() != "..";
}

bool rootfsHasPayload(const fs::path& root) {
  for (const auto& entry : fs::directory_iterator(root))
    if (entry.path().filename() != ".unroot") return true;
  return false;
}

util::IdMapPlan resolvedMap(const fs::path& root, util::IdMapMode mode,
                            unsigned int count, bool specified) {
  auto result = meta::resolveIdMap(root, mode, count, specified);
  if (!result) fail("idmap: " + result.error);
  return std::move(result.plan);
}

util::IdMapPlan unpackMap(const fs::path& root, util::IdMapMode mode,
                          unsigned int count, bool specified) {
  auto stored = meta::readIdMap(root);
  if (!stored.error.empty()) fail("idmap: " + stored.error);
  if (stored.found) {
    if (stored.plan.mode != mode)
      fail("requested ownership mode differs from initialized rootfs");
    const unsigned int storedCount = util::subordinateIdCount(stored.plan);
    return resolvedMap(root, mode, specified ? count : storedCount, specified);
  }
  auto selected = meta::selectIdMap(
      mode, mode == util::IdMapMode::Rich ? count : 0);
  if (!selected) fail("idmap: " + selected.error);
  return std::move(selected.plan);
}

class ArchiveOutput {
 public:
  explicit ArchiveOutput(const fs::path& destination)
      : destination_(destination) {
    std::string pattern =
        (destination.parent_path() / ".unroot-archive-XXXXXX").string();
    std::vector<char> writable(pattern.begin(), pattern.end());
    writable.push_back('\0');
    char* directory = ::mkdtemp(writable.data());
    if (!directory) fail("unable to create temporary archive directory");
    directory_ = directory;
    temporary_ = directory_ / destination.filename();
    descriptor_.reset(::open(temporary_.c_str(),
                             O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0666));
    if (!descriptor_) fail("unable to create temporary archive output");
  }

  ~ArchiveOutput() {
    if (!temporary_.empty()) (void)::unlink(temporary_.c_str());
    if (!directory_.empty()) (void)::rmdir(directory_.c_str());
  }

  int descriptor() const { return descriptor_.get(); }

  void publish() {
    if (::fsync(descriptor_.get()) != 0) fail("unable to sync archive output");
    descriptor_.reset();
    if (::rename(temporary_.c_str(), destination_.c_str()) != 0)
      fail("unable to publish archive output");
    temporary_.clear();
    if (::rmdir(directory_.c_str()) == 0) directory_.clear();
  }

 private:
  fs::path destination_;
  fs::path directory_;
  fs::path temporary_;
  UniqueFd descriptor_;
};

void requireMappedOwnership(const archiveinfo::ArchiveReport& report,
                            const util::IdMapPlan& idmap) {
  const uint64_t maximum = std::max(report.maxUid, report.maxGid);
  if (maximum > util::MaxMappedId)
    fail("archive ownership exceeds the Linux UID/GID domain");
  if (idmap.mode != util::IdMapMode::Rich) return;
  const uint64_t limit = util::subordinateIdCount(idmap);
  const auto& required = report.outsideDev;
  if (required.maxUid <= limit && required.maxGid <= limit) return;
  fail("archive ownership exceeds the selected rich ID map; use --id-count " +
       std::to_string(std::max(required.maxUid, required.maxGid)) + " or unpack "
       "with --native");
}

void requireFilesystemCapabilities(const archiveinfo::ArchiveReport& report,
                                   const fs::path& root, bool force) {
  const bool needsAcl = report.outsideDev.posixAcl;
  const bool needsXattr = report.outsideDev.xattr;
  if (!needsAcl && !needsXattr) return;
  auto inspected = fsinfo::FilesystemInspector().inspect(root);
  if (!inspected)
    fail("unable to inspect destination filesystem: " + inspected.error);
  const auto require = [&](bool needed, const fsinfo::Capability& capability,
                           const char* metadata) {
    if (!needed || capability.supported) return;
    std::string message = "archive contains " + std::string(metadata) +
                          ", but the destination filesystem cannot preserve "
                          "them";
    if (!capability.detail.empty()) message += ": " + capability.detail;
    if (!force) fail(message + "; use --force to accept metadata loss");
    std::cerr << "Warning: " << message << "; continuing due to --force\n";
  };
  require(needsAcl, inspected.caps.posixAcl, "POSIX ACLs");
  require(needsXattr, inspected.caps.xattr, "extended attributes");
}

}  // namespace

int ArchiveAction::perform(const PackConfig& config) {
  const fs::path root = absolutePath(config.root);
  const fs::path archivePath = absolutePath(config.archive);
  auto archiveLock = util::acquireArchiveLock(root, false);
  if (!archiveLock) fail(archiveLock.error);
  if (!archiveLock.matchesRoot()) fail("ROOT changed during archive operation");
  const fs::path pinnedRoot = archiveLock.pinnedRoot();
  if (isWithin(root, archivePath))
    fail("archive destination must be outside ROOT");
  if (!fs::is_directory(archivePath.parent_path()))
    fail("archive destination directory does not exist");
  archive::Backend backend;
  if (!backend) fail(backend.error());
  ArchiveOutput output(archivePath);

  auto stored = meta::readIdMap(pinnedRoot);
  if (!stored.error.empty()) fail("idmap: " + stored.error);
  if (config.single && stored.found)
    fail("--single cannot override recorded rootfs ownership mappings");
  if (!config.single && !stored.found)
    fail(
        "rootfs has no ID-map metadata; use --single for a caller-owned "
        "rootfs, or unpack an archive to initialize a managed rootfs");
  auto idmap = config.single
                   ? util::makeSingleIdMap(::getuid(), ::getgid())
                   : resolvedMap(pinnedRoot, stored.plan.mode,
                                 util::subordinateIdCount(stored.plan), false);
  auto resolvedLayout = meta::resolveRootLayout(pinnedRoot);
  if (!resolvedLayout) fail("layout: " + resolvedLayout.error);
  archiveio::DeviceTree devices;
  UniqueFd devArchive;
  const auto& layout = resolvedLayout.layout;
  if (layout.devPolicy != meta::DevPolicy::Existing) {
    devices.path = layout.inManagedRoot("/dev").substr(1);
    if (layout.devPolicy == meta::DevPolicy::Preserve) {
      devArchive = util::Rootfs(pinnedRoot.string()).file(
          archiveio::DeviceArchive, O_RDONLY | O_NONBLOCK);
      if (!devArchive) fail("preserved /dev archive is missing or inaccessible");
      devices.descriptor = devArchive.get();
    }
  }
  auto injectionPlan = injections::archivePlan(resolvedLayout.layout);
  if (!injectionPlan) fail(injectionPlan.error);
  if (!exclusions::archivePatterns(resolvedLayout.layout, injectionPlan.patterns,
                                   injectionPlan.error))
    fail(injectionPlan.error);

  if (!archiveLock.matchesRoot()) fail("ROOT changed during archive operation");
  const int result = backend.create(pinnedRoot, idmap, output.descriptor(),
                                    archivePath, injectionPlan, config.force, devices);
  if (result == -1) fail("unable to prepare archive output");
  if (!archiveLock.matchesRoot()) fail("ROOT changed during archive operation");
  if (result == 0) output.publish();
  return result;
}

int ArchiveAction::perform(const UnpackConfig& config) {
  const fs::path root = absolutePath(config.root);
  archive::Backend backend;
  if (!backend) fail(backend.error());
  std::vector<archiveio::Input> inputs;
  for (const auto& name : config.archives) {
    const auto path = absolutePath(name);
    if (isWithin(root, path)) fail("archive source must be outside ROOT");
    inputs.emplace_back(path);
    if (!inputs.back()) fail(inputs.back().error());
  }
  const auto& input = inputs.front();
  auto archiveLock = util::acquireArchiveLock(root, true);
  if (!archiveLock) fail(archiveLock.error);
  const fs::path pinnedRoot = archiveLock.pinnedRoot();
  if (!archiveLock.matchesRoot()) fail("ROOT changed during archive operation");
  const bool populated = rootfsHasPayload(pinnedRoot);
  if (populated && !config.merge)
    fail("ROOT must be empty before unpacking; use --merge for a managed root");
  const auto stored = meta::readIdMap(pinnedRoot);
  if (!stored.error.empty()) fail("idmap: " + stored.error);
  if (populated && !stored.found)
    fail("--merge requires a managed root with recorded ownership mappings");
  const bool merging = config.merge && stored.found;
  std::string rootPrefix = config.rootPrefix;
  std::vector<std::string> protectedPaths;
  if (merging) {
    auto layout = meta::resolveRootLayout(pinnedRoot);
    if (!layout) fail("layout: " + layout.error);
    if (!rootPrefix.empty() && rootPrefix != layout.layout.rootPrefix)
      fail("--merge cannot change the recorded root prefix");
    rootPrefix = layout.layout.rootPrefix;
    if (config.discardDev && layout.layout.devPolicy != meta::DevPolicy::Discard)
      fail("--merge cannot change the recorded /dev policy");
    auto injectionPlan = injections::archivePlan(layout.layout);
    if (!injectionPlan) fail(injectionPlan.error);
    protectedPaths = std::move(injectionPlan.excludes);
  }
  std::vector<archiveinfo::ArchiveReport> reports;
  for (const auto& source : inputs) {
    auto inspected = archiveio::Inspector().inspect(source, rootPrefix);
    if (!inspected) fail("unable to inspect archive: " + inspected.error);
    if (inspected.report.reservedMetadata || inspected.report.rootPrefixReservedMetadata)
      fail("archive contains the reserved .unroot metadata tree");
    if (inspected.report.unsafePaths.count != 0)
      fail("archive contains paths outside the rootfs");
    if (inspected.report.ociLayout && (merging || inputs.size() != 1))
      fail("OCI imports must be unpacked separately before merging ordinary archives");
    reports.push_back(std::move(inspected.report));
  }
  std::unique_ptr<oci::ImportPlan> ociPlan;
  if (reports.front().ociLayout) {
    if (!config.flatten)
      fail("archive is an OCI image layout; use unpack --flatten to import "
           "its layers as a normal root filesystem");
    auto prepared = oci::prepare(input, backend, config.platform);
    if (!prepared) fail("unable to prepare OCI image: " + prepared.error);
    ociPlan = std::move(prepared.plan);
  } else if (config.flatten) {
    fail("--flatten requires an OCI image-layout archive");
  }
  if (!merging && !rootPrefix.empty() && !reports.front().rootPrefixPresent)
    fail("archive does not contain root prefix: " + rootPrefix);
  const auto mode = merging ? stored.plan.mode
                            : (config.native ? util::IdMapMode::Native : util::IdMapMode::Rich);
  if (merging && config.native && mode != util::IdMapMode::Native)
    fail("--merge cannot change the recorded ownership mode");
  if (mode == util::IdMapMode::Native && config.idCountSpecified)
    fail("--id-count cannot be used with recorded native ownership");
  auto idmap = unpackMap(pinnedRoot, mode, config.idCount,
                         config.idCountSpecified);
  for (const auto& report : reports) {
    const auto& rootfsReport = ociPlan ? ociPlan->report() : report;
    requireMappedOwnership(rootfsReport, idmap);
    requireFilesystemCapabilities(rootfsReport, pinnedRoot, config.force);
  }
  if (merging) {
    for (const auto& source : inputs) {
      if (!archiveLock.matchesRoot()) fail("ROOT changed during archive operation");
      const int result = backend.merge(pinnedRoot, idmap, source, config.force,
                                        rootPrefix, protectedPaths);
      if (result == -1) fail("unable to prepare archive for merging");
      if (!archiveLock.matchesRoot()) fail("ROOT changed during archive operation");
      if (result != 0) return result;
    }
    return 0;
  }
  archiveLock.preserveRoot();
  auto initialized = meta::initializeIdMap(pinnedRoot, idmap, root);
  if (!initialized) fail("idmap: " + initialized.error);
  if (initialized.plan.mode != mode)
    fail("rootfs ownership mode changed during initialization");

  const bool preserveDev = !config.discardDev && !ociPlan;
  std::string devError;
  if (!meta::setDevPolicy(pinnedRoot, preserveDev, devError)) fail(devError);
  util::Rootfs managed(pinnedRoot.string());
  archiveio::DeviceTree devices{
      config.rootPrefix.empty() ? "dev" : config.rootPrefix + "/dev", -1};
  UniqueFd devArchive;
  if (preserveDev) {
    devArchive = managed.file(archiveio::DeviceArchiveTemporary,
                             O_WRONLY | O_CREAT | O_EXCL, 0600);
    if (!devArchive) fail("unable to create preserved /dev archive");
    devices.descriptor = devArchive.get();
  }

  if (!archiveLock.matchesRoot()) fail("ROOT changed during archive operation");
  int result = 0;
  if (ociPlan) {
    if (ociPlan->image().layers.empty() && !managed.directory("/dev", true))
      fail("unable to create runtime /dev directory");
    for (const auto& layer : ociPlan->image().layers) {
      archiveio::Input layerInput(layer.archive);
      if (!layerInput) fail(layerInput.error());
      result = backend.applyLayer(pinnedRoot, initialized.plan, layerInput,
                                  config.force);
      if (result != 0) break;
    }
  } else {
    result = backend.extract(pinnedRoot, initialized.plan, input, config.force,
                             devices, config.rootPrefix);
  }
  if (preserveDev) {
    if (result == 0 && (::fsync(devArchive.get()) != 0 ||
                        !managed.move(archiveio::DeviceArchiveTemporary,
                                      archiveio::DeviceArchive)))
      fail("unable to publish preserved /dev archive");
    if (result != 0) (void)managed.remove(archiveio::DeviceArchiveTemporary);
  }
  if (result == -1) fail("unable to prepare archive for extraction");
  if (!archiveLock.matchesRoot()) fail("ROOT changed during archive operation");
  if (result == 0) {
    std::string error;
    if (!exclusions::update(pinnedRoot.string(), "add", {exclusions::HostKeys}, error))
      fail("exclusions: " + error);
    if (!config.rootPrefix.empty() &&
        !meta::setRootPrefix(pinnedRoot, config.rootPrefix, error))
      fail("layout: " + error);
    if (ociPlan &&
        !meta::setOciProvenance(pinnedRoot, ociPlan->provenance(), error))
      fail("OCI metadata: " + error);
    for (size_t index = 1; index < inputs.size(); ++index) {
      if (!archiveLock.matchesRoot()) fail("ROOT changed during archive operation");
      result = backend.merge(pinnedRoot, initialized.plan, inputs[index], config.force,
                              rootPrefix, {});
      if (result == -1) fail("unable to prepare archive for merging");
      if (!archiveLock.matchesRoot()) fail("ROOT changed during archive operation");
      if (result != 0) return result;
    }
    auto resolvedLayout = meta::resolveRootLayout(pinnedRoot);
    if (!resolvedLayout) fail("layout: " + resolvedLayout.error);
    if (!injections::add(
            resolvedLayout.layout, initialized.plan,
            injections::defaults(config.disabledInjections), error))
      fail("injections: " + error);
  }
  return result;
}

}  // namespace actions
