#pragma once

#include <string>
#include <vector>

#include "config_base.hpp"
#include "util/idmap.hpp"

namespace actions {

class ArchiveAction;

class PackConfig : public ActionConfig {
 public:
  using ActionClass = ArchiveAction;

  std::string root;
  std::string archive;
  bool force = false;
  bool single = false;

  std::string getActionName() const override { return "pack"; }
  void validate() const override;
  static int handle(const ToBeParsedArgs& args);

 protected:
  void configure_parser() override;
};

class UnpackConfig : public ActionConfig {
 public:
  using ActionClass = ArchiveAction;

  std::vector<std::string> archives;
  std::string root;
  bool merge = false;
  bool native = false;
  bool force = false;
  unsigned int idCount = util::DefaultRichIdCount;
  bool idCountSpecified = false;
  std::vector<std::string> disabledInjections;
  std::string rootPrefix;
  bool flatten = false;
  bool discardDev = false;
  std::string platform;

  std::string getActionName() const override { return "unpack"; }
  void validate() const override;
  static int handle(const ToBeParsedArgs& args);

 protected:
  void configure_parser() override;
  void postParse(const OptionParser::ParseResult& result) override;

};

}  // namespace actions
