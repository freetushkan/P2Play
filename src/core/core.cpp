#include "core.hpp"
#include "torrent_marks.hpp"

#include <algorithm>
#include <array>
#include <cerrno>
#include <cstdarg>
#include <cstdio>
#include <cstring>
#include <cctype>
#include <ctime>
#include <dirent.h>
#include <fcntl.h>
#include <fstream>
#include <utime.h>
#include <sstream>
#include <utility>
#include <vector>

#include <arpa/inet.h>
#include <netdb.h>
#include <netinet/in.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <unistd.h>

#include <libtorrent/add_torrent_params.hpp>
#include <libtorrent/alert_types.hpp>
#include <libtorrent/magnet_uri.hpp>
#include <libtorrent/posix_disk_io.hpp>
#include <libtorrent/read_resume_data.hpp>
#include <libtorrent/session_params.hpp>
#include <libtorrent/session_stats.hpp>
#include <libtorrent/settings_pack.hpp>
#include <libtorrent/torrent_info.hpp>
#include <libtorrent/torrent_status.hpp>
#include <libtorrent/version.hpp>
#include <libtorrent/write_resume_data.hpp>

#include "core_torrent.hpp"
#include "preview_lease_cache.hpp"
#include "preview_disk_cache.hpp"
#include "torrs.hpp"
#include "hybrid_disk.hpp"

namespace p2p {

    using nlohmann::json;
    using Clock = std::chrono::steady_clock;

    namespace {


        size_t requestBodyLimit(const HttpRequest &request, const std::string &httpPrefix,
                                const Auth &auth, const Mesh &mesh) {
            const size_t defaultLimit = HttpServer::kDefaultMaxRequestBodyBytes;
            if (request.method != "POST") return defaultLimit;
            if (request.header("content-type").rfind("application/x-ndjson", 0) != 0) return defaultLimit;

            std::string path = request.path;
            if (!httpPrefix.empty()) {
                if (path.rfind(httpPrefix + "/", 0) != 0) return defaultLimit;
                path.erase(0, httpPrefix.size());
            }

            static const std::string routePrefix = "/api/v1/publish/";
            static const std::string routeSuffix = "/replace";
            if (path.size() != routePrefix.size() + 64 + routeSuffix.size() ||
                path.compare(0, routePrefix.size(), routePrefix) != 0 ||
                path.compare(routePrefix.size() + 64, routeSuffix.size(), routeSuffix) != 0) {
                return defaultLimit;
            }

            const User user = auth.byToken(request);
            if (!user.valid() || user.rank < 50) return defaultLimit;

            const std::string pubkey = path.substr(routePrefix.size(), 64);
            if (!std::all_of(pubkey.begin(), pubkey.end(), [](unsigned char ch) {
                    return (ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f');
                })) {
                return defaultLimit;
            }

            MeshList list;
            if (!mesh.list(pubkey, list) || !list.own || list.meta) return defaultLimit;
            return Mesh::kMaxVersionTextBytes;
        }

        bool normalizeHttpPrefix(std::string &prefix) {
            if (prefix.empty()) return true;
            if (prefix.front() != '/') prefix.insert(prefix.begin(), '/');
            if (prefix.size() > 1 && prefix.back() == '/') prefix.pop_back();
            if (prefix == "/") { prefix.clear(); return true; }
            if (prefix.size() > 1024) return false;
            size_t start = 1;
            while (start <= prefix.size()) {
                const size_t end = prefix.find('/', start);
                const std::string part = prefix.substr(start, end == std::string::npos ? std::string::npos : end - start);
                if (part.empty() || part == "." || part == "..") return false;
                for (unsigned char ch : part) {
                    if (!std::isalnum(ch) && ch != '_' && ch != '-' && ch != '.' && ch != '~') return false;
                }
                if (end == std::string::npos) break;
                start = end + 1;
            }
            return true;
        }

        bool directoryExists(const std::string &path) {
            struct stat st{};
            return ::stat(path.c_str(), &st) == 0 && S_ISDIR(st.st_mode);
        }

        bool makeDirectory(const std::string &path) {
            if (directoryExists(path)) return true;
            return ::mkdir(path.c_str(), 0700) == 0 || directoryExists(path);
        }

        int64_t directoryBytes(const std::string &path) {
            int64_t total = 0;
            DIR *dir = opendir(path.c_str());
            if (!dir) return 0;
            while (dirent *entry = readdir(dir)) {
                const std::string name = entry->d_name;
                if (name == "." || name == "..") continue;
                const std::string child = path + "/" + name;
                struct stat st{};
                if (lstat(child.c_str(), &st) != 0) continue;
                if (S_ISDIR(st.st_mode)) total += directoryBytes(child);
                else if (S_ISREG(st.st_mode)) total += st.st_size;
            }
            closedir(dir);
            return total;
        }

        void removeDirectoryTree(const std::string &path) {
            DIR *dir = opendir(path.c_str());
            if (!dir) { std::remove(path.c_str()); return; }
            while (dirent *entry = readdir(dir)) {
                const std::string name = entry->d_name;
                if (name == "." || name == "..") continue;
                const std::string child = path + "/" + name;
                struct stat st{};
                if (lstat(child.c_str(), &st) != 0) continue;
                if (S_ISDIR(st.st_mode)) removeDirectoryTree(child);
                else std::remove(child.c_str());
            }
            closedir(dir);
            rmdir(path.c_str());
        }

        void trimDiskCache(const std::string &root, int64_t capacity, const std::set<std::string> &protectedHashes) {
            struct Entry { std::string path; int64_t bytes; std::time_t used; };
            std::vector<Entry> entries;
            int64_t total = 0;
            DIR *dir = opendir(root.c_str());
            if (!dir) return;
            while (dirent *entry = readdir(dir)) {
                const std::string hash = entry->d_name;
                if (hash == "." || hash == ".." || protectedHashes.count(hash)) continue;
                if (!((hash.size() == 40 || hash.size() == 64) &&
                      std::all_of(hash.begin(), hash.end(), [](unsigned char c) { return std::isxdigit(c); }))) continue;
                const std::string path = root + "/" + hash;
                struct stat st{};
                if (lstat(path.c_str(), &st) != 0 || !S_ISDIR(st.st_mode)) continue;
                const int64_t bytes = directoryBytes(path);
                entries.push_back({path, bytes, st.st_mtime});
                total += bytes;
            }
            closedir(dir);
            std::sort(entries.begin(), entries.end(), [](const Entry &a, const Entry &b) { return a.used < b.used; });
            for (const Entry &entry : entries) {
                if (total <= capacity) break;
                removeDirectoryTree(entry.path);
                total -= entry.bytes;
            }
        }
        std::string hexOf(const lt::info_hash_t &ih) {
            std::ostringstream o;
            o << (ih.has_v1() ? ih.v1 : ih.get_best());
            return o.str();
        }

        bool isHex40(const std::string &s) {
            return s.size() == 40 && std::all_of(s.begin(), s.end(), [](char c) { return std::isxdigit(static_cast<unsigned char>(c)); });
        }

        bool isBase32(const std::string &s) {
            return s.size() == 32 && std::all_of(s.begin(), s.end(), [](char c) {
                return (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '2' && c <= '7');
            });
        }

        std::string lower(std::string s) {
            std::transform(s.begin(), s.end(), s.begin(), [](unsigned char c) { return std::tolower(c); });
            return s;
        }

        // the digits at the start of s; false if none or too many (Go's strconv.Atoi)
        bool numberPrefix(const std::string &s, int64_t &out) {
            size_t n = 0;
            while (n < s.size() && std::isdigit(static_cast<unsigned char>(s[n]))) {
                n++;
            }
            if (n == 0 || n > 18) {
                return false;
            }
            out = std::stoll(s.substr(0, n));
            return true;
        }

        // P2Play's file order (server/utils CompareStrings): after the common prefix (back
        // to the start of a number it ends in), numbers compare as numbers: "e2" before "e10"
        bool torrentFileLess(const std::string &first, const std::string &second) {
            size_t prefix = 0;
            while (prefix < first.size() && prefix < second.size() && first[prefix] == second[prefix]) {
                prefix++;
            }
            while (prefix > 0 && std::isdigit(static_cast<unsigned char>(first[prefix - 1]))) {
                prefix--;
            }
            const std::string a = first.substr(prefix), b = second.substr(prefix);
            int64_t na = 0, nb = 0;
            const bool ha = numberPrefix(a, na), hb = numberPrefix(b, nb);
            if (ha && hb) {
                return na == nb ? a < b : na < nb;
            }
            if (ha) {
                return true;
            }
            if (hb) {
                return false;
            }
            return a < b;
        }

    }

    // The files as P2Play numbers them. legacy compatibility (anacrolix): every file of the torrent,
    // pad files (BEP 47) too, sorted by path (CompareStrings), ids from 1 in that order. the native API:
    // the index in the torrent's own order. Pad files keep their ids but are not listed.
    static std::vector<FileInfo> orderedTorrentFiles(const lt::torrent_info &ti, int64_t &size,
                                          std::map<int, lt::file_index_t> &index) {
        const lt::file_storage &fs = ti.files();
        std::vector<std::pair<std::string, lt::file_index_t>> sorted;
        size = 0;
        for (lt::file_index_t i : fs.file_range()) {
            std::string path = fs.file_path(i);
            std::replace(path.begin(), path.end(), '\\', '/');
            sorted.emplace_back(path, i);
            if (!fs.pad_file_at(i)) {
                size += fs.file_size(i);
            }
        }
        // stable_sort: the comparison is not a strict order in every case (std::sort may then
        // run past the range)
        std::stable_sort(sorted.begin(), sorted.end(),
                         [](const auto &a, const auto &b) { return torrentFileLess(a.first, b.first); });
        std::vector<FileInfo> files;
        index.clear();
        int id = 0;
        for (const auto &f : sorted) {
            id++;
            if (fs.pad_file_at(f.second)) {
                continue;
            }
            files.push_back({id, f.first, fs.file_size(f.second), static_cast<int>(f.second)});
            index[id] = f.second;
        }
        return files;
    }

    namespace {
        bool readFile(const std::string &path, std::string &out) {
            std::ifstream in(path, std::ios::binary);
            if (!in) {
                return false;
            }
            std::stringstream ss;
            ss << in.rdbuf();
            out = ss.str();
            return true;
        }

        bool fileExists(const std::string &path) {
            struct stat st{};
            return stat(path.c_str(), &st) == 0;
        }

        // Applied before session construction, not after its network thread starts.
        void proxySettings(lt::settings_pack &sp, const PublisherProxy &proxy) {
            if (!proxy.enabled) return;
            sp.set_int(lt::settings_pack::proxy_type, proxy.username.empty()
                       ? lt::settings_pack::socks5 : lt::settings_pack::socks5_pw);
            sp.set_str(lt::settings_pack::proxy_hostname, proxy.host);
            sp.set_int(lt::settings_pack::proxy_port, proxy.port);
            sp.set_str(lt::settings_pack::proxy_username, proxy.username);
            sp.set_str(lt::settings_pack::proxy_password, proxy.password);
            sp.set_bool(lt::settings_pack::proxy_hostnames, true);
            sp.set_bool(lt::settings_pack::proxy_peer_connections, true);
            sp.set_bool(lt::settings_pack::proxy_tracker_connections, true);
            // Do not leak local discovery or port mapping traffic outside the SOCKS tunnel.
            sp.set_bool(lt::settings_pack::enable_lsd, false);
            sp.set_bool(lt::settings_pack::enable_upnp, false);
            sp.set_bool(lt::settings_pack::enable_natpmp, false);
            sp.set_bool(lt::settings_pack::anonymous_mode, true);
            sp.set_bool(lt::settings_pack::socks5_udp_send_local_ep, false);
        }


