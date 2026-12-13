#pragma once

// The P2Play core: libtorrent session, library, streaming, native REST API and users.
// Torrents are downloaded only around what is read (the readers' windows), as in
// P2Play; with the RAM storage nothing else is kept.

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <deque>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <set>
#include <string>
#include <thread>
#include <vector>

#include <libtorrent/session.hpp>
#include <libtorrent/torrent_handle.hpp>
#include <libtorrent/torrent_info.hpp>
#include <libtorrent/alert.hpp>

#include "../../third_party/nlohmann/json.hpp"
#include "auth.hpp"
#include "cover_policy.hpp"
#include "http.hpp"
#include "mesh_incoming_queue.hpp"
#include "mesh.hpp"
#include "ram_cache.hpp"
#include "store.hpp"

namespace p2p {

    struct CoreConfig {
        std::string dataDir;
        std::string logPath;      // embedded host's active log; standalone uses <dataDir>/p2play.log
        uint16_t httpPort = 8660;   // P2Play's default HTTP port
        bool httpLoopbackOnly = false; // embedded hosts can keep the Web UI/API on localhost
        std::string httpPrefix;     // optional URL path prefix, e.g. /media/p2play
        bool console = false;       // fewer connections, UPnP/NAT-PMP disabled, IPv4 by default
        std::string platform;       // shown by /echo
        std::string ownerPassword;
        std::function<void(const std::string &)> log;
        std::function<int(const std::string &, const std::string &, size_t, std::string &, std::string &, std::string &, std::string &)> httpGet;
        std::string ownerToken;      // embedded host: stable API identity of the owner
        bool embeddedHost = false;  // set by the C API used by embedded hosts
    };

    // P2Play's settings (BTSets) the core uses; the others are kept and given back
    struct Settings {
        int64_t cacheSize = 128LL * 1024 * 1024;
        int cacheTtlDays = 7;           // idle TTL for disk-backed metadata and catalog search caches
        int readAhead = 95;          // % of the cache for the readers' windows (at most half of it)
        int preloadCache = 50;       // % of the cache preloaded
        bool useDisk = false;        // whole pieces on disk (restart)
        std::string savePath;        // with useDisk; empty: <data>/downloads
        int disconnectTimeout = 30;  // s without a reader before a torrent is closed
        int connectionsLimit = 25;
        int downloadRateLimit = 0;   // KB/s, 0: none
        int uploadRateLimit = 610; // KiB/s; approximately 5 Mbit/s
        bool disableUpload = false;
        bool disableTcp = false;
        bool disableUtp = false;
        bool disableDht = false;
        bool disablePex = false;
        bool enableIpv6 = true;       // peer and DHT IPv6 listener; console default is off
        bool enableLsd = true;
        bool enableLsdIpv6 = false;  // independent IPv6 multicast discovery switch
        bool forceEncrypt = false;
        bool allowPrivateDhtNodes = false;
        bool disableMeshDirectory = false; // startup-only: do not join the public MediaMesh rendezvous swarm
        bool disableUpnp = false;
        int listenPort = 0;          // BitTorrent, 0: any (restart)
        std::string dhtBootstrap;    // public Mainline DHT bootstrap nodes; private nodes require explicit opt-in
        bool catalogOnly = false;    // P2PCatalogOnly: lists and search, no streamer (restart)
        // a bounded cache on disk for the torrents whose pieces are kept whole; exclusive with
        // UseDisk, which is the old unlimited mode. Chosen when a torrent is activated.
        bool diskCacheEnabled = false;
        int64_t diskCacheSize = 8LL << 30;
        // A torrent added without a poster gets an in-torrent image, then embedded art from
        // the largest video and audio files. A frame from the largest video is the last fallback.
        // Off: only posters given by the client.
        bool coverFiles = true;
        bool coverEmbedded = true;
        bool coverProbe = true;
        CoverPolicy::Mode coverMode = CoverPolicy::Mode::Library;
    };

