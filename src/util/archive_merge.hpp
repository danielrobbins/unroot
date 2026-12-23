#pragma once

#include <string>
#include <vector>

#include "util/progress_style.hpp"

namespace util {

// Ordinary archives have no OCI whiteouts or recursive type replacements.
int mergeArchive(int descriptor, bool force, const std::string& rootPrefix,
                 const std::vector<std::string>& protectedPaths,
                 std::string& error, int progressDescriptor = -1,
                 ProgressStyle progressStyle = ProgressStyle::Ascii);

}  // namespace util
