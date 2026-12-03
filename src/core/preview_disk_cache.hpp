#pragma once

// Disk-backed libtorrent info/resume metadata for transient catalog previews.
// The file mtime is the sliding last-access timestamp; no RAM cache survives close.

#include <algorithm>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <dirent.h>
#include <fstream>
#include <iterator>
#include <mutex>
#include <string>
#include <sys/stat.h>
#include <utime.h>

namespace p2p::PreviewDiskCache {
    inline std::mutex &mutex() {
        static std::mutex value;
        return value;
    }

    inline bool validHash(const std::string &hash) {
        return (hash.size() == 40 || hash.size() == 64) &&
            std::all_of(hash.begin(), hash.end(), [](unsigned char ch) {
                return (ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f') ||
                       (ch >= 'A' && ch <= 'F');
            });
    }

    inline std::string directory(const std::string &dataDir) {
        return dataDir + "/preview-cache";
    }

    inline std::string path(const std::string &dataDir, const std::string &hash) {
        return directory(dataDir) + "/" + hash + ".resume";
    }

    inline bool ensureDirectory(const std::string &dir) {
        if (mkdir(dir.c_str(), 0700) == 0 || errno == EEXIST) {
            struct stat st{};
            return stat(dir.c_str(), &st) == 0 && S_ISDIR(st.st_mode);
        }
        return false;
    }

    inline bool store(const std::string &dataDir, const std::string &hash,
                      int64_t now, const std::string &bytes) {
        if (!validHash(hash) || bytes.empty() || bytes.size() > (64u << 20)) return false;
        std::lock_guard<std::mutex> lock(mutex());
        const std::string dir = directory(dataDir);
        if (!ensureDirectory(dir)) return false;
        const std::string target = path(dataDir, hash);
        const std::string temporary = target + ".tmp";
        FILE *file = std::fopen(temporary.c_str(), "wb");
        if (!file) return false;
        bool ok = std::fwrite(bytes.data(), 1, bytes.size(), file) == bytes.size();
        ok = std::fclose(file) == 0 && ok;
        if (!ok) {
            std::remove(temporary.c_str());
            return false;
        }
        if (std::rename(temporary.c_str(), target.c_str()) != 0) {
            std::remove(temporary.c_str());
            return false;
        }
        const struct utimbuf times {static_cast<time_t>(now), static_cast<time_t>(now)};
        utime(target.c_str(), &times);
        return true;
    }

    inline bool load(const std::string &dataDir, const std::string &hash,
                     int64_t now, int64_t ttlSeconds, std::string &bytes) {
        bytes.clear();
        if (!validHash(hash) || ttlSeconds <= 0) return false;
        std::lock_guard<std::mutex> lock(mutex());
        const std::string target = path(dataDir, hash);
        struct stat st{};
        if (stat(target.c_str(), &st) != 0 || !S_ISREG(st.st_mode)) return false;
        const int64_t last = static_cast<int64_t>(st.st_mtime);
        if (last <= 0 || (now >= last && now - last >= ttlSeconds)) {
            std::remove(target.c_str());
            return false;
        }
        if (st.st_size <= 0 || st.st_size > (64ll << 20)) {
            std::remove(target.c_str());
            return false;
        }
        std::ifstream input(target, std::ios::binary);
        if (!input) return false;
        bytes.resize(static_cast<size_t>(st.st_size));
        if (!input.read(&bytes[0], static_cast<std::streamsize>(bytes.size())) ||
            input.peek() != std::char_traits<char>::eof()) {
            bytes.clear();
            return false;
        }
        const struct utimbuf times {static_cast<time_t>(now), static_cast<time_t>(now)};
        utime(target.c_str(), &times);
        return true;
    }

    inline bool touch(const std::string &dataDir, const std::string &hash, int64_t now) {
        if (!validHash(hash)) return false;
        std::lock_guard<std::mutex> lock(mutex());
        const std::string target = path(dataDir, hash);
        struct stat st{};
        if (stat(target.c_str(), &st) != 0 || !S_ISREG(st.st_mode)) return false;
        const struct utimbuf times {static_cast<time_t>(now), static_cast<time_t>(now)};
        return utime(target.c_str(), &times) == 0;
    }

    inline int cleanup(const std::string &dataDir, int64_t now, int64_t ttlSeconds) {
        if (ttlSeconds <= 0) return 0;
        std::lock_guard<std::mutex> lock(mutex());
        DIR *dir = opendir(directory(dataDir).c_str());
        if (dir == nullptr) return 0;
        int removed = 0;
        while (dirent *entry = readdir(dir)) {
            const std::string name = entry->d_name;
            if ((name.size() != 47 && name.size() != 71) ||
                name.compare(name.size() - 7, 7, ".resume") != 0 ||
                !validHash(name.substr(0, name.size() - 7))) continue;
            const std::string target = directory(dataDir) + "/" + name;
            struct stat st{};
            if (stat(target.c_str(), &st) != 0 || !S_ISREG(st.st_mode)) continue;
            const int64_t last = static_cast<int64_t>(st.st_mtime);
            if (last > 0 && now >= last && now - last >= ttlSeconds &&
                std::remove(target.c_str()) == 0) ++removed;
        }
        closedir(dir);
        return removed;
    }
} // namespace p2p::PreviewDiskCache