        // Independently operated bootstrap nodes checked for Mainline DHT replies
        // over IPv4 on 2026-10-27. Retired routers are kept below only as a migration
        // marker for settings files that persisted the former built-in default.
        const char *kDefaultDhtBootstrapNodes =
            "dht.ftorrent.com:51420,dht.libtorrent.org:25401,dht.transmissionbt.com:6881";
        const char *kLegacyDhtBootstrapNodes =
            "router.utorrent.com:6881,router.bittorrent.com:6881,dht.transmissionbt.com:6881,"
            "dht.aelitis.com:6881,dht.libtorrent.org:25401,dht.anacrolix.link:42069,"
            "router.bittorrent.cloud:42069";

        bool waitSocket(int fd, bool writing, int timeoutSeconds = 5) {
            fd_set set;
            FD_ZERO(&set);
            FD_SET(fd, &set);
            timeval timeout{};
            timeout.tv_sec = timeoutSeconds;
            const int result = select(fd + 1, writing ? nullptr : &set,
                                      writing ? &set : nullptr, nullptr, &timeout);
            return result > 0 && FD_ISSET(fd, &set);
        }

        bool sendSocketAll(int fd, const uint8_t *data, size_t size) {
            size_t sent = 0;
            while (sent < size) {
                const ssize_t count = ::send(fd, data + sent, size - sent, 0);
                if (count > 0) {
                    sent += static_cast<size_t>(count);
                    continue;
                }
                if (count < 0 && errno == EINTR) continue;
                if (count < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) && waitSocket(fd, true)) continue;
                return false;
            }
            return true;
        }

        bool receiveSocketAll(int fd, uint8_t *data, size_t size) {
            size_t received = 0;
            while (received < size) {
                const ssize_t count = ::recv(fd, data + received, size - received, 0);
                if (count > 0) {
                    received += static_cast<size_t>(count);
                    continue;
                }
                if (count < 0 && errno == EINTR) continue;
                if (count < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) && waitSocket(fd, false)) continue;
                return false;
            }
            return true;
        }