    class Core {
    public:
        explicit Core(CoreConfig config);
        ~Core();

        Core(const Core &) = delete;
        Core &operator=(const Core &) = delete;

        bool start();

        void stop();

        // Begin a graceful drain: close the listener, keep existing requests alive.
        void stopAccepting();

        uint16_t httpPort() const { return m_http.port(); }

        // streams being served (the host keeps the device awake meanwhile)
        int activeStreams();

        // accepted HTTP requests which are still using this core
        int activeRequests() const;

        // a client asked the server to stop (legacy compatibility /shutdown); the host decides
        bool shutdownRequested() const { return m_shutdownRequested; }

        // a catalog node: the lists and the search only, no streamer
        bool catalogOnly() const { return m_settings.catalogOnly; }

        static const char *version();       // legacy compatibility version when enabled, native P2Play identity otherwise
        static const char *productVersion(); // native P2Play version, sourced from CMake

        // /echo: the version and the platform
        std::string echo() const;

        void log(const char *fmt, ...) __attribute__((format(printf, 2, 3)));

    private:
        struct Torrent;
        using TorrentPtr = std::shared_ptr<Torrent>;

        // Scoped, server-owned reference to a non-library torrent activation.
        // Destroying the lease releases it; callers never issue a DELETE request.
        class TemporaryLease {
        public:
            TemporaryLease() = default;
            TemporaryLease(Core *core, TorrentPtr torrent);
            TemporaryLease(const TemporaryLease &) = delete;
            TemporaryLease &operator=(const TemporaryLease &) = delete;
            TemporaryLease(TemporaryLease &&other) noexcept;
            TemporaryLease &operator=(TemporaryLease &&other) noexcept;
            ~TemporaryLease();
            TorrentPtr get() const { return m_torrent; }
            explicit operator bool() const { return static_cast<bool>(m_torrent); }
        private:
            void reset();
            Core *m_core = nullptr;
            TorrentPtr m_torrent;
        };

        // api_auth.cpp: every request, who sends it
        void handle(const HttpRequest &req, HttpResponse &res);
        void route(const HttpRequest &req, HttpResponse &res);

        // api_p2play.cpp: P2Play's versioned native API (independent of legacy compatibility).
        bool routeP2PlayV1(const HttpRequest &req, HttpResponse &res, const User &user,
                            const std::vector<std::string> &parts);

