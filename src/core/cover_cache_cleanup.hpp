#pragma once

#include <algorithm>
#include <cstdio>
#include <cstdint>
#include <fstream>
#include <iterator>
#include <string>
#include <sys/stat.h>

#include "cover_policy.hpp"
#include "../../third_party/nlohmann/json.hpp"

namespace p2p::CoverCacheCleanup {

    using json = nlohmann::json;

    inline int64_t timestamp(const json &metadata, const char *key) {
        const auto it = metadata.find(key);
        if (it == metadata.end() || !it->is_number_integer()) return 0;
        if (it->is_number_unsigned() &&
            it->get<uint64_t>() > static_cast<uint64_t>(INT64_MAX)) return 0;
        const int64_t value = it->get<int64_t>();
        return value > 0 ? value : 0;
    }

    inline int64_t lastAccess(const std::string &base) {
        int64_t last = 0;
        for (const char *suffix : {".json", ".none"}) {
            std::ifstream file(base + suffix, std::ios::binary);
            if (!file) continue;
            const std::string text((std::istreambuf_iterator<char>(file)),
                                   std::istreambuf_iterator<char>());
            const json metadata = json::parse(text, nullptr, false);
            if (!metadata.is_object()) continue;
            int64_t candidate = timestamp(metadata, "last_use");
            if (candidate <= 0) candidate = timestamp(metadata, "at");
            last = std::max(last, candidate);
        }
        if (last > 0) return last;

        struct stat st{};
        for (const char *suffix : {".img", ".img.tmp", ".none", ".none.tmp",
                                   ".json", ".json.tmp", ".probe.jpg", ".probe.json",
                                   ".probe.jpg.tmp", ".probe.json.tmp"}) {
            if (stat((base + suffix).c_str(), &st) == 0)
                last = std::max(last, static_cast<int64_t>(st.st_mtime));
        }
        return last;
    }

    // Caller serializes this with coverStore/coverRead and with the file probe mutex.
    // Returns the number of files removed. Legacy metadata with "at" and mtime-only
    // entries are intentionally supported so upgrades do not retain stale files forever.
    inline int removeIfExpired(const std::string &base, int64_t now, int64_t ttl) {
        const int64_t last = lastAccess(base);
        if (!CoverPolicy::expired(now, last, ttl)) return 0;
        int removed = 0;
        for (const char *suffix : {".probe.jpg.tmp", ".probe.json.tmp", ".img.tmp", ".json.tmp",
                                   ".none.tmp", ".probe.jpg", ".probe.json", ".img", ".json", ".none"}) {
            if (std::remove((base + suffix).c_str()) == 0) ++removed;
        }
        return removed;
    }

} // namespace p2p::CoverCacheCleanup