        int connectSocks5Dns(const PublisherProxy &proxy, std::string &error) {
            in_addr proxyAddress{};
            if (inet_pton(AF_INET, proxy.host.c_str(), &proxyAddress) != 1 ||
                proxy.port < 1 || proxy.port > 65535) {
                error = "SOCKS5 proxy endpoint is invalid";
                return -1;
            }

            const int fd = ::socket(AF_INET, SOCK_STREAM, 0);
            if (fd < 0) {
                error = "cannot create SOCKS5 DNS socket";
                return -1;
            }
            const int oldFlags = fcntl(fd, F_GETFL, 0);
            if (oldFlags < 0 || fcntl(fd, F_SETFL, oldFlags | O_NONBLOCK) < 0) {
                error = "cannot configure SOCKS5 DNS socket";
                ::close(fd);
                return -1;
            }
            sockaddr_in endpoint{};
            endpoint.sin_family = AF_INET;
            endpoint.sin_port = htons(static_cast<uint16_t>(proxy.port));
            endpoint.sin_addr = proxyAddress;
            int connected = ::connect(fd, reinterpret_cast<sockaddr *>(&endpoint), sizeof(endpoint));
            if (connected < 0 && errno != EINPROGRESS) {
                error = "cannot connect to SOCKS5 proxy";
                ::close(fd);
                return -1;
            }
            if (connected < 0) {
                if (!waitSocket(fd, true)) {
                    error = "SOCKS5 proxy connection timed out";
                    ::close(fd);
                    return -1;
                }
                int socketError = 0;
                socklen_t errorLength = sizeof(socketError);
                if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &socketError, &errorLength) != 0 || socketError != 0) {
                    error = "cannot connect to SOCKS5 proxy";
                    ::close(fd);
                    return -1;
                }
            }
            if (fcntl(fd, F_SETFL, oldFlags) < 0) {
                error = "cannot configure SOCKS5 DNS socket";
                ::close(fd);
                return -1;
            }
            timeval timeout{};
            timeout.tv_sec = 5;
            setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
            setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));

            std::vector<uint8_t> greeting = {5, 1, 0};
            if (!proxy.username.empty()) greeting = {5, 2, 0, 2};
            uint8_t methodReply[2]{};
            if (!sendSocketAll(fd, greeting.data(), greeting.size()) ||
                !receiveSocketAll(fd, methodReply, sizeof(methodReply)) ||
                methodReply[0] != 5 || methodReply[1] == 0xff) {
                error = "SOCKS5 proxy rejected the DNS connection";
                ::close(fd);
                return -1;
            }
            if (methodReply[1] == 2) {
                if (proxy.username.empty() || proxy.username.size() > 255 || proxy.password.size() > 255) {
                    error = "SOCKS5 proxy requested unavailable authentication";
                    ::close(fd);
                    return -1;
                }
                std::vector<uint8_t> auth = {1, static_cast<uint8_t>(proxy.username.size())};
                auth.insert(auth.end(), proxy.username.begin(), proxy.username.end());
                auth.push_back(static_cast<uint8_t>(proxy.password.size()));
                auth.insert(auth.end(), proxy.password.begin(), proxy.password.end());
                uint8_t authReply[2]{};
                if (!sendSocketAll(fd, auth.data(), auth.size()) ||
                    !receiveSocketAll(fd, authReply, sizeof(authReply)) ||
                    authReply[0] != 1 || authReply[1] != 0) {
                    error = "SOCKS5 proxy authentication failed";
                    ::close(fd);
                    return -1;
                }
            } else if (methodReply[1] != 0 || !proxy.username.empty()) {
                error = "SOCKS5 proxy selected an unsupported authentication method";
                ::close(fd);
                return -1;
            }

            // Query a numeric public resolver through the proxy. This keeps the
            // resolver itself out of the system DNS path.
            const uint8_t connectRequest[] = {5, 1, 0, 1, 1, 1, 1, 1, 0, 53};
            uint8_t connectReply[4]{};
            if (!sendSocketAll(fd, connectRequest, sizeof(connectRequest)) ||
                !receiveSocketAll(fd, connectReply, sizeof(connectReply)) ||
                connectReply[0] != 5 || connectReply[1] != 0) {
                error = "SOCKS5 proxy could not open the remote DNS connection";
                ::close(fd);
                return -1;
            }
            size_t addressLength = 0;
            if (connectReply[3] == 1) addressLength = 4;
            else if (connectReply[3] == 4) addressLength = 16;
            else if (connectReply[3] == 3) {
                uint8_t domainLength = 0;
                if (!receiveSocketAll(fd, &domainLength, 1)) addressLength = 0;
                else addressLength = domainLength;
            }
            if (addressLength == 0) {
                error = "SOCKS5 proxy returned an invalid remote DNS endpoint";
                ::close(fd);
                return -1;
            }
            std::vector<uint8_t> bindAddress(addressLength + 2);
            if (!receiveSocketAll(fd, bindAddress.data(), bindAddress.size())) {
                error = "SOCKS5 proxy returned a truncated remote DNS endpoint";
                ::close(fd);
                return -1;
            }
            return fd;
        }

        void appendDns16(std::vector<uint8_t> &out, uint16_t value) {
            out.push_back(static_cast<uint8_t>((value >> 8) & 0xff));
            out.push_back(static_cast<uint8_t>(value & 0xff));
        }

        uint16_t readDns16(const std::vector<uint8_t> &data, size_t pos) {
            return static_cast<uint16_t>((static_cast<uint16_t>(data[pos]) << 8) | data[pos + 1]);
        }

        bool appendDnsName(const std::string &hostname, std::vector<uint8_t> &out) {
            if (hostname.empty() || hostname.size() > 253) return false;
            size_t pos = 0;
            while (pos < hostname.size()) {
                const size_t dot = hostname.find('.', pos);
                const size_t end = dot == std::string::npos ? hostname.size() : dot;
                const size_t length = end - pos;
                if (length == 0 || length > 63) return false;
                out.push_back(static_cast<uint8_t>(length));
                out.insert(out.end(), hostname.begin() + static_cast<std::ptrdiff_t>(pos),
                           hostname.begin() + static_cast<std::ptrdiff_t>(end));
                pos = end == hostname.size() ? end : end + 1;
            }
            out.push_back(0);
            return true;
        }

        bool skipDnsName(const std::vector<uint8_t> &data, size_t &pos) {
            while (pos < data.size()) {
                const uint8_t length = data[pos++];
                if ((length & 0xc0) == 0xc0) {
                    if (pos >= data.size()) return false;
                    ++pos;
                    return true;
                }
                if ((length & 0xc0) != 0 || length > data.size() - pos) return false;
                if (length == 0) return true;
                pos += length;
            }
            return false;
        }

        std::vector<std::string> parseDnsAnswers(const std::vector<uint8_t> &message,
                                                 uint16_t id, uint16_t queryType) {
            std::vector<std::string> addresses;
            if (message.size() < 12 || readDns16(message, 0) != id ||
                (message[2] & 0x80) == 0 || (message[3] & 0x0f) != 0) return addresses;
            const uint16_t questions = readDns16(message, 4);
            const uint16_t answers = readDns16(message, 6);
            size_t pos = 12;
            for (uint16_t i = 0; i < questions; ++i) {
                if (!skipDnsName(message, pos) || pos + 4 > message.size()) return {};
                pos += 4;
            }
            for (uint16_t i = 0; i < answers; ++i) {
                if (!skipDnsName(message, pos) || pos + 10 > message.size()) return {};
                const uint16_t type = readDns16(message, pos);
                const uint16_t klass = readDns16(message, pos + 2);
                const uint16_t length = readDns16(message, pos + 8);
                pos += 10;
                if (length > message.size() - pos) return {};
                if (klass == 1 && type == queryType &&
                    ((type == 1 && length == 4) || (type == 28 && length == 16))) {
                    char text[INET6_ADDRSTRLEN]{};
                    const int family = type == 1 ? AF_INET : AF_INET6;
                    if (inet_ntop(family, message.data() + pos, text, sizeof(text))) {
                        addresses.emplace_back(text);
                    }
                }
                pos += length;
            }
            return addresses;
        }

        bool resolveDnsThroughSocks5(const PublisherProxy &proxy, const std::string &hostname,
                                     uint16_t queryType, std::vector<std::string> &addresses) {
            addresses.clear();
            std::string error;
            const int fd = connectSocks5Dns(proxy, error);
            if (fd < 0) return false;

            const uint16_t id = static_cast<uint16_t>(
                (static_cast<uint64_t>(Clock::now().time_since_epoch().count()) ^
                 static_cast<uint64_t>(getpid())) & 0xffffU);
            std::vector<uint8_t> query(12, 0);
            query[0] = static_cast<uint8_t>(id >> 8);
            query[1] = static_cast<uint8_t>(id & 0xff);
            query[2] = 1; // recursion desired
            query[5] = 1; // one question
            const bool validName = appendDnsName(hostname, query);
            if (!validName) {
                ::close(fd);
                return false;
            }
            appendDns16(query, queryType);
            appendDns16(query, 1); // Internet class

            std::vector<uint8_t> framed;
            appendDns16(framed, static_cast<uint16_t>(query.size()));
            framed.insert(framed.end(), query.begin(), query.end());
            uint8_t lengthBytes[2]{};
            if (!sendSocketAll(fd, framed.data(), framed.size()) ||
                !receiveSocketAll(fd, lengthBytes, sizeof(lengthBytes))) {
                ::close(fd);
                return false;
            }
            const size_t responseLength = (static_cast<size_t>(lengthBytes[0]) << 8) | lengthBytes[1];
            if (responseLength < 12 || responseLength > 4096) {
                ::close(fd);
                return false;
            }
            std::vector<uint8_t> response(responseLength);
            if (!receiveSocketAll(fd, response.data(), response.size())) {
                ::close(fd);
                return false;
            }
            ::close(fd);
            addresses = parseDnsAnswers(response, id, queryType);
            return !addresses.empty();
        }

        bool numericDhtNodes(const std::vector<std::pair<std::string, int>> &nodes) {
            for (const auto &node : nodes) {
                lt::error_code ec;
                lt::make_address(node.first, ec);
                if (ec || node.second < 1 || node.second > 65535) return false;
            }
            return true;
        }

        bool resolveDhtNodePairsThroughSocks5(
            const std::vector<std::pair<std::string, int>> &nodes,
            const PublisherProxy &proxy, bool allowIpv6,
            std::vector<std::pair<std::string, int>> &resolved) {
            resolved.clear();
            for (const auto &node : nodes) {
                in_addr v4{};
                in6_addr v6{};
                if (inet_pton(AF_INET, node.first.c_str(), &v4) == 1) {
                    resolved.emplace_back(node.first, node.second);
                    continue;
                }
                if (inet_pton(AF_INET6, node.first.c_str(), &v6) == 1) {
                    if (allowIpv6) resolved.emplace_back(node.first, node.second);
                    continue;
                }
                std::vector<std::string> addresses;
                if (resolveDnsThroughSocks5(proxy, node.first, 1, addresses)) {
                    for (const auto &address : addresses) resolved.emplace_back(address, node.second);
                }
                if (allowIpv6) {
                    addresses.clear();
                    if (resolveDnsThroughSocks5(proxy, node.first, 28, addresses)) {
                        for (const auto &address : addresses) resolved.emplace_back(address, node.second);
                    }
                }
            }
            std::sort(resolved.begin(), resolved.end());
            resolved.erase(std::unique(resolved.begin(), resolved.end()), resolved.end());
            return nodes.empty() || !resolved.empty();
        }

        bool parseDhtNode(const std::string &node, std::string &host, int &port) {
            host.clear();
            port = 0;
            std::string portText;
            if (node.empty()) return false;
            if (node.front() == '[') {
                const size_t bracket = node.find(']');
                if (bracket == std::string::npos || bracket + 1 >= node.size() || node[bracket + 1] != ':') return false;
                host = node.substr(1, bracket - 1);
                portText = node.substr(bracket + 2);
            } else {
                const size_t colon = node.rfind(':');
                if (colon == std::string::npos || node.find(':') != colon) return false;
                host = node.substr(0, colon);
                portText = node.substr(colon + 1);
            }
            if (host.empty() || portText.empty() || portText.size() > 5 ||
                !std::all_of(portText.begin(), portText.end(), [](unsigned char ch) { return ch >= '0' && ch <= '9'; })) return false;
            port = std::atoi(portText.c_str());
            return port >= 1 && port <= 65535;
        }

        std::string dhtNodeText(const std::string &host, int port) {
            return host.find(':') == std::string::npos
                ? host + ":" + std::to_string(port)
                : "[" + host + "]:" + std::to_string(port);
        }

        bool resolveDhtBootstrapNodes(const std::string &nodes, const PublisherProxy &proxy,
                                      bool allowIpv6, std::string &resolved) {
            resolved.clear();
            if (!proxy.enabled) {
                resolved = nodes;
                return true;
            }
            std::vector<std::string> output;
            size_t pos = 0;
            while (pos < nodes.size()) {
                const size_t end = nodes.find(',', pos);
                const std::string node = nodes.substr(pos, end == std::string::npos ? end : end - pos);
                std::string host;
                int port = 0;
                if (!parseDhtNode(node, host, port)) {
                    return false;
                }
                in_addr v4{};
                in6_addr v6{};
                if (inet_pton(AF_INET, host.c_str(), &v4) == 1) {
                    output.push_back(dhtNodeText(host, port));
                } else if (inet_pton(AF_INET6, host.c_str(), &v6) == 1) {
                    if (allowIpv6) output.push_back(dhtNodeText(host, port));
                } else {
                    std::vector<std::string> addresses;
                    if (resolveDnsThroughSocks5(proxy, host, 1, addresses)) {
                        for (const auto &address : addresses) output.push_back(dhtNodeText(address, port));
                    }
                    if (allowIpv6) {
                        addresses.clear();
                        if (resolveDnsThroughSocks5(proxy, host, 28, addresses)) {
                            for (const auto &address : addresses) output.push_back(dhtNodeText(address, port));
                        }
                    }
                }
                pos = end == std::string::npos ? nodes.size() : end + 1;
            }
            std::sort(output.begin(), output.end());
            output.erase(std::unique(output.begin(), output.end()), output.end());
            if (output.empty()) return false;
            for (const auto &node : output) {
                if (!resolved.empty()) resolved += ",";
                resolved += node;
            }
            return true;
        }

        // libtorrent resolves torrent-info nodes locally. Resolve magnet/bootstrap
        // hostnames through SOCKS and reject metadata nodes that cannot be rewritten.
        // Non-compact HTTP tracker peer hostnames also bypass proxy_hostnames, so
        // strict proxy mode retains only UDP trackers (whose hostnames travel in SOCKS UDP).
        bool proxyTorrent(lt::add_torrent_params &atp, const PublisherProxy &proxy,
                          bool allowIpv6, std::string &error) {
            std::vector<std::pair<std::string, int>> resolvedNodes;
            if (!resolveDhtNodePairsThroughSocks5(atp.dht_nodes, proxy, allowIpv6, resolvedNodes)) {
                error = "torrent DHT bootstrap hostnames could not be resolved through SOCKS5";
                return false;
            }
            atp.dht_nodes = std::move(resolvedNodes);
            if (atp.ti && !numericDhtNodes(atp.ti->nodes())) {
                error = "torrent metadata contains hostname DHT nodes that this libtorrent version cannot proxy-resolve safely";
                return false;
            }
            std::vector<std::string> trackers;
            for (const auto &tr : atp.trackers) {
                if (tr.rfind("udp://", 0) == 0) trackers.push_back(tr);
            }
            if (atp.ti) {
                for (const auto &tr : atp.ti->trackers()) {
                    if (tr.url.rfind("udp://", 0) == 0 &&
                        std::find(trackers.begin(), trackers.end(), tr.url) == trackers.end()) {
                        trackers.push_back(tr.url);
                    }
                }
            }
            atp.trackers = std::move(trackers);
            atp.tracker_tiers.assign(atp.trackers.size(), 0);
            atp.flags |= lt::torrent_flags::override_trackers;
            return true;
        }


    }

    const char *Core::version() {
return "P2Play/" P2P_NATIVE_VERSION;
    }

    const char *Core::productVersion() {
        return P2P_NATIVE_VERSION;
    }

    std::string Core::hashOfLink(const std::string &link) {
        Torrs th;
        if (link.rfind("torrs://", 0) == 0) {
            return torrsUnpack(link, th) ? th.hash : std::string();
        }
        if (isHex40(link)) {
            return lower(link);
        }
        std::string magnet = isBase32(link) ? "magnet:?xt=urn:btih:" + link : link;
        if (magnet.rfind("magnet:", 0) != 0) {
            return "";
        }
        lt::error_code ec;
        lt::add_torrent_params atp = lt::parse_magnet_uri(magnet, ec);
        return ec ? std::string() : hexOf(atp.info_hashes);
    }

    int Core::activeStreams() {
        std::lock_guard<std::mutex> lock(m_mutex);
        int n = 0;
        for (const auto &t : m_torrents) {
            n += t.second->readers + (t.second->preloading ? 1 : 0);
        }
        return n;
    }

    int Core::activeRequests() const {
        return m_http.activeConnections();
    }

    void Core::stopAccepting() {
        m_http.stopAccepting();
    }

    std::string Core::echo() const {
        return m_config.platform.empty() ? std::string(version()) : std::string(version()) + " " + m_config.platform;
    }

    Core::Core(CoreConfig config) : m_config(std::move(config)), m_store(m_config.dataDir) {}

    Core::~Core() {
        stop();
    }

    void Core::log(const char *fmt, ...) {
        char line[2048];
        va_list args;
        va_start(args, fmt);
        vsnprintf(line, sizeof(line), fmt, args);
        va_end(args);
        std::string safe(line);
        const PublisherProxy proxy = m_store.publisherProxy();
        for (const std::string &secret : {proxy.username, proxy.password}) {
            if (secret.empty()) continue;
            for (const std::string &value : {secret, HttpServer::urlEncode(secret)}) {
                size_t pos = 0;
                while ((pos = safe.find(value, pos)) != std::string::npos) {
                    safe.replace(pos, value.size(), "[redacted]");
                    pos += std::strlen("[redacted]");
                }
            }
        }
        std::lock_guard<std::mutex> lock(m_logMutex);
        if (m_config.log) {
            m_config.log(safe);
        }
    }

    bool Core::start() {
        m_started = Clock::now();
        if (!normalizeHttpPrefix(m_config.httpPrefix)) {
            log("[Core] invalid HTTP base path; use simple URL path segments");
            return false;
        }
        try {
            m_store.load();
            loadSettings();
        } catch (const std::exception &) {
            // Parsing exceptions may contain input text; do not log configuration
            // values. In particular never fall back to a direct session on failure.
            log("[Core] invalid or unreadable settings; refusing network startup");
            return false;
        }
        m_mesh.load(m_store.dir(), [this](const std::string &line) { log("%s", line.c_str()); });
        m_auth.load(m_store.dir());
        if (!m_config.ownerPassword.empty()) {
            const std::string authError = m_auth.setOwnerPassword(m_config.ownerPassword);
            if (!authError.empty()) {
                log("[Auth] cannot apply embedded owner password: %s", authError.c_str());
                return false;
            }
        }
        if (!m_config.ownerToken.empty()) {
            const std::string authError = m_auth.setOwnerToken(m_config.ownerToken);
            if (!authError.empty()) {
                log("[Auth] cannot apply embedded owner token: %s", authError.c_str());
                return false;
            }
        }
        // one BitTorrent port for every socket, chosen once and kept (0: a random port per
        // socket, which the DHT cannot announce)
        if (m_settings.listenPort == 0) {
            // A listening port does not need cryptographic entropy. Keep first startup
            // independent of std::random_device implementations unavailable on consoles.
            const auto ticks = static_cast<uint64_t>(Clock::now().time_since_epoch().count());
            m_settings.listenPort = 20000 + static_cast<int>(ticks % 40000ULL);
            json s = m_store.settings();
            s["PeersListenPort"] = m_settings.listenPort;
            try {
                m_store.setSettings(s);
            } catch (const std::exception &) {
                // A failed settings write must stop startup cleanly; embedded hosts must
                // never unwind through their worker thread into std::terminate.
                log("[Core] cannot persist the generated BitTorrent listen port; network startup refused");
                return false;
            }
        }

        const PublisherProxy proxy = m_store.publisherProxy();
        if (!resolveDhtBootstrapNodes(m_settings.dhtBootstrap, proxy, m_settings.enableIpv6, m_sessionDhtBootstrap)) {
            log("[Core] could not resolve DHT bootstrap nodes through the configured SOCKS5 proxy; network startup refused");
            return false;
        }
        m_activeForceEncrypt = m_settings.forceEncrypt;
        m_activeAllowPrivateDhtNodes = m_settings.allowPrivateDhtNodes;
        m_activeDisablePex = m_settings.disablePex;

        lt::settings_pack sp;
        const std::string port = std::to_string(m_settings.listenPort);
        std::string listenInterfaces = "0.0.0.0:" + port;
        if (m_settings.enableIpv6) listenInterfaces += ",[::]:" + port;
        sp.set_str(lt::settings_pack::listen_interfaces, listenInterfaces);
        sp.set_int(lt::settings_pack::alert_mask, lt::alert_category::status | lt::alert_category::error |
                                                  lt::alert_category::storage | lt::alert_category::dht |
                                                  lt::alert_category::peer | lt::alert_category::ip_block);
        sp.set_bool(lt::settings_pack::enable_outgoing_tcp, !m_settings.disableTcp);
        sp.set_bool(lt::settings_pack::enable_incoming_tcp, !m_settings.disableTcp);
        sp.set_bool(lt::settings_pack::enable_outgoing_utp, !m_settings.disableUtp);
        sp.set_bool(lt::settings_pack::enable_incoming_utp, !m_settings.disableUtp);
        sp.set_bool(lt::settings_pack::enable_lsd, m_settings.enableLsd);
        sp.set_bool(lt::settings_pack::enable_lsd_ipv6, m_settings.enableLsdIpv6);
        sp.set_bool(lt::settings_pack::enable_upnp, !m_config.console && !m_settings.disableUpnp);
        sp.set_bool(lt::settings_pack::enable_natpmp, !m_config.console && !m_settings.disableUpnp);
        // only the readers' windows are wanted: a torrent is "finished" between them and its
        // seeds must stay connected
        sp.set_bool(lt::settings_pack::close_redundant_connections, false);
        // torrents are opened on demand, none waits in a queue
        sp.set_int(lt::settings_pack::active_downloads, -1);
        sp.set_int(lt::settings_pack::active_seeds, -1);
        sp.set_int(lt::settings_pack::active_limit, -1);
        sp.set_str(lt::settings_pack::user_agent, std::string("P2Play/0.1 libtorrent/") + LIBTORRENT_VERSION);
        if (m_config.console) {
            sp.set_int(lt::settings_pack::max_peerlist_size, 500);
        }

        // DHT bootstrap hostnames are resolved over SOCKS5 above. Public bootstrap
        // nodes do not weaken routing/search address validation.
        sp.set_bool(lt::settings_pack::enable_dht, !m_settings.disableDht);
        sp.set_str(lt::settings_pack::dht_bootstrap_nodes, m_sessionDhtBootstrap);
        sp.set_int(lt::settings_pack::out_enc_policy,
                   m_activeForceEncrypt ? lt::settings_pack::pe_forced : lt::settings_pack::pe_enabled);
        sp.set_int(lt::settings_pack::in_enc_policy,
                   m_activeForceEncrypt ? lt::settings_pack::pe_forced : lt::settings_pack::pe_enabled);
        proxySettings(sp, proxy);
        lt::session_params params(std::move(sp));
        if (m_settings.useDisk) {
            params.disk_io_constructor = lt::posix_disk_io_constructor;
        } else {
            m_cache = std::make_unique<RamCache>(m_settings.cacheSize);
            // the MediaMesh list versions on disk, the streams in RAM
            m_diskTorrents->store(m_settings.diskCacheEnabled && !m_settings.useDisk);
            params.disk_io_constructor = hybridDisk(m_cache->constructor(), m_store.dir() + "/lists",
                                                     m_diskTorrents);
        }
        try {
            m_session = std::make_unique<lt::session>(std::move(params));
        } catch (const std::exception &e) {
            log("[Core] session failed: %s", e.what());
            return false;
        }
        applySettings();
        if (proxy.enabled) {
            log("[Core] publisher SOCKS5 enabled (UDP ASSOCIATE required); no direct fallback; transport changes require restart");
        }

        // the library: closed torrents, opened when used
        for (TorrentRecord r : m_store.torrents()) {
            renumber(r);
            auto t = std::make_shared<Torrent>();
            t->rec = r;
            t->saved = !r.users.empty();
            m_torrents[r.hash] = t;
        }

        m_alertThread = std::thread(&Core::alertLoop, this);
        if (!m_settings.disableMeshDirectory) {
            meshDirectory();
        } else {
            log("[Mesh] directory swarm disabled by settings");
        }
        meshTick(true);
        coverInit();
        m_idleThread = std::thread(&Core::idleLoop, this);

        if (!m_http.start(m_config.httpPort, [this](const HttpRequest &req, HttpResponse &res) { handle(req, res); },
                          m_config.httpLoopbackOnly,
                          [this](const HttpRequest &req) {
                              return requestBodyLimit(req, m_config.httpPrefix, m_auth, m_mesh);
                          },
                          [this](const std::string &line) {
                              log("%s", line.c_str());
                          }, m_config.embeddedHost ? HttpServer::ShutdownMode::CancelAndJoin
                                                   : HttpServer::ShutdownMode::DrainConnections)) {
            log("[Web] cannot listen on port %d", m_config.httpPort);
            stop();
            return false;
        }
        // The cover worker uses the core's authenticated loopback stream. Start it only
        // after the HTTP listener has a real port, otherwise startup jobs could be cached
        // as permanent misses before their source can be read.
        m_coverThread = std::thread(&Core::coverLoop, this);
        // Backfill artwork for the existing saved library, as before. coverLoop skips
        // records whose poster or validated on-disk cover cache already exists.
        for (const auto &entry : m_torrents) {
            const bool saved = entry.second->saved;
            if (saved) coverRequest(entry.first);
        }
        log("[Core] %s, libtorrent %s, storage %s, http port %d, %d torrents in the library, the owner's password %s",
            version(), LIBTORRENT_VERSION,
            m_cache ? ("ram " + std::to_string(m_settings.cacheSize >> 20) + " MB").c_str() : "disk",
            m_http.port(), static_cast<int>(m_torrents.size()), m_auth.passwordSet() ? "set" : "not set: the first login sets it");
        return true;
    }

    void Core::stop() {
        if (m_stopping.exchange(true)) {
            return;
        }
        m_changed.notify_all();
        m_http.stop();
        if (m_alertThread.joinable()) {
            m_alertThread.join();
        }
        if (m_idleThread.joinable()) {
            m_idleThread.join();
        }
        m_coverChanged.notify_all();
        if (m_coverThread.joinable()) {
            m_coverThread.join();
        }
        m_session.reset();
        log("[Core] stopped");
    }

    // --- settings ---

    void Core::loadSettings() {
        json s = m_store.settings();
        // Retire the old setting from installations that stored it. Its presence
        // must never enable a full in-memory catalog index.
        if (s.is_object() && s.erase("CacheListsInMemory") != 0) m_store.setSettings(s);
        auto i = [&](const char *k, int &v) { if (s.contains(k) && s[k].is_number()) v = s[k].get<int>(); };
        auto b = [&](const char *k, bool &v) { if (s.contains(k) && s[k].is_boolean()) v = s[k].get<bool>(); };
        m_settings.enableIpv6 = !m_config.console;
        if (s.contains("CacheSize") && s["CacheSize"].is_number()) {
            m_settings.cacheSize = std::max<int64_t>(16LL << 20, s["CacheSize"].get<int64_t>());
        }
        i("CacheTtlDays", m_settings.cacheTtlDays);
        i("ReaderReadAHead", m_settings.readAhead);
        i("PreloadCache", m_settings.preloadCache);
        b("UseDisk", m_settings.useDisk);
        b("DiskCacheEnabled", m_settings.diskCacheEnabled);
        b("CoverFiles", m_settings.coverFiles);
        b("CoverEmbedded", m_settings.coverEmbedded);
        b("CoverProbe", m_settings.coverProbe);
        if (s.contains("CoverMode") && s["CoverMode"].is_string()) {
            CoverPolicy::Mode mode;
            if (CoverPolicy::parse(s["CoverMode"].get<std::string>(), &mode)) m_settings.coverMode = mode;
        }
        if (s.contains("DiskCacheSize") && s["DiskCacheSize"].is_number_integer())
            m_settings.diskCacheSize = s["DiskCacheSize"].get<int64_t>();
        if (m_settings.useDisk) m_settings.diskCacheEnabled = false;
        if (s.contains("TorrentsSavePath") && s["TorrentsSavePath"].is_string()) {
            m_settings.savePath = s["TorrentsSavePath"].get<std::string>();
        }
        i("TorrentDisconnectTimeout", m_settings.disconnectTimeout);
        i("ConnectionsLimit", m_settings.connectionsLimit);
        i("DownloadRateLimit", m_settings.downloadRateLimit);
        i("UploadRateLimit", m_settings.uploadRateLimit);
        b("DisableUpload", m_settings.disableUpload);
        b("DisableTCP", m_settings.disableTcp);
        b("DisableUTP", m_settings.disableUtp);
        b("DisableDHT", m_settings.disableDht);
        b("DisableMeshDirectory", m_settings.disableMeshDirectory);
        b("DisableUPNP", m_settings.disableUpnp);
        i("PeersListenPort", m_settings.listenPort);
        b("P2PCatalogOnly", m_settings.catalogOnly);
        b("EnableLPD", m_settings.enableLsd);
        b("ForceEncrypt", m_settings.forceEncrypt);
        b("DisablePEX", m_settings.disablePex);
        b("EnableIPv6", m_settings.enableIpv6);
        b("LPDIPv6", m_settings.enableLsdIpv6);
        b("AllowPrivateDhtNodes", m_settings.allowPrivateDhtNodes);
        if (s.contains("P2PDhtBootstrap") && s["P2PDhtBootstrap"].is_string()) {
            m_settings.dhtBootstrap = s["P2PDhtBootstrap"].get<std::string>();
        }
        // Refresh only the former built-in default. Explicit user bootstrap lists
        // remain untouched; new installations receive the current default as before.
        if (m_settings.dhtBootstrap.empty() ||
            m_settings.dhtBootstrap == kLegacyDhtBootstrapNodes) {
            m_settings.dhtBootstrap = kDefaultDhtBootstrapNodes;
            s["P2PDhtBootstrap"] = m_settings.dhtBootstrap;
            m_store.setSettings(s);
        }
        m_settings.diskCacheSize = std::min<int64_t>(2LL << 40, std::max<int64_t>(256LL << 20, m_settings.diskCacheSize));
        m_settings.readAhead = std::min(100, std::max(5, m_settings.readAhead));
        m_settings.preloadCache = std::min(100, std::max(0, m_settings.preloadCache));
        m_settings.disconnectTimeout = std::max(5, m_settings.disconnectTimeout);
        m_settings.cacheTtlDays = std::min(3650, std::max(1, m_settings.cacheTtlDays));
        m_settings.connectionsLimit = std::max(5, m_settings.connectionsLimit);
    }

    void Core::applySettings() {
        if (m_cache) m_cache->setCapacity(m_settings.cacheSize);
        m_diskTorrents->store(m_settings.diskCacheEnabled && !m_settings.useDisk);
        if (m_settings.diskCacheEnabled && !m_settings.useDisk) {
            std::set<std::string> active;
            {
                std::lock_guard<std::mutex> lock(m_mutex);
                for (const auto &entry : m_torrents) if (entry.second->active) active.insert(entry.first);
            }
            trimDiskCache(m_store.dir() + "/torrent-cache", m_settings.diskCacheSize, active);
        }
        if (!m_session) {
            return;
        }
        lt::settings_pack sp;
        sp.set_int(lt::settings_pack::connections_limit, m_settings.connectionsLimit * (m_config.console ? 2 : 4));
        sp.set_int(lt::settings_pack::download_rate_limit, m_settings.downloadRateLimit * 1024);
        sp.set_int(lt::settings_pack::upload_rate_limit,
                   m_settings.disableUpload ? 1 : m_settings.uploadRateLimit * 1024);
        sp.set_bool(lt::settings_pack::enable_outgoing_tcp, !m_settings.disableTcp);
        sp.set_bool(lt::settings_pack::enable_incoming_tcp, !m_settings.disableTcp);
        sp.set_bool(lt::settings_pack::enable_outgoing_utp, !m_settings.disableUtp);
        sp.set_bool(lt::settings_pack::enable_incoming_utp, !m_settings.disableUtp);
        sp.set_bool(lt::settings_pack::enable_dht, !m_settings.disableDht);
        sp.set_bool(lt::settings_pack::enable_lsd, m_settings.enableLsd);
        sp.set_bool(lt::settings_pack::enable_lsd_ipv6, m_settings.enableLsdIpv6);
        // Private/loopback routing is an explicit advanced opt-in. A custom list
        // of public bootstrap nodes alone never relaxes libtorrent's defaults.
        if (m_activeAllowPrivateDhtNodes) {
            sp.set_bool(lt::settings_pack::dht_restrict_routing_ips, false);
            sp.set_bool(lt::settings_pack::dht_restrict_search_ips, false);
            sp.set_bool(lt::settings_pack::dht_ignore_dark_internet, false);
            sp.set_bool(lt::settings_pack::dht_prefer_verified_node_ids, false);
            sp.set_bool(lt::settings_pack::allow_multiple_connections_per_ip, true);
            sp.set_int(lt::settings_pack::dht_block_ratelimit, 100000);
            sp.set_int(lt::settings_pack::dht_block_timeout, 0);
        }
        const PublisherProxy proxy = m_store.publisherProxy();
        proxySettings(sp, proxy);
        m_session->apply_settings(sp);
        // The active, already-resolved bootstrap list is fixed until restart.
        // Never feed a newly edited hostname to libtorrent's local resolver.
        if (!m_settings.disableDht && !m_dhtBootstrapAdded) {
            size_t pos = 0;
            while (pos < m_sessionDhtBootstrap.size()) {
                const size_t end = m_sessionDhtBootstrap.find(',', pos);
                const std::string node = m_sessionDhtBootstrap.substr(
                    pos, end == std::string::npos ? std::string::npos : end - pos);
                const size_t colon = node.rfind(':');
                if (colon != std::string::npos) {
                    std::string host = node.substr(0, colon);
                    if (host.size() > 2 && host.front() == '[' && host.back() == ']') {
                        host = host.substr(1, host.size() - 2);
                    }
                    const int port = std::atoi(node.c_str() + colon + 1);
                    m_session->add_dht_node({host, port});
                    log("[DHT] bootstrap submitted: %s:%d", host.c_str(), port);
                }
                pos = end == std::string::npos ? m_sessionDhtBootstrap.size() : end + 1;
            }
            m_dhtBootstrapAdded = true;
        }
    }

    int64_t Core::diskCacheUsage() const {
        return directoryBytes(m_store.dir() + "/torrent-cache");
    }

    json Core::settingsJson() {
        // P2Play's BTSets; the stored ones on top of the defaults
        json s = {
                {"CacheSize", m_settings.cacheSize},
                {"CacheTtlDays", m_settings.cacheTtlDays},
                {"ReaderReadAHead", m_settings.readAhead},
                {"PreloadCache", m_settings.preloadCache},
                {"UseDisk", m_settings.useDisk},
                {"DiskCacheEnabled", m_settings.diskCacheEnabled},
                {"DiskCacheSize", m_settings.diskCacheSize},
                {"CoverFiles", m_settings.coverFiles},
                {"CoverEmbedded", m_settings.coverEmbedded},
                {"CoverProbe", m_settings.coverProbe},
                {"CoverMode", CoverPolicy::toString(m_settings.coverMode)},
                {"TorrentsSavePath", m_settings.savePath},
                {"RemoveCacheOnDrop", false},
                {"ForceEncrypt", m_settings.forceEncrypt},
                {"RetrackersMode", 1},
                {"TorrentDisconnectTimeout", m_settings.disconnectTimeout},
                {"EnableDebug", false},
                {"EnableDLNA", false},
                {"FriendlyName", ""},
                {"EnableRutorSearch", false},
                {"EnableIPv6", m_settings.enableIpv6},
                {"DisableTCP", m_settings.disableTcp},
                {"DisableUTP", m_settings.disableUtp},
                {"DisableUPNP", m_settings.disableUpnp},
                {"DisableDHT", m_settings.disableDht},
                {"EnableLPD", m_settings.enableLsd},
                {"LPDIPv6", m_settings.enableLsdIpv6},
                {"AllowPrivateDhtNodes", m_settings.allowPrivateDhtNodes},
                {"DisableMeshDirectory", m_settings.disableMeshDirectory},
                {"DisablePEX", m_settings.disablePex},
                {"DisableUpload", m_settings.disableUpload},
                {"DownloadRateLimit", m_settings.downloadRateLimit},
                {"UploadRateLimit", m_settings.uploadRateLimit},
                {"ConnectionsLimit", m_settings.connectionsLimit},
                {"PeersListenPort", m_settings.listenPort},
                {"P2PDhtBootstrap", m_settings.dhtBootstrap},
                {"PublisherProxy", {{"Enabled", false}, {"Host", ""}, {"Port", 1080}, {"CredentialsSet", false}}},
                {"ResponsiveMode", false},
                {"StoreSettingsInJson", true},
                {"StoreViewedInJson", true},
        };
        // the ones the core uses come from m_settings (checked values), the others as stored
        static const std::set<std::string> used = {
                "CacheSize", "CacheTtlDays", "ReaderReadAHead", "PreloadCache", "UseDisk", "TorrentsSavePath",
                "DiskCacheEnabled", "DiskCacheSize",
                "CoverFiles", "CoverEmbedded", "CoverProbe", "CoverMode",
                "TorrentDisconnectTimeout", "ConnectionsLimit", "DownloadRateLimit", "UploadRateLimit",
                "DisableUpload", "DisableTCP", "DisableUTP", "DisableDHT", "DisableMeshDirectory",
                "DisableUPNP", "DisablePEX", "EnableLPD", "EnableIPv6", "LPDIPv6", "ForceEncrypt", "AllowPrivateDhtNodes",
                "PeersListenPort"};
        json stored = m_store.publicSettings();
        for (auto it = stored.begin(); it != stored.end(); ++it) {
            if (!used.count(it.key())) {
                s[it.key()] = it.value();
            }
        }
        return s;
    }

    // --- torrents ---

    std::vector<Core::TorrentPtr> Core::list() {
        std::lock_guard<std::mutex> lock(m_mutex);
        std::vector<TorrentPtr> out;
        for (const auto &t : m_torrents) {
            out.push_back(t.second);
        }
        std::sort(out.begin(), out.end(), [](const TorrentPtr &a, const TorrentPtr &b) {
            return a->rec.timestamp > b->rec.timestamp;
        });
        return out;
    }

    bool Core::addCard(const std::string &link, const std::string &user) {
        Torrs th;
        if (!torrsUnpack(link, th)) {
            return false;
        }
        std::vector<std::string> marks;
        std::string marksError;
        if (!TorrentMarks::parseText(th.marks, marks, &marksError)) return false;
        TorrentPtr t;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            auto it = m_torrents.find(th.hash);
            if (it != m_torrents.end()) {
                t = it->second;
                if (t->rec.title.empty()) t->rec.title = th.title;
                if (t->rec.poster.empty()) t->rec.poster = th.poster;
                if (t->rec.marks.empty()) t->rec.marks = marks;
            } else {
                t = std::make_shared<Torrent>();
                t->rec.hash = th.hash;
                t->rec.link = "magnet:?xt=urn:btih:" + th.hash;
                if (!th.title.empty()) {
                    t->rec.link += "&dn=" + HttpServer::urlEncode(th.title);
                }
                for (const std::string &tr : th.trackers) {
                    t->rec.link += "&tr=" + HttpServer::urlEncode(tr);
                }
                t->rec.title = th.title;
                t->rec.poster = th.poster;
                t->rec.marks = marks;
                t->rec.size = th.size;
                t->rec.timestamp = static_cast<int64_t>(time(nullptr));
                m_torrents[th.hash] = t;
            }
        }
        keep(t, user);
        save(t);
        return true;
    }

    std::string Core::torrsOf(const TorrentPtr &t) {
        TorrentRecord rec;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            rec = t->rec;
        }
        Torrs th;
        th.hash = rec.hash.substr(0, 40);
        th.title = rec.title == rec.name ? "" : rec.title;  // the name is in the metadata
        th.poster = rec.poster;
        th.marks = TorrentMarks::join(rec.marks);
        th.size = rec.size;
        // the magnet's trackers
        size_t pos = 0;
        while ((pos = rec.link.find("tr=", pos)) != std::string::npos) {
            if (pos > 0 && rec.link[pos - 1] != '&' && rec.link[pos - 1] != '?') {
                pos += 3;
                continue;
            }
            size_t end = rec.link.find('&', pos);
            th.trackers.push_back(HttpServer::urlDecode(rec.link.substr(pos + 3, end == std::string::npos ? std::string::npos : end - pos - 3), false));
            pos += 3;
        }
        return rec.hash.size() == 40 ? torrsPack(th) : std::string();
    }

    std::vector<Core::TorrentPtr> Core::listOf(const std::string &user, bool withOpen) {
        std::vector<TorrentPtr> out;
        for (const TorrentPtr &t : list()) {
            std::lock_guard<std::mutex> lock(m_mutex);
            if (t->rec.users.count(user) || (withOpen && t->rec.users.empty())) {
                out.push_back(t);
            }
        }
        return out;
    }

    Core::TemporaryLease::TemporaryLease(Core *core, TorrentPtr torrent)
        : m_core(core), m_torrent(std::move(torrent)) {}

    Core::TemporaryLease::TemporaryLease(TemporaryLease &&other) noexcept
        : m_core(std::exchange(other.m_core, nullptr)), m_torrent(std::move(other.m_torrent)) {}

    Core::TemporaryLease &Core::TemporaryLease::operator=(TemporaryLease &&other) noexcept {
        if (this != &other) {
            reset();
            m_core = std::exchange(other.m_core, nullptr);
            m_torrent = std::move(other.m_torrent);
        }
        return *this;
    }

    Core::TemporaryLease::~TemporaryLease() { reset(); }

    void Core::TemporaryLease::reset() {
        if (m_core && m_torrent) m_core->releaseTemporary(m_torrent);
        m_core = nullptr;
        m_torrent.reset();
    }

    Core::TemporaryLease Core::addTemporary(const std::string &link, std::string &error) {
        // add() acquires the reference while holding m_mutex, before activation can race
        // with idle cleanup or a concurrent last-owner unlink.
        TorrentPtr torrent = add(link, "", "", "", "", "", error, true);
        return torrent ? TemporaryLease(this, std::move(torrent)) : TemporaryLease();
    }

    void Core::releaseTemporary(const TorrentPtr &torrent) {
        if (!torrent) return;
        bool orphaned = false;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            if (torrent->temporaryRefs > 0) --torrent->temporaryRefs;
            torrent->lastUse = Clock::now();
            orphaned = torrent->temporaryRefs == 0 && torrent->rec.users.empty() &&
                       torrent->previewUsers.empty();
        }
        if (orphaned) remove(torrent);
    }

    void Core::expirePreviewLeases() {
        const auto now = Clock::now();
        std::vector<TorrentPtr> expired;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            for (const auto &entry : m_torrents) {
                const TorrentPtr &torrent = entry.second;
                PreviewLeaseCache::expire(torrent->previewUsers, now);
                if (!torrent->saved && torrent->rec.users.empty() && torrent->previewUsers.empty() &&
                    torrent->temporaryRefs == 0) expired.push_back(torrent);
            }
        }
        for (const TorrentPtr &torrent : expired) remove(torrent);
    }

    bool Core::owns(const TorrentPtr &t, const std::string &user) {
        if (!t) return false;
        bool owned = false, orphaned = false, previewOwned = false;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            const auto now = Clock::now();
            PreviewLeaseCache::expire(t->previewUsers, now);
            previewOwned = PreviewLeaseCache::touch(t->previewUsers, user, now);
            owned = t->rec.users.count(user) > 0 || previewOwned;
            if (owned) t->lastUse = now;
            orphaned = !owned && t->rec.users.empty() && t->previewUsers.empty() && t->temporaryRefs == 0;
        }
        // Every authorized preview access refreshes both the short in-memory ownership
        // lease and the disk metadata mtime, so background TTL cleanup cannot race usage.
        if (previewOwned)
            PreviewDiskCache::touch(m_store.dir(), t->rec.hash, static_cast<int64_t>(time(nullptr)));
        if (orphaned) remove(t);
        return owned;
    }

    void Core::keep(const TorrentPtr &t, const std::string &user) {
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            if (!t->rec.users.emplace(user, static_cast<int64_t>(time(nullptr))).second && t->saved) {
                return;
            }
            t->saved = true;
        }
        save(t);
    }

    void Core::unlink(const TorrentPtr &t, const std::string &user) {
        bool hasLibraryOwners = false;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            // Preview grants and library ownership are independent. Removing either
            // must never hide the other (or leave a stale database owner behind).
            t->previewUsers.erase(user);
            t->rec.users.erase(user);
            hasLibraryOwners = !t->rec.users.empty();
        }
        m_store.removeViewed(user, t->rec.hash, 0);
        if (hasLibraryOwners) save(t);
        else remove(t); // remove() defers final teardown while server leases still exist
    }

    void Core::removeUser(const std::string &user) {
        for (const TorrentPtr &t : listOf(user, false)) {
            std::lock_guard<std::mutex> lock(m_mutex);
            t->rec.users.erase(user);
        }
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            for (auto &entry : m_torrents) entry.second->previewUsers.erase(user);
        }
        for (const std::string &hash : m_store.removeUser(user)) {
            if (TorrentPtr t = find(hash)) {
                remove(t);
            }
        }
        // Preview-only objects are not present in the persistent store's user index.
        // Expire and collect any such objects after clearing the user's grants.
        expirePreviewLeases();
    }

    Core::TorrentPtr Core::find(const std::string &hash) {
        std::lock_guard<std::mutex> lock(m_mutex);
        auto it = m_torrents.find(lower(hash));
        return it == m_torrents.end() ? nullptr : it->second;
    }

    Core::TorrentPtr Core::add(const std::string &linkIn, const std::string &title, const std::string &poster,
                               const std::string &marks, const std::string &data, const std::string &saveFor,
                               std::string &error, bool acquireTemporaryRef) {
        const bool save = !saveFor.empty();
        std::string link = linkIn;
        size_t amp;
        while ((amp = link.find("&amp;")) != std::string::npos) {
            link.replace(amp, 5, "&");
        }
        if (link.rfind("http://", 0) == 0 || link.rfind("https://", 0) == 0) {
            if (m_store.publisherProxy().enabled) {
                error = "HTTP torrent fetch is disabled with PublisherProxy; upload metadata or use a magnet";
                return nullptr;
            }
            std::string body, contentType;
            if (!fetchUrl(link, 16u * 1024u * 1024u, body, contentType, error)) {
                return nullptr;
            }
            return addMetadata(body, title, poster, marks, data, saveFor, error, acquireTemporaryRef);
        }
        if (link.rfind("file://", 0) == 0 || (!link.empty() && link[0] == '/')) {
            std::string body;
            if (!readFile(link.rfind("file://", 0) == 0 ? link.substr(7) : link, body)) {
                error = "cannot read " + link;
                return nullptr;
            }
            return addMetadata(body, title, poster, marks, data, saveFor, error, acquireTemporaryRef);
        }
        // torrs://: the infohash, the trackers and the card's fields (those given win)
        std::string title2 = title, poster2 = poster, marks2 = marks;
        if (link.rfind("torrs://", 0) == 0) {
            Torrs th;
            if (!torrsUnpack(link, th)) {
                error = "bad torrs:// link";
                return nullptr;
            }
            link = "magnet:?xt=urn:btih:" + th.hash;
            if (!th.title.empty()) {
                link += "&dn=" + HttpServer::urlEncode(th.title);
            }
            for (const std::string &tr : th.trackers) {
                link += "&tr=" + HttpServer::urlEncode(tr);
            }
            if (title2.empty()) title2 = th.title;
            if (poster2.empty()) poster2 = th.poster;
            if (marks2.empty()) marks2 = th.marks;
        }
        std::vector<std::string> marksValues;
        if (!TorrentMarks::parseText(marks2, marksValues, &error)) return nullptr;
        std::string magnet = link;
        if (isHex40(link) || isBase32(link)) {
            magnet = "magnet:?xt=urn:btih:" + link;
        }
        if (magnet.rfind("magnet:", 0) != 0) {
            error = "unknown link: a magnet, an infohash or a .torrent link is expected";
            return nullptr;
        }
        lt::error_code ec;
        lt::add_torrent_params atp = lt::parse_magnet_uri(magnet, ec);
        if (ec) {
            error = "bad magnet: " + ec.message();
            return nullptr;
        }
        const std::string hash = hexOf(atp.info_hashes);

        TorrentPtr t;
        bool filled = false;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            auto it = m_torrents.find(hash);
            if (it != m_torrents.end()) {
                t = it->second;
            } else {
                t = std::make_shared<Torrent>();
                t->rec.hash = hash;
                t->rec.link = magnet;
                t->rec.timestamp = static_cast<int64_t>(time(nullptr));
                if (!atp.name.empty()) {
                    t->rec.title = atp.name;
                }
                m_torrents[hash] = t;
            }
            // A transient preview must not mutate a record already owned by a library.
            // This also covers metadata carried inside torrs:// itself (title/poster/marks),
            // not just the explicit fields supplied by the caller.
            if (acquireTemporaryRef) ++t->temporaryRefs;
            if (save || !t->saved) {
                const TorrentRecord before = t->rec;
                if (!title2.empty() && (t->rec.title.empty() || t->rec.title == atp.name)) t->rec.title = title2;
                if (!poster2.empty() && t->rec.poster.empty()) t->rec.poster = poster2;
                if (!marksValues.empty() && t->rec.marks.empty()) t->rec.marks = marksValues;
                if (!data.empty() && t->rec.data.empty()) t->rec.data = data;
                filled = t->saved && (before.title != t->rec.title || before.poster != t->rec.poster ||
                                      before.marks != t->rec.marks || before.data != t->rec.data);
            }
            t->lastUse = Clock::now();
        }
        if (!activate(t, error)) {
            // Failed activation must not leave an ownerless transient object in memory.
            if (acquireTemporaryRef) releaseTemporary(t);
            else remove(t);
            return nullptr;
        }
        if (save) {
            std::lock_guard<std::mutex> lock(m_mutex);
            t->rec.users.emplace(saveFor, static_cast<int64_t>(time(nullptr)));
            t->saved = true;
        }
        if (save || filled) {
            this->save(t);
        }
        if (save) {
            // a poster the client sent wins; otherwise the worker looks inside the torrent
            bool wanted;
            {
                std::lock_guard<std::mutex> lock(m_mutex);
                wanted = t->rec.poster.empty();
            }
            if (wanted) coverRequest(hash);
        }
        return t;
    }

    // a record of an earlier version: its files numbered again from the metadata kept (as
    // P2Play, see orderedTorrentFiles), the progress moved along by path
    void Core::renumber(TorrentRecord &r) {
        std::string raw;
        std::shared_ptr<const lt::torrent_info> ti;
        lt::error_code ec;
        if (readFile(m_store.resumePath(r.hash), raw)) {
            lt::add_torrent_params atp = lt::read_resume_data({raw.data(), static_cast<std::ptrdiff_t>(raw.size())}, ec);
            if (!ec && atp.ti) {
                ti = atp.ti;
            }
        }
        if (!ti && readFile(m_store.metadataPath(r.hash), raw)) {
            auto info = std::make_shared<lt::torrent_info>(raw.data(), static_cast<int>(raw.size()), ec);
            if (!ec) {
                ti = info;
            }
        }
        if (!ti) {
            return;
        }
        int64_t size = 0;
        std::map<int, lt::file_index_t> index;
        std::vector<FileInfo> files = orderedTorrentFiles(*ti, size, index);
        bool same = files.size() == r.files.size();
        for (size_t i = 0; same && i < files.size(); i++) {
            same = files[i].legacyId == r.files[i].legacyId && files[i].path == r.files[i].path && files[i].index == r.files[i].index;
        }
        if (same) {
            return;
        }
        std::map<int, int> moved;
        for (const FileInfo &old : r.files) {
            for (const FileInfo &f : files) {
                if (f.path == old.path && f.legacyId != old.legacyId) {
                    moved[old.legacyId] = f.legacyId;
                }
            }
        }
        log("[Torrent:%s] files numbered again as P2Play (%d moved)", r.hash.c_str(), static_cast<int>(moved.size()));
        r.files = files;
        r.size = size;
        m_store.putTorrent(r);
        m_store.renumberViewed(r.hash, moved);
    }

    Core::TorrentPtr Core::addMetadata(const std::string &torrentFile, const std::string &title, const std::string &poster,
                                       const std::string &marks, const std::string &data,
                                       const std::string &saveFor, std::string &error, bool acquireTemporaryRef) {
        lt::error_code ec;
        auto ti = std::make_shared<lt::torrent_info>(torrentFile.data(), static_cast<int>(torrentFile.size()), ec);
        if (ec) {
            error = "bad .torrent: " + ec.message();
            return nullptr;
        }
        const std::string hash = hexOf(ti->info_hashes());
        // the metadata kept: the torrent opens again without peers for it
        {
            std::string path = m_store.metadataPath(hash);
            if (!fileExists(path)) {
                FILE *f = std::fopen(path.c_str(), "wb");
                if (f) {
                    std::fwrite(torrentFile.data(), 1, torrentFile.size(), f);
                    std::fclose(f);
                }
            }
        }
        std::string magnet = lt::make_magnet_uri(*ti);
        return add(magnet, title.empty() ? ti->name() : title, poster, marks, data,
                   saveFor, error, acquireTemporaryRef);
    }

    bool Core::activate(const TorrentPtr &t, std::string &error) {
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            if (t->active) {
                return true;
            }
        }
        lt::add_torrent_params atp;
        lt::error_code ec;
        std::string resume;
        std::string meta = m_store.metadataPath(t->rec.hash);
        bool libraryOwned = false;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            libraryOwned = t->saved;
        }
        auto useResume = [&](const std::string &bytes) {
            lt::error_code resumeError;
            lt::add_torrent_params cached = lt::read_resume_data(
                {bytes.data(), static_cast<std::ptrdiff_t>(bytes.size())}, resumeError);
            if (resumeError || !cached.ti) return false;
            atp = std::move(cached);
            // nothing kept in memory between runs; the windows decide what is downloaded
            if (m_cache && !m_settings.diskCacheEnabled && !m_settings.useDisk) {
                atp.have_pieces.clear();
                atp.verified_pieces.clear();
                atp.unfinished_pieces.clear();
            }
            atp.piece_priorities.clear();
            atp.file_priorities.assign(static_cast<size_t>(atp.ti->num_files()), lt::dont_download);
            return true;
        };
        bool haveResume = readFile(m_store.resumePath(t->rec.hash), resume) && useResume(resume);
        if (!haveResume && !libraryOwned &&
            PreviewDiskCache::load(m_store.dir(), t->rec.hash, static_cast<int64_t>(time(nullptr)),
                                   static_cast<int64_t>(m_settings.cacheTtlDays) * 24 * 60 * 60, resume)) {
            haveResume = useResume(resume);
        }
        if (!atp.ti && fileExists(meta)) {
            auto ti = std::make_shared<lt::torrent_info>(meta, ec);
            if (!ec) {
                atp.ti = ti;
                atp.file_priorities.assign(static_cast<size_t>(ti->num_files()), lt::dont_download);
            }
            ec.clear();
        }
        if (atp.ti) {
            // Metadata is already available, but no reader has selected pieces yet.
            // Keep the torrent paused until setWindow() assigns the reader's priorities;
            // otherwise an empty wanted set makes libtorrent advertise upload_only.
            atp.flags |= lt::torrent_flags::paused;
            // the trackers and peers of the link it was added with
            lt::error_code mec;
            lt::add_torrent_params m = lt::parse_magnet_uri(t->rec.link, mec);
            if (!mec) {
                atp.tracker_tiers.resize(atp.trackers.size(), 0);
                for (const auto &tr : m.trackers) {
                    if (std::find(atp.trackers.begin(), atp.trackers.end(), tr) == atp.trackers.end()) {
                        atp.trackers.push_back(tr);
                        atp.tracker_tiers.push_back(0);
                    }
                }
                atp.peers.insert(atp.peers.end(), m.peers.begin(), m.peers.end());
            }
        } else {
            atp = lt::parse_magnet_uri(t->rec.link.empty() ? "magnet:?xt=urn:btih:" + t->rec.hash : t->rec.link, ec);
            if (ec) {
                error = "bad magnet: " + ec.message();
                return false;
            }
        }
        const PublisherProxy activeProxy = m_store.publisherProxy();
        if (activeProxy.enabled && !proxyTorrent(atp, activeProxy, !m_config.console, error)) {
            return false;
        }
        if (m_activeDisablePex) atp.flags |= lt::torrent_flags::disable_pex;
        if (m_settings.diskCacheEnabled && !m_settings.useDisk) {
            const std::string root = m_store.dir() + "/torrent-cache";
            if (!makeDirectory(root)) { error = "cannot create disk cache directory"; return false; }
            const std::string torrentDir = root + "/" + t->rec.hash;
            if (!makeDirectory(torrentDir)) { error = "cannot create torrent disk cache directory"; return false; }
            struct utimbuf accessed{};
            accessed.actime = accessed.modtime = std::time(nullptr);
            ::utime(torrentDir.c_str(), &accessed);
            atp.save_path = torrentDir;
        } else {
            atp.save_path = m_settings.savePath.empty() ? m_store.dir() + "/downloads" : m_settings.savePath;
        }
        // Never queue automatically. A torrent with metadata starts paused until a reader
        // establishes its piece priorities; a magnet without metadata must connect to fetch it.
        atp.flags &= ~lt::torrent_flags::auto_managed;
        if (!atp.ti) {
            atp.flags &= ~lt::torrent_flags::paused;
        }
        lt::torrent_handle h = m_session->add_torrent(std::move(atp), ec);
        if (ec) {
            error = "cannot add the torrent: " + ec.message();
            return false;
        }
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            t->handle = h;
            t->diskStored = m_settings.useDisk || m_settings.diskCacheEnabled;
            t->active = true;
            t->lastUse = Clock::now();
        }
        log("[Torrent:%s] opened", t->rec.hash.c_str());
        if (h.torrent_file()) {
            onMetadata(t);
        }
        return true;
    }

    void Core::onMetadata(const TorrentPtr &t) {
        lt::torrent_handle h;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            if (!t->active || t->gotInfo) {
                return;
            }
            h = t->handle;
        }
        std::shared_ptr<const lt::torrent_info> ti = h.torrent_file();
        if (!ti) {
            return;
        }
        const lt::file_storage &fs = ti->files();
        int64_t size = 0;
        std::map<int, lt::file_index_t> index;
        std::vector<FileInfo> files = orderedTorrentFiles(*ti, size, index);
        // nothing is downloaded but the readers' windows
        h.prioritize_files(std::vector<lt::download_priority_t>(static_cast<size_t>(fs.num_files()), lt::dont_download));

        bool saved, cachePreview;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            t->rec.files = files;
            t->rec.name = ti->name();
            t->rec.size = size;
            if (t->rec.title.empty()) {
                t->rec.title = ti->name();
            }
            t->fileIndex = index;
            t->pieceLength = ti->piece_length();
            t->numPieces = ti->num_pieces();
            t->cacheKey = h.info_hashes().get_best();
            t->gotInfo = true;
            saved = t->saved;
            cachePreview = !saved && ( !t->previewUsers.empty() || t->temporaryRefs > 0);
        }
        if (saved) {
            h.save_resume_data(lt::torrent_handle::save_info_dict);
            save(t);
            bool needsCover = false;
            {
                std::lock_guard<std::mutex> lock(m_mutex);
                needsCover = t->saved && t->rec.poster.empty();
            }
            if (needsCover) coverRequest(t->rec.hash);
        } else if (cachePreview) {
            // Keep only the compact torrent info/resume blob on disk. The transient
            // Torrent object and its libtorrent handle can still be closed after idle TTL.
            h.save_resume_data(lt::torrent_handle::save_info_dict);
        }
        log("[Torrent:%s] metadata: %s, %d files, %.1f MB", t->rec.hash.c_str(), ti->name().c_str(),
            static_cast<int>(files.size()), static_cast<double>(size) / 1048576.0);
        m_changed.notify_all();
    }

    bool Core::waitInfo(const TorrentPtr &t, std::chrono::seconds timeout) {
        std::unique_lock<std::mutex> lock(m_mutex);
        const bool signaled = m_changed.wait_for(lock, timeout, [&] {
            return m_stopping || t->gotInfo || !t->active;
        });
        if (signaled && t->gotInfo && !m_stopping) return true;
        const bool timedOut = !signaled && !m_stopping && t->active && !t->gotInfo;
        const std::string hash = t->rec.hash;
        const lt::torrent_handle handle = t->handle;
        lock.unlock();
        if (timedOut && handle.is_valid()) {
            const auto status = handle.status();
            log("[Torrent:%s] metadata timeout: peers=%d seeds=%d received=%lld bytes",
                hash.c_str(), status.num_peers, status.num_seeds,
                static_cast<long long>(status.total_download));
        }
        return false;
    }

    void Core::save(const TorrentPtr &t) {
        TorrentRecord rec;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            if (!t->saved) {
                return;
            }
            rec = t->rec;
        }
        m_store.putTorrent(rec);
    }

    void Core::close(const TorrentPtr &t) {
        lt::torrent_handle h;
        bool saved;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            if (!t->active) {
                return;
            }
            h = t->handle;
            t->active = false;
            t->gotInfo = false;
            t->handle = lt::torrent_handle();
            t->windows.clear();
            t->wanted.clear();
            t->pinned.clear();
            saved = t->saved;
            if (!saved && t->previewUsers.empty() && t->temporaryRefs == 0) {
                m_torrents.erase(t->rec.hash);
            }
        }
        if (saved) {
            // the resume data (peers, piece layers) before the torrent goes
            std::unique_lock<std::mutex> lock(m_mutex);
            const uint64_t before = m_resumeWrites;
            lock.unlock();
            h.save_resume_data(lt::torrent_handle::save_info_dict);
            lock.lock();
            m_changed.wait_for(lock, std::chrono::seconds(3), [&] { return m_resumeWrites != before || m_stopping; });
        }
        m_session->remove_torrent(h);
        if (m_settings.diskCacheEnabled && !m_settings.useDisk) {
            std::set<std::string> active;
            {
                std::lock_guard<std::mutex> lock(m_mutex);
                for (const auto &entry : m_torrents) if (entry.second->active) active.insert(entry.first);
            }
            trimDiskCache(m_store.dir() + "/torrent-cache", m_settings.diskCacheSize, active);
        }
        if (!saved) {
            std::remove(m_store.metadataPath(t->rec.hash).c_str());
            std::remove(m_store.resumePath(t->rec.hash).c_str());
        }
        log("[Torrent:%s] closed%s", t->rec.hash.c_str(), saved ? "" : " and forgotten (not in the library)");
        m_changed.notify_all();
    }

    void Core::remove(const TorrentPtr &t) {
        if (!t) return;
        bool deferred = false;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            // An explicit library removal drops the database owner immediately, but the
            // live object remains until server-owned previews/operations release it.
            if (!t->rec.users.empty()) return;
            const auto now = Clock::now();
            for (auto it = t->previewUsers.begin(); it != t->previewUsers.end();) {
                if (it->second <= now) it = t->previewUsers.erase(it);
                else ++it;
            }
            t->saved = false;
            deferred = t->temporaryRefs > 0 || !t->previewUsers.empty();
        }
        m_store.removeTorrent(t->rec.hash);
        if (deferred) return;

        close(t);
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            m_torrents.erase(t->rec.hash);
        }
        std::remove(m_store.metadataPath(t->rec.hash).c_str());
        std::remove(m_store.resumePath(t->rec.hash).c_str());
        if (!m_settings.useDisk) removeDirectoryTree(m_store.dir() + "/torrent-cache/" + t->rec.hash);
        // Cover files are shared by infohash and intentionally outlive a library entry.
        // coverCleanup() expires them by last access; only an explicit reset forgets one.
    }

    json Core::filesData(const TorrentPtr &t) {
        json files = json::array();
        for (const FileInfo &f : t->rec.files) {
            if (f.index < 0) continue;
            files.push_back({{"index", f.index}, {"path", f.path}, {"length", f.length}});
        }
        return files;
    }

    json Core::status(const TorrentPtr &t) {
        lt::torrent_handle h;
        bool active, gotInfo, preloading, saved;
        TorrentRecord rec;
        int64_t preloadSize, preloadedBytes;
        lt::sha1_hash key;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            h = t->handle;
            active = t->active;
            gotInfo = t->gotInfo;
            preloading = t->preloading;
            saved = t->saved;
            rec = t->rec;
            preloadSize = t->preloadSize;
            preloadedBytes = t->preloadedBytes;
            key = t->cacheKey;
        }
        int stat = !active ? (saved ? 5 : 4) : !gotInfo ? 1 : preloading ? 2 : 3;
        static const char *statNames[] = {"Torrent added", "Torrent getting info", "Torrent preload",
                                          "Torrent working", "Torrent closed", "Torrent in db"};
        // data: the client's JSON with the files added, as P2Play keeps it
        std::string data = rec.data;
        if (!rec.files.empty()) {
            json d = rec.data.empty() ? json::object() : json::parse(rec.data, nullptr, false);
            if (d.is_object()) {
                d["P2Play"]["Files"] = filesData(t);
                data = d.dump();
            }
        }
        json j = {
                {"title", rec.title},
                {"marks", rec.marks},
                {"category", TorrentMarks::join(rec.marks)},
                {"poster", rec.poster},
                {"data", data},
                {"timestamp", rec.timestamp},
                {"name", rec.name},
                {"hash", rec.hash},
                {"stat", stat},
                {"stat_string", statNames[stat]},
                {"torrent_size", rec.size},
                {"preloaded_bytes", preloadedBytes},
                {"preload_size", preloadSize},
        };
        lt::torrent_status st;
        if (active) {
            try {
                st = h.status();
            } catch (const std::exception &) {
                active = false;  // closed meanwhile
            }
        }
        if (active) {
            j["download_speed"] = static_cast<double>(st.download_payload_rate);
            j["upload_speed"] = static_cast<double>(st.upload_payload_rate);
            j["total_peers"] = st.list_peers;
            j["pending_peers"] = std::max(0, st.list_peers - st.num_peers);
            j["active_peers"] = st.num_peers;
            j["connected_seeders"] = st.num_seeds;
            j["half_open_peers"] = st.num_connections - st.num_peers > 0 ? st.num_connections - st.num_peers : 0;
            j["bytes_read"] = st.total_payload_download;
            j["bytes_read_data"] = st.total_payload_download;
            j["bytes_written"] = st.total_payload_upload;
            j["bytes_written_data"] = st.total_payload_upload;
            j["loaded_size"] = (m_cache && !t->diskStored) ? m_cache->bytesOf(key) : st.total_wanted_done;
        }
        if (!rec.files.empty()) {
            j["file_stats"] = filesData(t);
        }
        return j;
    }

    // --- loops ---

    void Core::alertLoop() {
        while (!m_stopping) {
            try {
                alertStep();
            } catch (const std::exception &e) {
                log("[Torrent] alert handling failed: %s", e.what());
            }
        }
    }

    void Core::alertStep() {
        {
            if (!m_session->wait_for_alert(lt::milliseconds(200))) {
                return;
            }
            std::vector<lt::alert *> alerts;
            m_session->pop_alerts(&alerts);
            for (lt::alert *a : alerts) {
                try {
                    handleAlert(a);
                } catch (const std::exception &e) {
                    log("[Torrent] %s: %s", a->what(), e.what());
                }
            }
        }
    }

    // a torrent may be closed while its alerts wait: its handle throws
    void Core::handleAlert(lt::alert *a) {
        if (meshAlert(a)) {
            return;
        }
        {
            {
                if (auto *rp = lt::alert_cast<lt::read_piece_alert>(a)) {
                    TorrentPtr t;
                    {
                        std::lock_guard<std::mutex> lock(m_mutex);
                        for (const auto &e : m_torrents) {
                            if (e.second->active && e.second->handle == rp->handle) {
                                t = e.second;
                            }
                        }
                    }
                    if (t) {
                        std::lock_guard<std::mutex> lock(m_readsMutex);
                        auto key = std::make_pair(t->rec.hash, static_cast<int>(rp->piece));
                        if (rp->error) {
                            m_readsFailed.insert(key);
                        } else {
                            m_reads[key] = std::make_shared<const std::vector<char>>(rp->buffer.get(),
                                                                                     rp->buffer.get() + rp->size);
                        }
                    }
                    m_changed.notify_all();
                } else if (auto *sr = lt::alert_cast<lt::save_resume_data_alert>(a)) {
                    std::string hash = hexOf(sr->params.info_hashes);
                    std::vector<char> buf = lt::write_resume_data_buf(sr->params);
                    bool libraryOwned = false, transientTorrent = false;
                    {
                        std::lock_guard<std::mutex> lock(m_mutex);
                        const auto found = m_torrents.find(hash);
                        if (found != m_torrents.end()) {
                            libraryOwned = found->second->saved;
                            transientTorrent = !libraryOwned;
                        }
                    }
                    const std::string bytes(buf.begin(), buf.end());
                    if (transientTorrent) {
                        // A late save alert from a preview must never populate the
                        // permanent library resume namespace, even after its lease expires.
                        PreviewDiskCache::store(m_store.dir(), hash, static_cast<int64_t>(time(nullptr)), bytes);
                    } else if (libraryOwned) {
                        const std::string path = m_store.resumePath(hash), tmp = path + ".tmp";
                        if (FILE *f = std::fopen(tmp.c_str(), "wb")) {
                            bool ok = std::fwrite(buf.data(), 1, buf.size(), f) == buf.size();
                            ok = std::fclose(f) == 0 && ok;
                            if (ok && std::rename(tmp.c_str(), path.c_str()) != 0) {
                                std::remove(path.c_str());
                                std::rename(tmp.c_str(), path.c_str());
                            }
                        }
                    }
                    {
                        std::lock_guard<std::mutex> lock(m_mutex);
                        m_resumeWrites++;
                    }
                    m_changed.notify_all();
                } else if (lt::alert_cast<lt::save_resume_data_failed_alert>(a)) {
                    {
                        std::lock_guard<std::mutex> lock(m_mutex);
                        m_resumeWrites++;
                    }
                    m_changed.notify_all();
                } else if (auto *mr = lt::alert_cast<lt::metadata_received_alert>(a)) {
                    TorrentPtr t;
                    {
                        std::lock_guard<std::mutex> lock(m_mutex);
                        for (const auto &e : m_torrents) {
                            if (e.second->active && e.second->handle == mr->handle) {
                                t = e.second;
                            }
                        }
                    }
                    if (t) {
                        onMetadata(t);
                    }
                } else if (lt::alert_cast<lt::udp_error_alert>(a)) {
                    log("[UDP] %s", a->message().c_str());
                } else if (lt::alert_cast<lt::listen_failed_alert>(a) ||
                           lt::alert_cast<lt::listen_succeeded_alert>(a)) {
                    log("[Listen] %s", a->message().c_str());
                } else if (lt::alert_cast<lt::torrent_error_alert>(a) ||
                           lt::alert_cast<lt::file_error_alert>(a) ||
                           lt::alert_cast<lt::metadata_failed_alert>(a)) {
                    log("[Torrent] %s", a->message().c_str());
                } else if (lt::alert_cast<lt::peer_error_alert>(a) ||
                           lt::alert_cast<lt::peer_blocked_alert>(a)) {
                    log("[Peer] %s", a->message().c_str());
                } else if (lt::alert_cast<lt::dht_error_alert>(a)) {
                    log("[DHT] %s", a->message().c_str());
                } else if (auto *stats = lt::alert_cast<lt::session_stats_alert>(a)) {
                    static const int nodesIdx = lt::find_metric_idx("dht.dht_nodes");
                    static const int cacheIdx = lt::find_metric_idx("dht.dht_node_cache");
                    static const int messagesInIdx = lt::find_metric_idx("dht.dht_messages_in");
                    static const int messagesOutIdx = lt::find_metric_idx("dht.dht_messages_out");
                    static const int bytesInIdx = lt::find_metric_idx("dht.dht_bytes_in");
                    static const int bytesOutIdx = lt::find_metric_idx("dht.dht_bytes_out");
                    static const int droppedInIdx = lt::find_metric_idx("dht.dht_messages_in_dropped");
                    static const int droppedOutIdx = lt::find_metric_idx("dht.dht_messages_out_dropped");
                    const auto metricValues = stats->counters();
                    const auto metric = [&metricValues](int index) -> long long {
                        return index >= 0 && static_cast<size_t>(index) < metricValues.size()
                            ? static_cast<long long>(metricValues[index]) : -1LL;
                    };
                    log("[DHT] stats nodes=%lld cache=%lld messages_in=%lld messages_out=%lld "
                        "bytes_in=%lld bytes_out=%lld dropped_in=%lld dropped_out=%lld",
                        metric(nodesIdx), metric(cacheIdx), metric(messagesInIdx), metric(messagesOutIdx),
                        metric(bytesInIdx), metric(bytesOutIdx), metric(droppedInIdx), metric(droppedOutIdx));
                }
            }
        }
    }

    // torrents without readers closed after the timeout; read_piece results dropped
    void Core::idleLoop() {
        while (!m_stopping) {
            try {
                idleStep();
            } catch (const std::exception &e) {
                log("[Torrent] closing idle torrents failed: %s", e.what());
            }
        }
    }

    void Core::idleStep() {
        {
            for (int i = 0; i < 10 && !m_stopping; i++) {
                std::this_thread::sleep_for(std::chrono::milliseconds(200));
            }
            expirePreviewLeases();
            static auto nextPreviewCacheCleanup = Clock::now();
            const auto steadyNow = Clock::now();
            if (m_session && !m_settings.disableDht && steadyNow >= m_nextDhtDiagnostics) {
                m_session->post_session_stats();
                m_nextDhtDiagnostics = steadyNow + std::chrono::seconds(10);
            }
            if (steadyNow >= nextPreviewCacheCleanup) {
                PreviewDiskCache::cleanup(m_store.dir(), static_cast<int64_t>(time(nullptr)),
                                          static_cast<int64_t>(m_settings.cacheTtlDays) * 24 * 60 * 60);
                nextPreviewCacheCleanup = steadyNow + std::chrono::hours(1);
            }
            std::vector<TorrentPtr> idle;
            {
                std::lock_guard<std::mutex> lock(m_mutex);
                for (const auto &e : m_torrents) {
                    const Torrent &t = *e.second;
                    if (t.active && t.readers == 0 && !t.preloading && t.temporaryRefs == 0 &&
                        Clock::now() - t.lastUse > std::chrono::seconds(m_settings.disconnectTimeout)) {
                        idle.push_back(e.second);
                    }
                }
            }
            for (const auto &t : idle) {
                close(t);
            }
            meshTick(false);
            std::lock_guard<std::mutex> lock(m_readsMutex);
            if (m_reads.size() > 16) {
                m_reads.clear();
            }
            m_readsFailed.clear();
        }
    }

}
