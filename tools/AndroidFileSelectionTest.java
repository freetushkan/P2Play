package com.freetushkan.p2play;

/** Host-JVM regression test for Android's choice of the largest native-indexed torrent file. */
public final class AndroidFileSelectionTest {
    private static void equal(int expected, int actual, String message) {
        if (expected != actual) throw new AssertionError(message + ": expected " + expected + ", got " + actual);
    }

    public static void main(String[] args) {
        // File-list order is not torrent-native order; the selected API index must be retained.
        equal(9, TorrentFileSelection.largestFileIndex(
                new long[]{400, 9000, 1200}, new int[]{3, 9, 0}),
                "largest file uses its native index, not its array position");
        equal(0, TorrentFileSelection.largestFileIndex(
                new long[]{0}, new int[]{0}), "zero is a valid native index");
        equal(3, TorrentFileSelection.largestFileIndex(
                new long[]{1024, 1024}, new int[]{3, 7}),
                "equal sizes keep the first file");
        equal(-1, TorrentFileSelection.largestFileIndex(
                new long[]{}, new int[]{}), "empty file list");
        equal(-1, TorrentFileSelection.largestFileIndex(
                new long[]{-1, 200}, new int[]{4, -1}), "invalid file entries are ignored");
        boolean rejected = false;
        try {
            TorrentFileSelection.largestFileIndex(new long[]{1}, new int[]{});
        } catch (IllegalArgumentException expected) {
            rejected = true;
        }
        if (!rejected) throw new AssertionError("mismatched file arrays must be rejected");
        System.out.println("PASS Android chooses the largest file using P2Play's native torrent index");
    }
}
