#include "cover_cache_cleanup.hpp"

#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <string>
#include <sys/stat.h>
#include <unistd.h>
#include <utime.h>

namespace {
    void writeFile(const std::string &path, const std::string &contents) {
        std::ofstream file(path, std::ios::binary);
        assert(file.good());
        file << contents;
        file.close();
        assert(file.good());
    }

    bool exists(const std::string &path) {
        struct stat st{};
        return stat(path.c_str(), &st) == 0;
    }

    void setMtime(const std::string &path, time_t value) {
        struct utimbuf times{};
        times.actime = value;
        times.modtime = value;
        assert(utime(path.c_str(), &times) == 0);
    }
}

int main() {
    char directory[] = "/tmp/p2play-cover-cleanup-XXXXXX";
    char *created = mkdtemp(directory);
    assert(created != nullptr);
    const std::string root(created);
    constexpr int64_t now = 2'000'000'000;
    constexpr int64_t ttl = 30 * 24 * 60 * 60;

    // Current metadata protects an entry even when its files have old mtimes.
    const std::string active = root + "/active";
    writeFile(active + ".json", R"({"last_use":1999000000,"at":100})");
    writeFile(active + ".img", "poster");
    setMtime(active + ".img", 100);
    assert(p2p::CoverCacheCleanup::lastAccess(active) == 1999000000);
    assert(p2p::CoverCacheCleanup::removeIfExpired(active, now, ttl) == 0);
    assert(exists(active + ".img") && exists(active + ".json"));

    // Legacy metadata only had "at"; cleanup must still age it out and delete
    // both the image and all temporary/probe sidecars.
    const std::string legacy = root + "/legacy";
    writeFile(legacy + ".json", R"({"at":100})");
    writeFile(legacy + ".img", "poster");
    writeFile(legacy + ".img.tmp", "partial");
    writeFile(legacy + ".probe.jpg", "scratch");
    writeFile(legacy + ".probe.json.tmp", "scratch");
    // All parts of this legacy entry are old on disk as well as in metadata.
    // lastAccess() now uses file mtimes to implement sliding idle TTL on hits.
    for (const char *suffix : {".json", ".img", ".img.tmp", ".probe.jpg", ".probe.json.tmp"})
        setMtime(legacy + suffix, 100);
    assert(p2p::CoverCacheCleanup::lastAccess(legacy) == 100);
    assert(p2p::CoverCacheCleanup::removeIfExpired(legacy, now, ttl) == 5);
    assert(!exists(legacy + ".json") && !exists(legacy + ".img") &&
           !exists(legacy + ".img.tmp") && !exists(legacy + ".probe.jpg") &&
           !exists(legacy + ".probe.json.tmp"));

    // Entries from older versions without metadata use filesystem mtime.
    const std::string mtimeOnly = root + "/mtime";
    writeFile(mtimeOnly + ".img", "poster");
    setMtime(mtimeOnly + ".img", 100);
    assert(p2p::CoverCacheCleanup::lastAccess(mtimeOnly) == 100);
    assert(p2p::CoverCacheCleanup::removeIfExpired(mtimeOnly, now, ttl) == 1);
    assert(!exists(mtimeOnly + ".img"));

    // Malformed metadata does not prevent the safe mtime fallback.
    const std::string malformed = root + "/malformed";
    writeFile(malformed + ".none", "{not-json");
    writeFile(malformed + ".none.tmp", "partial");
    setMtime(malformed + ".none", 100);
    setMtime(malformed + ".none.tmp", 100);
    assert(p2p::CoverCacheCleanup::lastAccess(malformed) == 100);
    assert(p2p::CoverCacheCleanup::removeIfExpired(malformed, now, ttl) == 2);
    assert(!exists(malformed + ".none") && !exists(malformed + ".none.tmp"));

    // Future timestamps are not considered expired.
    const std::string future = root + "/future";
    writeFile(future + ".none", R"({"last_use":2100000000})");
    writeFile(future + ".img", "poster");
    assert(p2p::CoverCacheCleanup::removeIfExpired(future, now, ttl) == 0);
    assert(exists(future + ".img"));

    for (const char *name : {"active.json", "active.img", "future.none", "future.img"})
        std::remove((root + "/" + name).c_str());
    assert(rmdir(root.c_str()) == 0);
    std::cout << "PASS cover cache expiry: current, legacy, mtime fallback and stale sidecars\n";
}