        // mesh_net.cpp: list versions as torrents, their pointers in the DHT (stage 3)
        struct MeshNet {
            lt::torrent_handle seeding;      // the current version's torrent
            lt::sha256_hash versionIh;
            bool pendingGet = false;         // deferred DHT lookup from discovery callback
            bool requested = false;          // ask directory peers as well as the DHT
            bool discoveryOnly = false;      // lookup a signed name without fetching a version torrent
            int64_t pointerSeq = -1;          // signed high-water mark, including in-flight versions
            std::string pointer;             // verified BEP 44 envelope, ready to relay
            bool wanted = false;             // subscribed directly or through a meta-list
            bool directWanted = false;       // explicit user subscription, survives meta edits
            std::set<std::string> metaParents; // signed meta-lists which reference this list
            std::vector<std::string> peers;  // explicit subscription hints: ip:port
            std::map<int64_t, std::vector<std::string>> holderPeers; // directory HAVE endpoints by signed version
            bool importing = false;          // finished version queued on the joined worker
            lt::torrent_handle fetching;
            lt::sha256_hash fetchIh;
            int64_t fetchSeq = -1;
            std::string fetchPointer, fetchDir;
            bool accepted = false;
            bool prioritiesSet = false;
            std::set<std::string> installed, mediaWanted, reservedMedia;
            bool recordsReady = false;
            std::chrono::steady_clock::time_point transferStarted, nextRetry, nextPeerDiagnostic;
            std::map<std::string, std::chrono::steady_clock::time_point> mediaDeadlines;
            std::string netError;
        };
        std::shared_ptr<lt::torrent_info> meshTorrent(const std::string &pk, std::string &error);
        void meshSeed(const std::string &pk, std::shared_ptr<lt::torrent_info> ti);
        void meshPut(const std::string &pk);
        void meshGet(const std::string &pk);
        void meshReceivePointer(const std::string &raw, const std::string &peer);
        void meshWork();
        void meshDetach(const std::string &pk);
        void meshRefresh(const std::string &pk);
        bool meshMediaRequest(const std::string &pk, const std::string &ih, const std::string &kind);
        void meshForget(const std::string &pk);
        std::string meshSubscribe(const std::string &pk, const std::vector<std::string> &peers,
                                  const std::string &metaParent = "");
        void meshSyncMetaSubscriptions();
        void meshFetch(const std::string &pk, const lt::sha256_hash &ih, int64_t seq, const std::string &pointer);
        bool meshAlert(lt::alert *a);
        void meshTick(bool start);
        void meshReleased(const std::string &pk);
        nlohmann::json meshState(const std::string &pk);
        void meshDirectory();
        nlohmann::json meshDirectoryJson();
    public:
        // mesh_ext.cpp's hooks
        lt::info_hash_t meshDirectoryHash();
        std::vector<std::pair<std::string, int64_t>> meshHeld();
        std::vector<std::pair<std::string, int64_t>> meshKnown();
        void meshDiscovered(const std::string &peer, const std::string &endpoint,
                            const std::vector<std::pair<std::string, int64_t>> &lists);
        void meshKnownDiscovered(const std::string &peer, const std::vector<std::pair<std::string, int64_t>> &lists);
        std::vector<std::pair<std::string, int64_t>> meshRequests();
        bool meshPeerItem(const std::string &key, std::string &raw);
        void meshPeerReceived(const std::string &raw, const std::string &peer = "", const std::string &source = "");
    private:
        struct Discovered {
            int64_t seq = 0;                    // maximum untrusted advertised sequence
            std::set<std::string> holders;       // peers advertising an actual local copy in HAVE
            std::set<std::string> knowers;       // peers advertising knowledge in KNOWN
            std::string name;                    // cached only from a verified BEP 44 pointer
            int64_t nameSeq = -1;
        };

        // api_catalog.cpp: the lists, the catalog search, publishing (stage 3)
        void routeMesh(const HttpRequest &req, HttpResponse &res, const User &user, const std::vector<std::string> &parts);
        void apiUsers(const HttpRequest &req, HttpResponse &res, const User &user, const std::vector<std::string> &parts);
        nlohmann::json torrentStatus(const TorrentPtr &t, const std::string &user);
        nlohmann::json libraryHistory(const std::string &user, int64_t since);
        // a position: viewed set past the threshold
        void setPosition(const std::string &user, const std::string &hash, int fileIndex, double position,
                         double duration, bool keepViewed);


        // the hex infohash of a magnet, an infohash (hex or base32); empty otherwise
        static std::string hashOfLink(const std::string &link);

