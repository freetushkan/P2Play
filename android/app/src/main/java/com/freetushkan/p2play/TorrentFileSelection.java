package com.freetushkan.p2play;

/** Selects the largest file while preserving the native torrent index returned by P2Play. */
final class TorrentFileSelection {
    private TorrentFileSelection() {}

    static int largestFileIndex(long[] lengths, int[] indexes) {
        if (lengths == null || indexes == null || lengths.length != indexes.length) {
            throw new IllegalArgumentException("file lengths and indexes must have equal sizes");
        }
        int selected = -1;
        long selectedLength = -1;
        for (int i = 0; i < indexes.length; i++) {
            if (indexes[i] < 0 || lengths[i] < 0) continue;
            if (selected < 0 || lengths[i] > selectedLength) {
                selected = indexes[i];
                selectedLength = lengths[i];
            }
        }
        return selected;
    }
}
