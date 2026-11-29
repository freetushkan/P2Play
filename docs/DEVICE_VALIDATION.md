# Physical-device validation — P2Play

These checks are intentionally separate from automated CI. Workflow #498 validates Linux builds, API/UI regressions, MediaMesh integration, live Silo playback and storage sanitizers; it does not measure physical NAND endurance or the behaviour of low-resource target hardware.

## MediaMesh resource profile on a low-resource device

- [ ] Install the exact release build and cold-start a node with a 100,000-record catalogue and one or more unselected lists.
- [ ] Repeat the 50-search profile while recording wall-clock latency, CPU, peak RSS/PSS, temperatures and memory pressure.
- [ ] Compare the device's physical storage counters (not only process IO counters) before and after the search profile; record actual flash writes.
- [ ] Repeat after a cold restart and after the device has been running for at least 30 minutes; note peak and steady-state memory.

## Native torrent streaming cache

- [ ] Stream a real torrent continuously for 30–60 minutes on the target device under normal network conditions; repeat with realistic latency/jitter and a short network interruption.
- [ ] Record time-to-first-byte, sustained throughput, playback interruptions, RAM-cache occupancy and peak RSS.
- [ ] Confirm the stream remains RAM-backed with the configured 128 MiB cache and does not create payload files in the torrent disk cache.
- [ ] Measure physical NAND/flash write counters during and after the stream; confirm that cache activity does not cause unexpected persistent writes.
- [ ] Repeat while another torrent is active and while the device is under memory pressure.

## Active-torrent indicator in the Web-UI

- [ ] Verify the green dot appears before the torrent size only while the native library state is active, and disappears after the session closes.
- [ ] Verify the dot remains small and readable on desktop and narrow mobile browsers, in light and dark themes, without shifting or obscuring the size/files text.
- [ ] Confirm the marker refreshes after a torrent starts/stops while the library auto-refresh is enabled.

## Device result record

| Device / model | OS / firmware | Build SHA | Test date | Result / measurements |
|---|---|---|---|---|
|  |  |  |  |  |
|  |  |  |  |  |
|  |  |  |  |  |

Record actual measurements and attach logs/screenshots per device. Do not mark a hardware item complete from a GitHub Actions runner result.
