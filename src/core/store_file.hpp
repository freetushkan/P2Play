#pragma once

#include <cstdio>
#include <string>
#include <sys/stat.h>

namespace p2p {
namespace StoreFile {

    // Small indirection keeps the Switch replace-by-rename fallback testable on POSIX CI.
    struct Ops {
        bool (*exists)(const std::string &path);
        bool (*rename)(const std::string &from, const std::string &to);
        bool (*remove)(const std::string &path);
    };

    inline bool systemExists(const std::string &path) {
        struct stat st{};
        return ::stat(path.c_str(), &st) == 0;
    }

    inline bool systemRename(const std::string &from, const std::string &to) {
        return std::rename(from.c_str(), to.c_str()) == 0;
    }

    inline bool systemRemove(const std::string &path) {
        return std::remove(path.c_str()) == 0;
    }

    inline const Ops &systemOps() {
        static const Ops ops{systemExists, systemRename, systemRemove};
        return ops;
    }

    // Recover the only interrupted states of a backup-assisted replacement:
    // no primary + backup means restore the old file; primary + backup means
    // the new file was installed and the leftover backup can be discarded.
    inline bool recoverBackup(const std::string &path, const std::string &backup,
                              const Ops &ops = systemOps()) {
        if (ops.exists(path)) {
            if (ops.exists(backup)) (void)ops.remove(backup);
            return true;
        }
        return !ops.exists(backup) || ops.rename(backup, path);
    }

    // First try the normal atomic replacement. Some console file systems reject
    // rename(temp, existing). In that case move the original aside, install the
    // complete temp file, then remove the backup. If installation fails, restore
    // the original. If restoration is interrupted, recoverBackup() restores it
    // on the next startup before settings are read.
    inline bool replacePreservingOriginal(const std::string &temp, const std::string &path,
                                          const std::string &backup,
                                          const Ops &ops = systemOps()) {
        if (!recoverBackup(path, backup, ops)) return false;
        if (ops.rename(temp, path)) return true;
        if (!ops.exists(path)) return false;
        if (ops.exists(backup) && !ops.remove(backup)) return false;
        if (!ops.rename(path, backup)) return false;
        if (ops.rename(temp, path)) {
            (void)ops.remove(backup);
            return true;
        }
        (void)ops.rename(backup, path);
        return false;
    }

} // namespace StoreFile
} // namespace p2p
