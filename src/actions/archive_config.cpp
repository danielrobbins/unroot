#include "archive_config.hpp"

#include <charconv>
#include <filesystem>
#include <unistd.h>

#include "app_exception.hpp"
#include "archive_action.hpp"
#include "injections.hpp"
#include "meta.hpp"
#include "parsed_args.hpp"
#include "unified_action_registry.hpp"
#include "util/error_map.hpp"

namespace actions {
namespace {

unsigned int parseIdCount(const std::string& value) {
  unsigned int count = 0;
  const char* begin = value.data();
  const char* end = begin + value.size();
  auto parsed = std::from_chars(begin, end, count);
  if (value.empty() || parsed.ec != std::errc() || parsed.ptr != end ||
      count == 0 || count > util::MaxRichIdCount) {
    throw AppException(
        util::make_error(
            util::LibErr::Invalid, 0,
            "--id-count must be an integer between 1 and " +
                std::to_string(util::MaxRichIdCount)),
        "usage");
  }
  return count;
}

}  // namespace

void PackConfig::configure_parser() {
  ActionConfig::configure_parser();
  parser_
      .add_flag_meta(
          {"--single"}, "Archive an unmanaged caller-owned rootfs as root",
          [this]() { single = true; })
      .add_flag_meta(
          {"--force"}, "Accept recoverable archive metadata warnings",
          [this]() { force = true; })
      .add_flag_meta({"--help", "-h"}, "Display help for this action", []() {})
      .add_positional_meta("ROOT", "Root filesystem to archive",
                           [this](const std::string& value) { root = value; })
      .add_positional_meta(
          "ARCHIVE", "Destination tar archive",
          [this](const std::string& value) { archive = value; });
}

void PackConfig::validate() const {
  if (!std::filesystem::is_directory(root))
    throw AppException(
        util::make_error(util::LibErr::Invalid, 0,
                         "root path is not a directory: " + root),
        "usage");
  if (archive == "-")
    throw AppException(
        util::make_error(util::LibErr::Invalid, 0,
                         "streaming archives are not yet supported"),
        "usage");
}

int PackConfig::handle(const ToBeParsedArgs& args) {
  return ActionConfig::run<PackConfig>(args);
}

void UnpackConfig::configure_parser() {
  ActionConfig::configure_parser();
  parser_
      .allow_trailing_args()
      .add_flag_meta(
          {"--merge"}, "Merge into a managed root, replacing overlapping files",
          [this]() { merge = true; })
      .add_flag_meta(
          {"--discard-dev"}, "Discard the archive's original /dev contents",
          [this]() { discardDev = true; })
      .add_flag_meta(
          {"--native"},
          "Preserve host-native ownership instead of using subordinate IDs",
          [this]() { native = true; })
      .add_flag_meta(
          {"--force"}, "Accept recoverable archive metadata warnings",
          [this]() { force = true; })
      .add_option_meta(
          {"--id-count"}, "<count>",
          "Map rootfs IDs 1 through count using subordinate IDs",
          [this](const std::string& value) {
            idCount = parseIdCount(value);
            idCountSpecified = true;
          })
      .add_multi_option_meta(
          {"--inject"}, "<exclusions>",
          "Disable defaults, for example -hosts,-mtab or -*",
          [this](const std::string& value) {
            std::string error;
            if (!injections::parseUnpackExclusions(
                    value, disabledInjections, error))
              throw AppException(
                  util::make_error(util::LibErr::Invalid, 0, error), "usage");
          })
      .add_option_meta(
          {"--root-prefix"}, "<path>",
          "Use a relative directory inside the archive as the rootfs",
          [this](const std::string& value) { rootPrefix = value; })
      .add_flag_meta(
          {"--flatten"}, "Import an OCI image as a normal root filesystem",
          [this]() { flatten = true; })
      .add_option_meta(
          {"--platform"}, "<linux/arch[/variant]>",
          "Select one platform from a multi-platform OCI image",
          [this](const std::string& value) { platform = value; })
      .add_flag_meta({"--help", "-h"}, "Display help for this action", []() {})
      .add_positional_meta(
          "ARCHIVE", "Source rootfs archives, applied in order",
          [](const std::string&) {})
      .add_positional_meta("ROOT", "Destination root filesystem directory",
                           [](const std::string&) {});
}

void UnpackConfig::postParse(const OptionParser::ParseResult& result) {
  archives = result.positionals;
  archives.insert(archives.end(), result.trailing_args.begin(), result.trailing_args.end());
  root = archives.back();
  archives.pop_back();
}

void UnpackConfig::validate() const {
  for (const auto& archive : archives)
    if (!std::filesystem::is_regular_file(archive))
      throw AppException(
          util::make_error(util::LibErr::Invalid, 0,
                           "archive is not a regular file: " + archive),
          "usage");
  if (flatten && (merge || archives.size() != 1))
    throw AppException(
        util::make_error(util::LibErr::Invalid, 0,
                         "--flatten requires one archive and cannot be combined with --merge"),
        "usage");
  if (std::filesystem::exists(root) && !std::filesystem::is_directory(root))
    throw AppException(
        util::make_error(util::LibErr::Invalid, 0,
                         "root path is not a directory: " + root),
        "usage");
  if (native && idCountSpecified)
    throw AppException(
        util::make_error(util::LibErr::Invalid, 0,
                         "--id-count cannot be combined with --native"),
        "usage");
  if (native && ::geteuid() != 0)
    throw AppException(
        util::make_error(util::LibErr::Invalid, 0,
                         "--native requires host root privileges; run with sudo"),
        "usage");
  if (!rootPrefix.empty() && !meta::validRootPrefix(rootPrefix))
    throw AppException(
        util::make_error(
            util::LibErr::Invalid, 0,
            "--root-prefix expects a normalized relative directory path"),
        "usage");
  if (flatten && !rootPrefix.empty())
    throw AppException(
        util::make_error(util::LibErr::Invalid, 0,
                         "--flatten cannot be combined with --root-prefix"),
        "usage");
  if (!platform.empty() && !flatten)
    throw AppException(
        util::make_error(util::LibErr::Invalid, 0,
                         "--platform requires --flatten"),
        "usage");
}

int UnpackConfig::handle(const ToBeParsedArgs& args) {
  return ActionConfig::run<UnpackConfig>(args);
}

}  // namespace actions

namespace {
const bool pack_registered = []() {
  actions::ActionRegistry::register_action(
      "pack", actions::PackConfig::handle,
      "Capture a mapped root filesystem as a tar archive",
      "Preserves numeric ownership and extended filesystem metadata while "
      "excluding .unroot.",
      "ROOT ARCHIVE [OPTIONS]",
      []() { return std::make_unique<actions::PackConfig>(); });
  return true;
}();

const bool unpack_registered = []() {
  actions::ActionRegistry::register_action(
      "unpack", actions::UnpackConfig::handle,
      "Create a mapped root filesystem from a rootfs archive",
      "Initializes durable ownership metadata and restores full filesystem "
      "metadata; rich subordinate-ID ownership is the default.",
      "ARCHIVE [ARCHIVE ...] ROOT [OPTIONS]",
      []() { return std::make_unique<actions::UnpackConfig>(); });
  return true;
}();
}  // namespace