        // torrents
        // saveFor: the user whose library takes it (empty: none, the torrent is forgotten
        // once closed unless a library holds it)
        TorrentPtr add(const std::string &link, const std::string &title, const std::string &poster,
                       const std::string &marks, const std::string &data, const std::string &saveFor,
                       std::string &error, bool acquireTemporaryRef = false);
        TemporaryLease addTemporary(const std::string &link, std::string &error);
        void releaseTemporary(const TorrentPtr &torrent);
        void expirePreviewLeases();
        TorrentPtr addMetadata(const std::string &torrentFile, const std::string &title, const std::string &poster,
                               const std::string &marks, const std::string &data, const std::string &saveFor,
                               std::string &error, bool acquireTemporaryRef = false);
        // a torrs:// card into a user's library, not opened (external host's import); false: a bad link
        bool addCard(const std::string &link, const std::string &user);
        // the torrs:// link of a torrent (its card, size and trackers)
        std::string torrsOf(const TorrentPtr &t);
        TorrentPtr find(const std::string &hash);
        std::vector<TorrentPtr> list();
        // the torrents of a user's library; withOpen: and the open ones no library holds
        std::vector<TorrentPtr> listOf(const std::string &user, bool withOpen);
        bool owns(const TorrentPtr &t, const std::string &user);
        void keep(const TorrentPtr &t, const std::string &user);
        // out of a user's library; gone once no library holds it
        void unlink(const TorrentPtr &t, const std::string &user);
        void removeUser(const std::string &user);
        bool activate(const TorrentPtr &t, std::string &error);
        void close(const TorrentPtr &t);
        void remove(const TorrentPtr &t);
        void save(const TorrentPtr &t);
        void renumber(TorrentRecord &r);
        bool waitInfo(const TorrentPtr &t, std::chrono::seconds timeout);
        void onMetadata(const TorrentPtr &t);
        nlohmann::json status(const TorrentPtr &t);
        nlohmann::json filesData(const TorrentPtr &t);

        // covers.cpp: a poster for the torrents added without one, cached on disk by infohash
        // (<data>/covers/<infohash>.img and .json). Never runs on an HTTP or libtorrent thread.
        void coverLoop();
        void coverCleanup();
        void coverInit();
        void coverRequest(const std::string &hash);
        bool metadataRequest(const std::string &hash);
        bool refreshProviderMetadata(const TorrentPtr &torrent, bool force, std::string *error = nullptr);
        // a torrent picture: image file, embedded art from the largest video/audio files, or the final video frame
        bool coverExtract(const TorrentPtr &t, std::string &bytes, std::string &type,
                          std::string &source, std::string &error);
        // the cached cover of a torrent: its bytes, image type and where it came from
        bool coverRead(const std::string &hash, std::string &bytes, std::string &type, std::string &source);
        bool providerMetadataRead(const std::string &hash, nlohmann::json &metadata);
        bool providerMetadataStore(const std::string &hash, const nlohmann::json &metadata, std::string &error);
        void providerMetadataForget(const std::string &hash);
        bool fileMediaRead(const std::string &hash, int fileIndex, nlohmann::json &media,
                           bool *hasCover, std::string *source = nullptr);
        void fileMediaForget(const std::string &hash, int fileIndex);
        bool probeFileMedia(const TorrentPtr &torrent, const FileInfo &file, int fileIndex,
                            nlohmann::json &media, bool *hasCover, std::string &error);
        // validate and persist a user-selected image in the same infohash-owned cover store
#ifdef P2P_FETCH_TEST
        friend bool p2playFetchTest(Core &, const std::string &, size_t, std::string &, std::string &, std::string &);
        friend bool p2playAddTest(Core &, const std::string &, std::string &);
#endif
        bool coverValidate(const std::string &bytes, std::string &type) const;
        // Bounded public HTTP(S) fetch shared by torrent metadata and poster downloads.
        bool fetchUrl(const std::string &url, size_t maxBytes, std::string &bytes,
                      std::string &type, std::string &error);
        bool coverFetchUrl(const std::string &url, std::string &bytes, std::string &type, std::string &error);
        bool coverStore(const std::string &hash, const std::string &bytes, const std::string &source, std::string &error);
        // the same without the bytes: for a listing, one small file read per torrent
        bool coverInfo(const std::string &hash, std::string &source);
        void coverForget(const std::string &hash);
        // a byte range of a file of a torrent, read through the streaming pieces
        bool fileBytes(const TorrentPtr &t, int fileId, int64_t offset, size_t length, std::string &out);

