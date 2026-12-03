#include "preview_disk_cache.hpp"

#include <cassert>
#include <cstdlib>
#include <iostream>
#include <string>
#include <unistd.h>

int main() {
    char directory[] = "/tmp/p2play-preview-disk-cache-XXXXXX";
    char *created = mkdtemp(directory);
    assert(created != nullptr);
    const std::string root(created);
    constexpr int64_t day = 24 * 60 * 60;
    const std::string firstHash = "0123456789012345678901234567890123456789";
    const std::string secondHash = "abcdefabcdefabcdefabcdefabcdefabcdefabcd";
    const std::string metadata = "serialized libtorrent info metadata";

    assert(p2p::PreviewDiskCache::store(root, firstHash, 1000, metadata));
    std::string loaded;
    assert(p2p::PreviewDiskCache::load(root, firstHash, 1000 + 6 * day, 7 * day, loaded));
    assert(loaded == metadata);
    // Last access moved to day six; untouched metadata is expired after day thirteen.
    assert(p2p::PreviewDiskCache::load(root, firstHash, 1000 + 12 * day, 7 * day, loaded));
    assert(!p2p::PreviewDiskCache::load(root, firstHash, 1000 + 20 * day, 7 * day, loaded));

    assert(p2p::PreviewDiskCache::store(root, firstHash, 2000, metadata));
    assert(p2p::PreviewDiskCache::store(root, secondHash, 2000, metadata));
    assert(p2p::PreviewDiskCache::touch(root, firstHash, 2000 + 6 * day));
    assert(!p2p::PreviewDiskCache::touch(root, "bad-hash", 2000 + 6 * day));
    // Cleanup removes only the untouched second entry; the first was touched two days ago.
    assert(p2p::PreviewDiskCache::cleanup(root, 2000 + 8 * day, 7 * day) == 1);
    assert(p2p::PreviewDiskCache::load(root, firstHash, 2000 + 8 * day, 7 * day, loaded));
    assert(!p2p::PreviewDiskCache::load(root, secondHash, 2000 + 8 * day, 7 * day, loaded));
    // The first entry expires seven idle days after that final read.
    assert(p2p::PreviewDiskCache::cleanup(root, 2000 + 16 * day, 7 * day) == 1);
    assert(!p2p::PreviewDiskCache::load(root, firstHash, 2000 + 16 * day, 7 * day, loaded));

    assert(rmdir((root + "/preview-cache").c_str()) == 0);
    assert(rmdir(root.c_str()) == 0);
    std::cout << "PASS preview disk metadata cache: hash isolation, sliding idle TTL and cleanup\n";
}
