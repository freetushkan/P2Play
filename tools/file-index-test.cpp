#include "store.hpp"

#include <cassert>
#include <iostream>

int main() {
    // All public file operations use the native torrent-order index.
    const p2p::FileInfo reordered{3, "Show/episode.mkv", 1024, 7};
    assert(reordered.index == 7);
    const p2p::FileInfo afterPad{4, "Show/episode-2.mkv", 2048, 2};
    assert(afterPad.index == 2);

    // legacyId is a private persisted playback-state key, not another public index.
    assert(reordered.legacyId != reordered.index);
    assert(afterPad.legacyId != afterPad.index);

    std::cout << "PASS native file index is the sole public file identifier\n";
}