        // streaming
        void stream(const TorrentPtr &t, int index, const HttpRequest &req, HttpResponse &res);
        void preload(const TorrentPtr &t, int index);
        void setWindow(const TorrentPtr &t, int reader, int first, int last);
        std::shared_ptr<const std::vector<char>> readPiece(const TorrentPtr &t, int piece, std::chrono::seconds timeout);
        bool waitPiece(const TorrentPtr &t, int piece, std::chrono::seconds timeout);
        int64_t windowBytes();

        // settings
        void loadSettings();
        void applySettings();
        nlohmann::json settingsJson();
        int64_t diskCacheUsage() const;

        void alertLoop();
        void alertStep();
        void handleAlert(lt::alert *a);
        void idleLoop();
        void idleStep();

        CoreConfig m_config;
        Store m_store;
        Mesh m_mesh;
        std::mutex m_meshMutex;
        // Worker/API disk lifecycle only; never acquired from libtorrent callbacks.
        std::recursive_mutex m_meshLifecycle;
        uint64_t m_meshGeneration = 0;
        struct MeshMediaRequest { std::string pk, path; int64_t seq; };
        struct MeshPeerHint { std::string pk, endpoint; int64_t seq; };
        std::vector<MeshMediaRequest> m_meshMediaQueue;
        std::vector<MeshPeerHint> m_meshPeerHints;
        std::map<lt::torrent_handle, std::string> m_meshRetired;
        std::vector<std::string> m_meshGarbage;
        std::map<std::string, MeshNet> m_meshNet;
        MeshIncomingQueue m_meshIncoming; // bounded network -> idle worker queue
        lt::error_code m_meshError;
        lt::torrent_handle m_directory;
        std::mutex m_directoryMutex;
        lt::info_hash_t m_directoryHash;
        std::map<std::string, Discovered> m_discovered;
        std::chrono::steady_clock::time_point m_meshLast, m_meshWantedLast;
        Auth m_auth;
        Settings m_settings;
        std::unique_ptr<RamCache> m_cache;   // null with useDisk
        // read by the hybrid disk storage: are the streaming torrents kept on disk?
        std::shared_ptr<std::atomic<bool>> m_diskTorrents = std::make_shared<std::atomic<bool>>(false);
        std::string m_sessionDhtBootstrap; // resolved once before session startup, through SOCKS when enabled
        bool m_activeForceEncrypt = false;
        bool m_activeAllowPrivateDhtNodes = false;
        bool m_activeDisablePex = false;
        bool m_dhtBootstrapAdded = false;
        std::unique_ptr<lt::session> m_session;
        std::chrono::steady_clock::time_point m_nextDhtDiagnostics;
        HttpServer m_http;

        std::mutex m_mutex;                  // m_torrents and the Torrent fields
        std::condition_variable m_changed;   // metadata, pieces read
        std::map<std::string, TorrentPtr> m_torrents;
        uint64_t m_resumeWrites = 0;         // save_resume_data answers

        std::mutex m_readsMutex;             // disk storage: read_piece results
        std::map<std::pair<std::string, int>, std::shared_ptr<const std::vector<char>>> m_reads;
        std::set<std::pair<std::string, int>> m_readsFailed;

        std::atomic<bool> m_stopping{false};
        std::atomic<bool> m_shutdownRequested{false};
        std::chrono::steady_clock::time_point m_started;
        std::atomic<int> m_nextReader{1};
        std::thread m_alertThread;
        std::thread m_idleThread;

        // covers.cpp: the jobs (the hashes), one at a time; the core's own ffmpeg reads a
        // stream over loopback with this per-run random token
        std::thread m_coverThread;
        std::mutex m_coverMutex;
        std::condition_variable m_coverChanged;
        std::deque<std::string> m_coverQueue;
        std::set<std::string> m_coverQueued;
        std::set<std::string> m_metadataForced;
        std::set<std::string> m_metadataRunning;
        std::string m_internalToken;
        std::mutex m_logMutex;
    };

}
