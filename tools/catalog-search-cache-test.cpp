#include "catalog_search_cache.hpp"

#include <cassert>
#include <cstdlib>
#include <iostream>
#include <string>
#include <unistd.h>

int main() {
    char directory[] = "/tmp/p2play-catalog-search-cache-XXXXXX";
    char *created = mkdtemp(directory);
    assert(created != nullptr);
    const std::string root(created);
    constexpr int64_t day = 24 * 60 * 60;
    const std::string key = R"({"query":"example","tag":"","lists":[],"revision":42})";
    const p2p::CatalogSearchCache::json expected = p2p::CatalogSearchCache::json::array({
        {{"hash", "0123456789012345678901234567890123456789"}, {"title", "Example"}}
    });

    assert(p2p::CatalogSearchCache::store(root, key, 1000, expected));
    p2p::CatalogSearchCache::json actual;
    // A hit refreshes the disk mtime, so the seven-day window slides from last access.
    assert(p2p::CatalogSearchCache::load(root, key, 1000 + 6 * day, 7 * day, actual));
    assert(actual == expected);
    assert(!p2p::CatalogSearchCache::load(root, key + "-different", 1000 + 6 * day, 7 * day, actual));
    assert(p2p::CatalogSearchCache::cleanup(root, 1000 + 12 * day, 7 * day) == 0);
    assert(p2p::CatalogSearchCache::load(root, key, 1000 + 12 * day, 7 * day, actual));
    // No access for a full TTL makes the entry unavailable and removes it.
    assert(!p2p::CatalogSearchCache::load(root, key, 1000 + 20 * day, 7 * day, actual));
    assert(p2p::CatalogSearchCache::cleanup(root, 1000 + 20 * day, 7 * day) == 0);

    const std::string staleKey = key + "-stale";
    assert(p2p::CatalogSearchCache::store(root, staleKey, 2000, expected));
    assert(p2p::CatalogSearchCache::cleanup(root, 2000 + 8 * day, 7 * day) == 1);

    assert(rmdir(root.c_str()) == 0);
    std::cout << "PASS catalog search disk cache: key isolation, sliding idle TTL and cleanup\n";
}
