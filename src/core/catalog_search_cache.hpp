#pragma once

// Disk-only cache for catalog search results. The complete canonical query key is
// stored alongside each result so even a filename-hash collision becomes a miss.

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

#include "../../third_party/nlohmann/json.hpp"

namespace p2p::CatalogSearchCache {
    using json = nlohmann::json;

    inline std::mutex &mutex() {
        static std::mutex value;
        return value;
    }

    inline std::string filename(const std::string &key) {
        uint64_t hash = 1469598103934665603ULL;
        for (unsigned char ch : key) {
            hash ^= ch;
            hash *= 1099511628211ULL;
        }
        static const char digits[] = "0123456789abcdef";
        std::string name(16, '0');
        for (int i = 15; i >= 0; --i) {
            name[static_cast<size_t>(i)] = digits[hash & 15];
            hash >>= 4;
        }
        return name + ".json";
    }

    inline bool ensureDirectory(const std::string &directory) {
        if (mkdir(directory.c_str(), 0700) == 0 || errno == EEXIST) {
            struct stat st{};
            return stat(directory.c_str(), &st) == 0 && S_ISDIR(st.st_mode);
        }
        return false;
    }

    inline bool readLimited(const std::string &path, std::string &text) {
        text.clear();
        std::ifstream input(path, std::ios::binary);
        if (!input) return false;
        input.seekg(0, std::ios::end);
        const std::streamoff size = input.tellg();
        if (size <= 0 || size > (16ll << 20)) return false;
        input.seekg(0, std::ios::beg);
        text.resize(static_cast<size_t>(size));
        if (!input.read(&text[0], size)) { text.clear(); return false; }
        return input.peek() == std::char_traits<char>::eof();
    }

    inline bool load(const std::string &directory, const std::string &key,
                     int64_t now, int64_t ttlSeconds, json &results) {
        if (ttlSeconds <= 0) return false;
        std::lock_guard<std::mutex> lock(mutex());
        const std::string path = directory + "/" + filename(key);
        std::string text;
        if (!readLimited(path, text)) return false;
        const json entry = json::parse(text, nullptr, false);
        if (!entry.is_object() || entry.value("key", std::string()) != key ||
            !entry.value("results", json()).is_array()) return false;
        struct stat st{};
        if (stat(path.c_str(), &st) != 0) return false;
        const int64_t last = static_cast<int64_t>(st.st_mtime);
        if (last <= 0 || (now >= last && now - last >= ttlSeconds)) {
            std::remove(path.c_str());
            return false;
        }
        results = entry["results"];
        const struct utimbuf times {static_cast<time_t>(now), static_cast<time_t>(now)};
        utime(path.c_str(), &times);
        return true;
    }

    inline bool store(const std::string &directory, const std::string &key,
                      int64_t now, const json &results) {
        if (!results.is_array()) return false;
        std::lock_guard<std::mutex> lock(mutex());
        if (!ensureDirectory(directory)) return false;
        const std::string path = directory + "/" + filename(key);
        const std::string temporary = path + ".tmp";
        const std::string text = json{{"key", key}, {"results", results}}.dump();
        if (text.size() > (16u << 20)) return false;
        std::ofstream output(temporary, std::ios::binary | std::ios::trunc);
        if (!output) return false;
        output.write(text.data(), static_cast<std::streamsize>(text.size()));
        output.close();
        if (!output) { std::remove(temporary.c_str()); return false; }
        if (std::rename(temporary.c_str(), path.c_str()) != 0) {
            std::remove(temporary.c_str());
            return false;
        }
        const struct utimbuf times {static_cast<time_t>(now), static_cast<time_t>(now)};
        utime(path.c_str(), &times);
        return true;
    }

    inline int cleanup(const std::string &directory, int64_t now, int64_t ttlSeconds) {
        if (ttlSeconds <= 0) return 0;
        std::lock_guard<std::mutex> lock(mutex());
        DIR *dir = opendir(directory.c_str());
        if (dir == nullptr) return 0;
        int removed = 0;
        while (dirent *entry = readdir(dir)) {
            const std::string name = entry->d_name;
            if (name.size() != 21 || name.compare(16, 5, ".json") != 0 ||
                !std::all_of(name.begin(), name.begin() + 16, [](unsigned char ch) {
                    return (ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f');
                })) continue;
            const std::string path = directory + "/" + name;
            struct stat st{};
            if (stat(path.c_str(), &st) != 0) continue;
            const int64_t last = static_cast<int64_t>(st.st_mtime);
            if (last > 0 && now >= last && now - last >= ttlSeconds &&
                std::remove(path.c_str()) == 0) ++removed;
        }
        closedir(dir);
        return removed;
    }
} // namespace p2p::CatalogSearchCache
