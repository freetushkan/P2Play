// Covers: a torrent added without a poster (a magnet, a .torrent file, a torrs:// card without
// one) gets the picture found inside it. Try every image file by name priority, then embedded
// artwork in the largest video and largest audio files, then — when CoverProbe is on — the
// main video's real video stream as the final fallback, via loopback.
//
// The result is a disk cache by infohash, <data>/covers/<infohash>.img with <infohash>.json
// ({"source","type","bytes","at","last_use"}); a miss is remembered in <data>/covers/<infohash>.none so a
// second start does not fetch the same torrent again. A poster the client sent is never
// replaced: the cache only fills empty ones, so pPlay/Silo keep owning the posters they have.
//
// The jobs run on their own thread, never on an HTTP or libtorrent thread: a cover of a
// torrent without peers takes as long as its metadata, and the API keeps answering meanwhile.

#include <algorithm>
#include <cctype>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <random>
#include <sstream>

#include <dirent.h>
#include <set>
#include <fcntl.h>
#include <sys/stat.h>
#include <netinet/in.h>
#include <sys/wait.h>
#include <unistd.h>
#include <cerrno>
#include <cstdint>
#include <netdb.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <utime.h>

#if defined(P2P_USE_LIBAV)
extern "C" {
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/channel_layout.h>
#include <libavutil/error.h>
#include <libavutil/version.h>
}
#endif

#include "core_torrent.hpp"
#include "mesh_identifier_tag.hpp"
#include "provider_metadata.hpp"
#include "cover_cache_cleanup.hpp"

namespace p2p {

    using nlohmann::json;
    using Clock = std::chrono::steady_clock;
    constexpr int64_t kCoverAccessWriteInterval = 24ll * 60 * 60;
    constexpr int kFileMediaProbeCacheVersion = 3;
    constexpr int kCoverExtractionVersion = 2;
    std::mutex g_coverCacheMutex;
    std::mutex g_fileProbeMutex; // serialize heavyweight file probes and torrent cover ffmpeg work

    namespace {
        constexpr size_t kMaxCoverBytes = 2u << 20;          // as a MediaMesh poster
        constexpr int64_t kMaxCoverSourceBytes = 32u << 20;  // a picture bigger than this is not one
        constexpr auto kCoverInfoTimeout = std::chrono::seconds(120);
        constexpr int kFfmpegTimeout = 45;                   // s, killed after
        constexpr size_t kCoverQueueLimit = 64;

        std::string lower(std::string s) {
            std::transform(s.begin(), s.end(), s.begin(), [](unsigned char c) { return std::tolower(c); });
            return s;
        }

        std::string baseName(const std::string &path) {
            const size_t slash = path.rfind('/');
            return slash == std::string::npos ? path : path.substr(slash + 1);
        }

        // the image type of these bytes: "" if they are not a picture the browser shows
        std::string imageType(const std::string &b) {
            if (b.size() > 3 && static_cast<unsigned char>(b[0]) == 0xff &&
                static_cast<unsigned char>(b[1]) == 0xd8 && static_cast<unsigned char>(b[2]) == 0xff) {
                return "image/jpeg";
            }
            if (b.size() >= 8 && b.compare(0, 8, "\x89PNG\r\n\x1a\n", 8) == 0) return "image/png";
            if (b.size() > 12 && b.compare(0, 4, "RIFF", 4) == 0 && b.compare(8, 4, "WEBP", 4) == 0) {
                return "image/webp";
            }
            if (b.size() > 6 && (b.compare(0, 6, "GIF87a", 6) == 0 || b.compare(0, 6, "GIF89a", 6) == 0)) {
                return "image/gif";
            }
            return "";
        }

#if defined(P2P_USE_LIBAV)
        struct LibavDeadline { Clock::time_point until; };

        int libavInterrupted(void *opaque) {
            const auto *deadline = static_cast<const LibavDeadline *>(opaque);
            return deadline == nullptr || Clock::now() >= deadline->until ? 1 : 0;
        }

        std::string libavError(int code) {
            char message[AV_ERROR_MAX_STRING_SIZE] = {};
            av_strerror(code, message, sizeof(message));
            return message;
        }

        std::string libavTag(AVDictionary *metadata, const char *key) {
            AVDictionaryEntry *entry = av_dict_get(metadata, key, nullptr, 0);
            return entry != nullptr ? entry->value : "";
        }

        // Match pPlay MediaProbe: open the same HTTP stream with libavformat, read
        // stream metadata, and keep the original attached-picture/attachment bytes.
        // attached_pic is already present in AVStream::attached_pic; Matroska artwork
        // is stored in AVCodecParameters::extradata.
        bool probeMediaWithLibav(const std::string &url, const std::string &headers,
                                 json &media, std::string &coverBytes,
                                 std::string &coverType, std::string &error) {
            AVFormatContext *context = avformat_alloc_context();
            if (context == nullptr) {
                error = "libavformat could not allocate a media context";
                return false;
            }
            LibavDeadline deadline{Clock::now() + std::chrono::seconds(30)};
            context->interrupt_callback.callback = libavInterrupted;
            context->interrupt_callback.opaque = &deadline;

            AVDictionary *options = nullptr;
            av_dict_set(&options, "headers", headers.c_str(), 0);
            av_dict_set(&options, "rw_timeout", "30000000", 0);
            av_dict_set(&options, "probesize", "2000000", 0);
            av_dict_set(&options, "analyzeduration", "1000000", 0);
            int result = avformat_open_input(&context, url.c_str(), nullptr, &options);
            av_dict_free(&options);
            if (result < 0 || context == nullptr) {
                error = "libavformat could not open this torrent file: " + libavError(result);
                if (context != nullptr) avformat_close_input(&context);
                return false;
            }

            std::vector<AVDictionary *> streamOptions(context->nb_streams, nullptr);
            for (AVDictionary *&option : streamOptions) av_dict_set(&option, "threads", "1", 0);
            result = avformat_find_stream_info(
                context, streamOptions.empty() ? nullptr : streamOptions.data());
            for (AVDictionary *&option : streamOptions) av_dict_free(&option);
            if (result < 0) {
                error = "libavformat could not read media streams: " + libavError(result);
                avformat_close_input(&context);
                return false;
            }

            media = json::object();
            media["known"] = true;
            std::string formatName = context->iformat != nullptr ? context->iformat->name : "";
            const size_t comma = formatName.find(',');
            if (comma != std::string::npos) formatName.resize(comma);
            media["format"] = formatName == "matroska" ? "mkv" :
                              formatName == "mov" ? "mp4" : formatName;
            media["duration"] = context->duration > 0
                ? static_cast<int64_t>(context->duration / AV_TIME_BASE) : 0;

            for (const char *name : {"title", "artist", "album", "date", "genre"}) {
                std::string value = libavTag(context->metadata, name);
                if (value.empty() && std::string(name) == "date")
                    value = libavTag(context->metadata, "year");
                for (unsigned int i = 0; value.empty() && i < context->nb_streams; ++i) {
                    AVStream *stream = context->streams[i];
                    if (stream->codecpar->codec_type == AVMEDIA_TYPE_AUDIO) {
                        value = libavTag(stream->metadata, name);
                        if (value.empty() && std::string(name) == "date")
                            value = libavTag(stream->metadata, "year");
                    }
                }
                media[name] = value;
            }

            media["videos"] = json::array();
            media["audios"] = json::array();
            media["subtitles"] = json::array();
            int videoId = 0, audioId = 0, subtitleId = 0;

            // Same selection as pPlay Cover::save(): attached_pic first, preferring
            // a filename containing "cover"; an image/* Matroska attachment is used
            // only when there is no attached picture.
            const uint8_t *pictureData = nullptr;
            int pictureSize = 0;
            bool namedCover = false;

            for (unsigned int i = 0; i < context->nb_streams; ++i) {
                AVStream *stream = context->streams[i];
                AVCodecParameters *parameters = stream->codecpar;
                const std::string title = libavTag(stream->metadata, "title");
                const std::string language = libavTag(stream->metadata, "language");
                const std::string mime = lower(libavTag(stream->metadata, "mimetype"));
                const bool attachedPicture =
                    (stream->disposition & AV_DISPOSITION_ATTACHED_PIC) != 0;
                const bool imageAttachment =
                    parameters->codec_type == AVMEDIA_TYPE_ATTACHMENT &&
                    mime.rfind("image/", 0) == 0;

                if (attachedPicture && stream->attached_pic.size > 0 &&
                    stream->attached_pic.data != nullptr) {
                    AVDictionaryEntry *filename =
                        av_dict_get(stream->metadata, "filename", nullptr, 0);
                    const bool coverName =
                        filename != nullptr && std::strstr(filename->value, "cover") != nullptr;
                    if (pictureData == nullptr || (coverName && !namedCover)) {
                        pictureData = stream->attached_pic.data;
                        pictureSize = stream->attached_pic.size;
                        namedCover = coverName;
                    }
                } else if (parameters->codec_type == AVMEDIA_TYPE_ATTACHMENT &&
                           parameters->extradata_size > 0 &&
                           parameters->extradata != nullptr && pictureData == nullptr &&
                           mime.rfind("image/", 0) == 0) {
                    pictureData = parameters->extradata;
                    pictureSize = parameters->extradata_size;
                }

                const int codecType = parameters->codec_type;
                const bool isVideo = codecType == AVMEDIA_TYPE_VIDEO || imageAttachment;
                const bool isAudio = codecType == AVMEDIA_TYPE_AUDIO;
                const bool isSubtitle = codecType == AVMEDIA_TYPE_SUBTITLE;
                if (!isVideo && !isAudio && !isSubtitle) continue;

                const char *codecName = avcodec_get_name(parameters->codec_id);
                int64_t bitRate = parameters->bit_rate;
                if (bitRate <= 0) {
                    AVDictionaryEntry *bps =
                        av_dict_get(stream->metadata, "BPS", nullptr, AV_DICT_IGNORE_SUFFIX);
                    if (bps != nullptr) bitRate = std::atoll(bps->value);
                }
                AVRational rate = stream->avg_frame_rate.num > 0
                    ? stream->avg_frame_rate : stream->r_frame_rate;
                const double fps = rate.num > 0 && rate.den > 0 &&
                    !(attachedPicture || imageAttachment) ? av_q2d(rate) : 0.0;

                int channels = 0;
                char layout[64] = {};
#if LIBAVUTIL_VERSION_INT >= AV_VERSION_INT(57, 28, 100)
                channels = parameters->ch_layout.nb_channels;
                av_channel_layout_describe(&parameters->ch_layout, layout, sizeof(layout));
#else
                channels = parameters->channels;
                av_get_channel_layout_string(layout, sizeof(layout),
                                             parameters->channels, parameters->channel_layout);
#endif
                const std::string trackType = isVideo ? "video" : isAudio ? "audio" : "subtitle";
                const int trackId = isVideo ? ++videoId : isAudio ? ++audioId : ++subtitleId;
                json track = {
                    {"type", trackType}, {"id", trackId},
                    {"codec", codecName != nullptr ? codecName : ""},
                    {"title", title}, {"language", language}, {"bit_rate", bitRate},
                    {"default", (stream->disposition & AV_DISPOSITION_DEFAULT) != 0},
                    {"forced", (stream->disposition & AV_DISPOSITION_FORCED) != 0},
                    {"width", parameters->width}, {"height", parameters->height}, {"fps", fps},
                    {"channels", channels}, {"sample_rate", parameters->sample_rate},
                    {"layout", layout}, {"albumart", attachedPicture || imageAttachment}
                };
                if (isVideo) media["videos"].push_back(std::move(track));
                else if (isAudio) media["audios"].push_back(std::move(track));
                else media["subtitles"].push_back(std::move(track));
            }

            if (videoId + audioId + subtitleId == 0) {
                error = "no playable media streams were found";
                avformat_close_input(&context);
                return false;
            }

            coverBytes.clear();
            coverType.clear();
            if (pictureData != nullptr && pictureSize > 0 &&
                static_cast<size_t>(pictureSize) <= kMaxCoverBytes) {
                coverBytes.assign(reinterpret_cast<const char *>(pictureData),
                                  static_cast<size_t>(pictureSize));
                coverType = imageType(coverBytes);
                if (coverType.empty()) coverBytes.clear();
            }
            avformat_close_input(&context);
            return true;
        }
#endif

        // how much a file name looks like the poster of the release; 0: not a candidate
        int coverNameScore(const std::string &path) {
            const std::string name = lower(baseName(path));
            const size_t dot = name.rfind('.');
            const std::string stem = dot == std::string::npos ? name : name.substr(0, dot);
            const std::string ext = dot == std::string::npos ? "" : name.substr(dot + 1);
            if (ext != "jpg" && ext != "jpeg" && ext != "png" && ext != "webp" && ext != "gif") return 0;
            if (stem == "poster") return 100;
            if (stem == "cover") return 95;
            if (stem == "folder") return 90;
            if (stem == "front") return 85;
            if (stem == "fanart" || stem == "backdrop") return 80;
            if (stem == "thumb" || stem == "thumbnail") return 70;
            if (stem.rfind("poster", 0) == 0 || stem.rfind("cover", 0) == 0) return 60;
            // any other picture of the release: after the named ones, the smallest first
            return 10;
        }

        bool isVideoName(const std::string &path) {
            const std::string name = lower(baseName(path));
            const size_t dot = name.rfind('.');
            const std::string ext = dot == std::string::npos ? "" : name.substr(dot + 1);
            return ext == "mkv" || ext == "mp4" || ext == "m4v" || ext == "avi" || ext == "ts" ||
                   ext == "mts" || ext == "m2ts" || ext == "mov" || ext == "wmv" || ext == "mpg" ||
                   ext == "mpeg" || ext == "webm" || ext == "flv" || ext == "ogv" || ext == "3gp" ||
                   ext == "mxf" || ext == "mjpeg" || ext == "y4m";
        }

        bool isAudioName(const std::string &path) {
            const std::string name = lower(baseName(path));
            const size_t dot = name.rfind('.');
            const std::string ext = dot == std::string::npos ? "" : name.substr(dot + 1);
            return ext == "mp3" || ext == "mp2" || ext == "mpa" || ext == "aac" || ext == "adts" ||
                   ext == "m4a" || ext == "m4b" || ext == "m4p" || ext == "flac" || ext == "ogg" ||
                   ext == "oga" || ext == "opus" || ext == "wav" || ext == "wave" || ext == "wma" ||
                   ext == "ape" || ext == "mpc" || ext == "tak" || ext == "tta" || ext == "wv" ||
                   ext == "alac" || ext == "amr" || ext == "ac3" || ext == "eac3" || ext == "dts" ||
                   ext == "aif" || ext == "aiff" || ext == "caf" || ext == "au" || ext == "ra" ||
                   ext == "rm" || ext == "spx" || ext == "mka";
        }

        std::string coverPath(const std::string &dataDir, const std::string &hash) {
            return dataDir + "/covers/" + lower(hash);
        }

        std::string randomToken() {
            std::random_device device;
            std::mt19937_64 engine((static_cast<uint64_t>(device()) << 32) ^ device() ^
                                   static_cast<uint64_t>(std::chrono::high_resolution_clock::now()
                                                                 .time_since_epoch().count()));
            static const char *digits = "0123456789abcdef";
            std::string out;
            for (int i = 0; i < 32; i++) {
                out += digits[engine() & 15];
                out += digits[(engine() >> 8) & 15];
            }
            return out;
        }

        bool fileExists(const std::string &path) {
            struct stat st{};
            return stat(path.c_str(), &st) == 0 && S_ISREG(st.st_mode);
        }

        bool readWhole(const std::string &path, std::string &out) {
            std::ifstream in(path, std::ios::binary);
            if (!in) return false;
            std::stringstream ss;
            ss << in.rdbuf();
            out = ss.str();
            return true;
        }

        bool currentNegativeCoverCache(const std::string &path) {
            std::string text;
            if (!readWhole(path, text)) return false;
            const json cached = json::parse(text, nullptr, false);
            if (!cached.is_object()) return false;
            const auto version = cached.find("extractor_version");
            return version != cached.end() && version->is_number_integer() &&
                   version->get<int>() == kCoverExtractionVersion;
        }

        bool writeWhole(const std::string &path, const std::string &data) {
            const std::string tmp = path + ".tmp";
            FILE *f = std::fopen(tmp.c_str(), "wb");
            if (f == nullptr) return false;
            const bool written = std::fwrite(data.data(), 1, data.size(), f) == data.size();
            const bool closed = std::fclose(f) == 0;
            if (!written || !closed || std::rename(tmp.c_str(), path.c_str()) != 0) {
                std::remove(tmp.c_str());
                return false;
            }
            return true;
        }

        int64_t jsonTimestamp(const json &value, const char *key) {
            if (!value.is_object() || !value.contains(key) || !value[key].is_number_integer()) return 0;
            return value[key].get<int64_t>();
        }

        // pPlay's poster cache follows the same last-use policy. Keep writes bounded:
        // a frequently displayed poster updates its metadata at most once per day.
        void touchCacheRecord(const std::string &path) {
            std::string text;
            if (!readWhole(path, text)) return;
            json metadata = json::parse(text, nullptr, false);
            if (!metadata.is_object()) return;
            const int64_t now = static_cast<int64_t>(time(nullptr));
            const bool hasLastUse = metadata.contains("last_use") && metadata["last_use"].is_number_integer() &&
                                    metadata["last_use"].get<int64_t>() > 0;
            int64_t last = hasLastUse ? jsonTimestamp(metadata, "last_use") : jsonTimestamp(metadata, "at");
            if (last <= 0) {
                struct stat st{};
                if (stat(path.c_str(), &st) == 0) last = static_cast<int64_t>(st.st_mtime);
            }
            if (!hasLastUse || last <= 0 || now - last >= kCoverAccessWriteInterval) {
                metadata["last_use"] = now;
                if (!metadata.contains("at")) metadata["at"] = now;
                writeWhole(path, metadata.dump());
            }
            // Preserve precise idle-TTL semantics without rewriting metadata on every hit.
            const struct utimbuf times {static_cast<time_t>(now), static_cast<time_t>(now)};
            utime(path.c_str(), &times);
        }

        bool isCoverCacheKey(const std::string &name) {
            const size_t hashSize = name.size() >= 40 && name.compare(40, 2, "-f") == 0 ? 40 :
                                    name.size() >= 64 && name.compare(64, 2, "-f") == 0 ? 64 : name.size();
            if ((hashSize != 40 && hashSize != 64) ||
                !std::all_of(name.begin(), name.begin() + static_cast<std::ptrdiff_t>(hashSize),
                             [](unsigned char ch) { return std::isxdigit(ch) != 0; })) return false;
            if (name.size() == hashSize) return true;
            if (name.size() <= hashSize + 2 || name.compare(hashSize, 2, "-f") != 0) return false;
            return std::all_of(name.begin() + static_cast<std::ptrdiff_t>(hashSize + 2), name.end(),
                               [](unsigned char ch) { return std::isdigit(ch) != 0; });
        }

        std::string torrentHashFromCacheKey(const std::string &key) {
            if (key.size() >= 42 && key.compare(40, 2, "-f") == 0) return key.substr(0, 40);
            if (key.size() >= 66 && key.compare(64, 2, "-f") == 0) return key.substr(0, 64);
            return key;
        }

        void makeDirs(const std::string &path) {
            for (size_t i = 1; i <= path.size(); i++) {
                if (i == path.size() || path[i] == '/') {
                    const std::string part = path.substr(0, i);
                    if (!part.empty()) ::mkdir(part.c_str(), 0700);
                }
            }
        }

        bool onPath(const std::string &name) {
            const char *env = getenv("PATH");
            if (env == nullptr) return false;
            const std::string paths(env);
            size_t pos = 0;
            while (pos <= paths.size()) {
                size_t end = paths.find(':', pos);
                if (end == std::string::npos) end = paths.size();
                const std::string dir = paths.substr(pos, end - pos);
                if (!dir.empty() && fileExists(dir + "/" + name)) return true;
                pos = end + 1;
            }
            return false;
        }

#if defined(__linux__) || defined(__ANDROID__)
        // ffmpeg with a deadline; true when it ran and exited well (the caller checks the file)
        bool runFfmpeg(const std::vector<std::string> &args, int timeoutSeconds) {
            std::vector<char *> argv;
            argv.reserve(args.size() + 1);
            for (const std::string &arg : args) argv.push_back(const_cast<char *>(arg.c_str()));
            argv.push_back(nullptr);
            const pid_t pid = fork();
            if (pid < 0) return false;
            if (pid == 0) {
                const int devnull = open("/dev/null", O_RDWR);
                if (devnull >= 0) {
                    dup2(devnull, STDIN_FILENO);
                    dup2(devnull, STDOUT_FILENO);
                    dup2(devnull, STDERR_FILENO);
                    if (devnull > STDERR_FILENO) close(devnull);
                }
                execvp(argv[0], argv.data());
                _exit(127);
            }
            const auto until = Clock::now() + std::chrono::seconds(timeoutSeconds);
            int status = 0;
            while (Clock::now() < until) {
                const pid_t done = waitpid(pid, &status, WNOHANG);
                if (done == pid) return WIFEXITED(status) && WEXITSTATUS(status) == 0;
                if (done < 0) return false;
                std::this_thread::sleep_for(std::chrono::milliseconds(50));
            }
            kill(pid, SIGKILL);
            waitpid(pid, &status, 0);
            return false;
        }
#if !defined(P2P_USE_LIBAV)
        // ffprobe writes a small JSON stream inventory to a private temporary file.
        bool runFfprobe(const std::vector<std::string> &args, const std::string &outputPath, int timeoutSeconds) {
            std::vector<char *> argv;
            argv.reserve(args.size() + 1);
            for (const std::string &arg : args) argv.push_back(const_cast<char *>(arg.c_str()));
            argv.push_back(nullptr);
            const pid_t pid = fork();
            if (pid < 0) return false;
            if (pid == 0) {
                const int output = open(outputPath.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0600);
                if (output < 0) _exit(127);
                dup2(output, STDOUT_FILENO);
                close(output);
                const int devnull = open("/dev/null", O_RDWR);
                if (devnull >= 0) {
                    dup2(devnull, STDIN_FILENO);
                    dup2(devnull, STDERR_FILENO);
                    if (devnull > STDERR_FILENO) close(devnull);
                }
                execvp(argv[0], argv.data());
                _exit(127);
            }
            const auto until = Clock::now() + std::chrono::seconds(timeoutSeconds);
            int status = 0;
            while (Clock::now() < until) {
                const pid_t done = waitpid(pid, &status, WNOHANG);
                if (done == pid) return WIFEXITED(status) && WEXITSTATUS(status) == 0;
                if (done < 0) return false;
                std::this_thread::sleep_for(std::chrono::milliseconds(50));
            }
            kill(pid, SIGKILL);
            waitpid(pid, &status, 0);
            return false;
        }
#endif
#else
        // no external binaries in the console packages this core is built into
        bool runFfmpeg(const std::vector<std::string> &, int) { return false; }
#if !defined(P2P_USE_LIBAV)
        bool runFfprobe(const std::vector<std::string> &, const std::string &, int) { return false; }
#endif
#endif

#if !defined(P2P_USE_LIBAV)
    // Matroska image attachments are codec extradata, not video packets. ffmpeg's
    // -dump_attachment is the supported way to read them; attached_pic video streams
    // continue through the ordinary mapped-stream extraction path.
    bool extractAttachmentImage(const std::string &url, const std::string &headers, int attachmentOrdinal,
                                const std::string &attachmentPath, const std::string &scaledPath,
                                std::string &bytes, std::string &type) {
        if (attachmentOrdinal < 0) return false;
        std::remove(attachmentPath.c_str());
        std::remove(scaledPath.c_str());
        const std::vector<std::string> dump = {
            "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
            "-dump_attachment:t:" + std::to_string(attachmentOrdinal), attachmentPath,
            "-headers", headers, "-i", url, "-f", "null", "-"
        };
        if (!runFfmpeg(dump, kFfmpegTimeout)) {
            std::remove(attachmentPath.c_str());
            return false;
        }
        struct stat attachmentStat{};
        if (stat(attachmentPath.c_str(), &attachmentStat) != 0 ||
            attachmentStat.st_size <= 0 || attachmentStat.st_size > kMaxCoverSourceBytes) {
            std::remove(attachmentPath.c_str());
            return false;
        }
        std::string image;
        if (!readWhole(attachmentPath, image)) {
            std::remove(attachmentPath.c_str());
            return false;
        }
        std::string kind = imageType(image);
        if (kind.empty()) {
            std::remove(attachmentPath.c_str());
            return false;
        }
        if (image.size() > kMaxCoverBytes) {
            const std::vector<std::string> convert = {
                "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", attachmentPath,
                "-frames:v", "1", "-vf", "scale=480:-2", "-f", "image2", scaledPath
            };
            image.clear();
            if (!runFfmpeg(convert, kFfmpegTimeout) || !readWhole(scaledPath, image)) {
                std::remove(attachmentPath.c_str());
                std::remove(scaledPath.c_str());
                return false;
            }
            kind = imageType(image);
        }
        std::remove(attachmentPath.c_str());
        std::remove(scaledPath.c_str());
        if (kind.empty() || image.empty() || image.size() > kMaxCoverBytes) return false;
        bytes = std::move(image);
        type = std::move(kind);
        return true;
    }
#endif
    }

    // the per-run token the core's own ffmpeg presents on the stream route (127.0.0.1 only)
    void Core::coverInit() {
        m_internalToken = randomToken();
    }

    void Core::coverRequest(const std::string &hashIn) {
        const std::string hash = lower(hashIn);
        if (hash.empty()) return;
        {
            std::lock_guard<std::mutex> lock(m_coverMutex);
            if (m_coverQueued.count(hash) != 0 || m_coverQueue.size() >= kCoverQueueLimit) return;
            m_coverQueued.insert(hash);
            m_coverQueue.push_back(hash);
        }
        m_coverChanged.notify_all();
    }


    bool Core::metadataRequest(const std::string &hashIn) {
        const std::string hash = lower(hashIn);
        if (hash.empty()) return false;
        {
            std::lock_guard<std::mutex> lock(m_coverMutex);
            // Do not queue duplicate forced work while this infohash is already being
            // processed. A queued ordinary cover request can be upgraded in place.
            if (m_metadataRunning.count(hash) != 0) return true;
            if (m_coverQueued.count(hash) == 0 && m_coverQueue.size() >= kCoverQueueLimit) {
                return false;
            }
            m_metadataForced.insert(hash);
            if (m_coverQueued.count(hash) == 0) {
                m_coverQueued.insert(hash);
                m_coverQueue.push_back(hash);
            }
        }
        m_coverChanged.notify_all();
        return true;
    }

    bool Core::refreshProviderMetadata(const TorrentPtr &torrent, bool force, std::string *errorOut) {
        if (!torrent) return false;
        expirePreviewLeases();
        TorrentRecord record;
        bool libraryOwner = false;
        bool previewOwner = false;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            record = torrent->rec;
            libraryOwner = !record.users.empty();
            previewOwner = !torrent->previewUsers.empty();
        }
        if (!CoverPolicy::allowsProviderLookup(libraryOwner, previewOwner)) return false;
        const int64_t systemNow = static_cast<int64_t>(time(nullptr));
        const int64_t now = force ? std::max(systemNow, record.metadataUpdated + 1) : systemNow;
        const int64_t kMetadataTtl = static_cast<int64_t>(m_settings.cacheTtlDays) * 24 * 60 * 60;
        if (!force && record.metadataUpdated > 0 && now - record.metadataUpdated < kMetadataTtl)
            return true;

        ProviderMetadata::LookupResult lookup;
        std::string fetchError;
        const bool receivedData = ProviderMetadata::lookup(
            record.tags,
            [this](const std::string &url, size_t maxBytes, std::string &bytes,
                   std::string &type, std::string &error) {
                return fetchUrl(url, maxBytes, bytes, type, error);
            },
            lookup, &fetchError);
        if (!receivedData && fetchError.empty()) return false;

        double imdbRating = record.imdbRating;
        int64_t imdbVotes = record.imdbVotes;
        double kpRating = record.kinopoiskRating;
        int64_t kpVotes = record.kinopoiskVotes;
        if (lookup.imdbRating > 0.0) { imdbRating = lookup.imdbRating; imdbVotes = lookup.imdbVotes; }
        if (lookup.kinopoiskRating > 0.0) { kpRating = lookup.kinopoiskRating; kpVotes = lookup.kinopoiskVotes; }
        std::string posterUrl = lookup.posterUrl;
        std::string metadataTitle = lookup.originalTitle;

        bool posterStored = false;
        if (record.poster.empty() && !posterUrl.empty()) {
            std::string imageBytes, imageType, posterError;
            if (coverFetchUrl(posterUrl, imageBytes, imageType, posterError)) {
                expirePreviewLeases();
                std::lock_guard<std::mutex> lock(m_mutex);
                const bool stillOwned = !torrent->rec.users.empty() || !torrent->previewUsers.empty();
                if (torrent->rec.poster.empty() && stillOwned)
                    posterStored = coverStore(record.hash, imageBytes, "provider", posterError);
            }
        }

        // Provider HTTP may take seconds; recheck the preview TTL before accepting its result.
        expirePreviewLeases();
        bool changed = false;
        bool persistMetadata = false;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            persistMetadata = !torrent->rec.users.empty();
            const bool stillOwned = persistMetadata || !torrent->previewUsers.empty();
            if (!stillOwned) return posterStored;
            if (imdbRating > 0.0 && torrent->rec.imdbRating != imdbRating) {
                torrent->rec.imdbRating = imdbRating;
                torrent->rec.imdbVotes = imdbVotes;
                changed = true;
            }
            if (kpRating > 0.0 && torrent->rec.kinopoiskRating != kpRating) {
                torrent->rec.kinopoiskRating = kpRating;
                torrent->rec.kinopoiskVotes = kpVotes;
                changed = true;
            }
            if (torrent->rec.originalTitle.empty() && !metadataTitle.empty()) {
                torrent->rec.originalTitle = metadataTitle;
                changed = true;
            }
            if (receivedData) {
                torrent->rec.metadataUpdated = now;
                changed = true;
            }
        }
        // Preview metadata lives only for the volatile preview session; it must never
        // create/update a persistent TorrentRecord or an entry in the user's library.
        if (changed && persistMetadata) save(torrent);
        if (errorOut && !receivedData && !fetchError.empty()) *errorOut = fetchError;
        return receivedData || posterStored;
    }

    bool Core::coverInfo(const std::string &hash, std::string &source) {
        std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
        const std::string base = coverPath(m_store.dir(), hash);
        std::string meta;
        if (!fileExists(base + ".img") || !readWhole(base + ".json", meta)) return false;
        const json j = json::parse(meta, nullptr, false);
        if (!j.is_object()) return false;
        source = j.value("source", std::string());
        touchCacheRecord(base + ".json");
        return true;
    }

    bool Core::coverRead(const std::string &hash, std::string &bytes, std::string &type, std::string &source) {
        std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
        const std::string base = coverPath(m_store.dir(), hash);
        std::string meta;
        if (!readWhole(base + ".json", meta)) return false;
        const json j = json::parse(meta, nullptr, false);
        if (!j.is_object()) return false;
        if (!readWhole(base + ".img", bytes) || bytes.empty()) return false;
        type = j.value("type", std::string("application/octet-stream"));
        source = j.value("source", std::string());
        touchCacheRecord(base + ".json");
        return true;
    }

    bool Core::providerMetadataRead(const std::string &hash, json &metadata) {
        std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
        const std::string base = coverPath(m_store.dir(), hash);
        std::string text;
        if (!readWhole(base + ".json", text)) return false;
        json stored = json::parse(text, nullptr, false);
        if (!stored.is_object() || !stored.value("provider_metadata", json()).is_object()) return false;

        const int64_t now = static_cast<int64_t>(time(nullptr));
        const int64_t lastUse = CoverCacheCleanup::lastAccess(base);
        const int64_t cacheTtl = static_cast<int64_t>(m_settings.cacheTtlDays) * 24 * 60 * 60;
        if (CoverPolicy::expired(now, lastUse, cacheTtl)) {
            stored.erase("provider_metadata");
            if (fileExists(base + ".img")) writeWhole(base + ".json", stored.dump());
            else std::remove((base + ".json").c_str());
            return false;
        }
        metadata = stored["provider_metadata"];
        touchCacheRecord(base + ".json");
        return true;
    }

    bool Core::providerMetadataStore(const std::string &hash, const json &metadata, std::string &error) {
        error.clear();
        if (!metadata.is_object()) {
            error = "provider metadata must be a JSON object";
            return false;
        }
        std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
        const std::string base = coverPath(m_store.dir(), hash);
        const size_t slash = base.rfind('/');
        if (slash == std::string::npos) {
            error = "cannot determine provider metadata directory";
            return false;
        }
        makeDirs(base.substr(0, slash));
        std::string text;
        json stored = json::object();
        if (readWhole(base + ".json", text)) {
            json previous = json::parse(text, nullptr, false);
            if (previous.is_object()) stored = std::move(previous);
        }
        const int64_t now = static_cast<int64_t>(time(nullptr));
        stored["provider_metadata"] = metadata;
        if (!stored.contains("at")) stored["at"] = now;
        stored["last_use"] = now;
        if (!writeWhole(base + ".json", stored.dump())) {
            error = "cannot save provider metadata on the P2Play server";
            return false;
        }
        return true;
    }

    void Core::providerMetadataForget(const std::string &hash) {
        std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
        const std::string base = coverPath(m_store.dir(), hash);
        std::string text;
        if (!readWhole(base + ".json", text)) return;
        json stored = json::parse(text, nullptr, false);
        if (!stored.is_object() || !stored.contains("provider_metadata")) return;
        stored.erase("provider_metadata");
        if (!fileExists(base + ".img") && stored.size() <= 2) {
            std::remove((base + ".json").c_str());
        } else {
            writeWhole(base + ".json", stored.dump());
        }
    }

    // Keep the lock order shared with coverCleanup(): probe slot, then cache.
    void Core::fileMediaForget(const std::string &hash, int fileIndex) {
        if (fileIndex < 0) return;
        const std::string key = lower(hash) + "-f" + std::to_string(fileIndex);
        std::lock_guard<std::mutex> probeLock(g_fileProbeMutex);
        std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
        const std::string base = coverPath(m_store.dir(), key);
        for (const char *suffix : {
                 ".img", ".json", ".none", ".img.tmp", ".json.tmp", ".none.tmp",
                 ".probe.jpg", ".probe.json", ".probe.jpg.attachment",
                 ".probe.jpg.tmp", ".probe.json.tmp", ".probe.jpg.attachment.tmp"}) {
            std::remove((base + suffix).c_str());
        }
    }


    bool Core::fileMediaRead(const std::string &hash, int fileIndex, json &media,
                             bool *hasCover, std::string *source) {
        if (fileIndex < 0) return false;
        const std::string key = lower(hash) + "-f" + std::to_string(fileIndex);
        std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
        const std::string base = coverPath(m_store.dir(), key);
        const int64_t now = static_cast<int64_t>(time(nullptr));
        const int64_t cacheTtl = static_cast<int64_t>(m_settings.cacheTtlDays) * 24 * 60 * 60;
        if (CoverPolicy::expired(now, CoverCacheCleanup::lastAccess(base), cacheTtl)) {
            std::remove((base + ".img").c_str());
            std::remove((base + ".json").c_str());
            std::remove((base + ".none").c_str());
            return false;
        }
        std::string text;
        if (!readWhole(base + ".json", text)) return false;
        const json metadata = json::parse(text, nullptr, false);
        if (!metadata.is_object() || !metadata.contains("media") || !metadata["media"].is_object()) return false;
        const auto version = metadata.find("probe_version");
        if (version == metadata.end() || !version->is_number_integer() ||
            version->get<int>() != kFileMediaProbeCacheVersion) {
            // A previous probe may have cached "no artwork" under the narrower search
            // rules. Discard both the positive and negative result and probe this file again.
            std::remove((base + ".img").c_str());
            std::remove((base + ".json").c_str());
            return false;
        }
        media = metadata["media"];
        if (hasCover) *hasCover = fileExists(base + ".img");
        if (source) *source = metadata.value("source", std::string());
        touchCacheRecord(base + ".json");
        return true;
    }

    bool Core::probeFileMedia(const TorrentPtr &torrent, const FileInfo &file, int fileIndex,
                              json &media, bool *hasCover, std::string &error) {
        if (!torrent || fileIndex < 0) {
            error = "invalid torrent file index";
            return false;
        }
        if (fileMediaRead(torrent->rec.hash, fileIndex, media, hasCover)) return true;
        std::lock_guard<std::mutex> probeLock(g_fileProbeMutex);
        // A concurrent request may have completed while this request waited for the
        // single-flight probe slot; reuse its cache rather than scanning the file twice.
        if (fileMediaRead(torrent->rec.hash, fileIndex, media, hasCover)) return true;

        bool active = false;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            active = torrent->active && torrent->gotInfo;
        }
        if (!active) {
            error = "torrent metadata is not ready";
            return false;
        }
        if (m_http.port() == 0 || m_internalToken.empty()) {
            error = "media probing needs the HTTP server";
            return false;
        }
#if !defined(P2P_USE_LIBAV)
        if (!onPath("ffprobe")) {
            error = "ffprobe is not on PATH";
            return false;
        }
#endif

        const std::string hash = lower(torrent->rec.hash);
        const std::string key = hash + "-f" + std::to_string(fileIndex);
        const std::string base = coverPath(m_store.dir(), key);
        makeDirs(base.substr(0, base.rfind('/')));
#if !defined(P2P_USE_LIBAV)
        const std::string probeOut = base + ".probe.json";
        const std::string coverOut = base + ".probe.jpg";
#endif
        const std::string url = "http://127.0.0.1:" + std::to_string(m_http.port()) + m_config.httpPrefix +
                                "/api/v1/torrents/" + hash + "/files/" + std::to_string(fileIndex) + "/stream";
        const std::string headers = "X-P2Play-Internal: " + m_internalToken + "\r\n";
        std::string coverBytes, coverType, source;
#if defined(P2P_USE_LIBAV)
        if (!probeMediaWithLibav(url, headers, media, coverBytes, coverType, error)) return false;
        if (!coverBytes.empty() && !coverType.empty())
            source = "embedded:" + baseName(file.path);
#else
        const std::vector<std::string> args = {
            "ffprobe", "-v", "error", "-show_format", "-show_streams",
            "-show_entries",
            "format=duration,format_name:format_tags=title,artist,album,date,year,genre:"
            "stream=index,codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,bit_rate,"
            "channels,sample_rate,channel_layout:stream_tags=title,language,mimetype,filename:"
            "stream_disposition=default,forced,attached_pic",
            "-of", "json", "-headers", headers, url
        };
        std::remove(probeOut.c_str());
        if (!runFfprobe(args, probeOut, kFfmpegTimeout)) {
            std::remove(probeOut.c_str());
            error = "ffprobe could not read this torrent file";
            return false;
        }
        std::string text;
        if (!readWhole(probeOut, text)) {
            std::remove(probeOut.c_str());
            error = "ffprobe returned no media data";
            return false;
        }
        std::remove(probeOut.c_str());
        const json raw = json::parse(text, nullptr, false);
        if (!raw.is_object()) {
            error = "ffprobe returned invalid media data";
            return false;
        }
        auto number = [](const json &value, double fallback = 0.0) {
            if (value.is_number()) return value.get<double>();
            if (value.is_string()) {
                try { return std::stod(value.get<std::string>()); } catch (...) {}
            }
            return fallback;
        };
        auto integer = [](const json &value, int64_t fallback = 0) {
            if (value.is_number_integer()) return value.get<int64_t>();
            if (value.is_string()) {
                try { return static_cast<int64_t>(std::stoll(value.get<std::string>())); } catch (...) {}
            }
            return fallback;
        };
        auto rational = [&](const json &value) {
            if (!value.is_string()) return 0.0;
            const std::string s = value.get<std::string>();
            const size_t slash = s.find('/');
            if (slash == std::string::npos) return number(value);
            const double n = number(json(s.substr(0, slash)));
            const double d = number(json(s.substr(slash + 1)));
            return d > 0.0 ? n / d : 0.0;
        };
        auto tagValue = [](const json &tags, const char *name) {
            if (!tags.is_object()) return std::string();
            const auto it = tags.find(name);
            return it != tags.end() && it->is_string() ? it->get<std::string>() : std::string();
        };
        auto enabled = [](const json &value) {
            if (value.is_boolean()) return value.get<bool>();
            if (value.is_number_integer()) return value.get<int64_t>() != 0;
            if (value.is_string()) return value.get<std::string>() == "1" ||
                                           value.get<std::string>() == "true";
            return false;
        };

        media = json::object();
        media["known"] = true;
        const json format = raw.value("format", json::object());
        media["format"] = format.value("format_name", std::string());
        if (media["format"].is_string()) {
            std::string formatName = media["format"].get<std::string>();
            const size_t comma = formatName.find(',');
            if (comma != std::string::npos) formatName.resize(comma);
            media["format"] = formatName == "matroska" ? "mkv" : formatName == "mov" ? "mp4" : formatName;
        }
        media["duration"] = static_cast<int64_t>(std::max(0.0, number(format.value("duration", json()))));
        const json formatTags = format.value("tags", json::object());
        for (const char *name : {"title", "artist", "album", "date", "genre"}) {
            std::string value = tagValue(formatTags, name);
            if (value.empty() && std::string(name) == "date") value = tagValue(formatTags, "year");
            if (value.empty()) {
                for (const auto &stream : raw.value("streams", json::array())) {
                    if (value.empty() && stream.is_object() && stream.value("codec_type", std::string()) == "audio")
                        value = tagValue(stream.value("tags", json::object()), name);
                }
            }
            media[name] = value;
        }
        media["videos"] = json::array();
        media["audios"] = json::array();
        media["subtitles"] = json::array();
        int videoId = 0, audioId = 0, subtitleId = 0;
        struct EmbeddedCandidate {
            int streamIndex = -1;
            int attachmentOrdinal = -1;
            bool attachment = false;
            int priority = 0;
        };
        std::vector<EmbeddedCandidate> embeddedCandidates;
        int attachmentOrdinal = 0;
        const json streams = raw.value("streams", json::array());
        if (!streams.is_array()) {
            error = "ffprobe returned no stream list";
            return false;
        }
        for (const auto &stream : streams) {
            if (!stream.is_object()) continue;
            const std::string type = stream.value("codec_type", std::string());
            const int thisAttachmentOrdinal = type == "attachment" ? attachmentOrdinal++ : -1;
            const json disposition = stream.value("disposition", json::object());
            const json tags = stream.value("tags", json::object());
            const bool attached = enabled(disposition.value("attached_pic", json(false)));
            const std::string mime = lower(tagValue(tags, "mimetype"));
            const bool imageAttachment = type == "attachment" && mime.rfind("image/", 0) == 0;
            if ((attached && type == "video") || imageAttachment) {
                const int streamIndex = static_cast<int>(integer(stream.value("index", json()), -1));
                if (streamIndex >= 0) {
                    const std::string filename = lower(tagValue(tags, "filename"));
                    const std::string title = lower(tagValue(tags, "title"));
                    int priority = 0;
                    if (filename.find("cover") != std::string::npos ||
                        title.find("cover") != std::string::npos ||
                        filename.find("poster") != std::string::npos ||
                        title.find("poster") != std::string::npos) {
                        priority = 100;
                    } else if (filename.find("front") != std::string::npos ||
                               title.find("front") != std::string::npos) {
                        priority = 80;
                    }
                    embeddedCandidates.push_back({
                        streamIndex, imageAttachment ? thisAttachmentOrdinal : -1,
                        imageAttachment, priority
                    });
                }
            }

            json track = {
                {"type", type}, {"codec", stream.value("codec_name", std::string())},
                {"title", tagValue(tags, "title")}, {"language", tagValue(tags, "language")},
                {"bit_rate", integer(stream.value("bit_rate", json()))},
                {"default", enabled(disposition.value("default", json(false)))},
                {"forced", enabled(disposition.value("forced", json(false)))},
                {"width", stream.value("width", 0)}, {"height", stream.value("height", 0)},
                {"fps", rational(stream.value("avg_frame_rate", stream.value("r_frame_rate", json())))},
                {"channels", stream.value("channels", 0)},
                {"sample_rate", integer(stream.value("sample_rate", json()))},
                {"layout", stream.value("channel_layout", std::string())},
                {"albumart", attached || imageAttachment}
            };
            if (type == "video" || imageAttachment) {
                track["type"] = "video";
                track["id"] = ++videoId;
                media["videos"].push_back(track);
            } else if (type == "audio") {
                track["id"] = ++audioId;
                media["audios"].push_back(track);
            } else if (type == "subtitle") {
                track["id"] = ++subtitleId;
                media["subtitles"].push_back(track);
            }
        }
        if (videoId + audioId + subtitleId == 0) {
            error = "no playable media streams were found";
            return false;
        }

        std::stable_sort(embeddedCandidates.begin(), embeddedCandidates.end(),
                         [](const EmbeddedCandidate &a, const EmbeddedCandidate &b) {
                             return a.priority > b.priority;
                         });
        for (const EmbeddedCandidate &candidate : embeddedCandidates) {
            coverBytes.clear();
            coverType.clear();
            if (candidate.attachment) {
                if (extractAttachmentImage(url, headers, candidate.attachmentOrdinal,
                                           coverOut + ".attachment", coverOut, coverBytes, coverType)) {
                    break;
                }
            } else {
                std::remove(coverOut.c_str());
                const std::vector<std::string> extract = {
                    "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-headers", headers,
                    "-i", url, "-map", "0:" + std::to_string(candidate.streamIndex), "-frames:v", "1",
                    "-vf", "scale=480:-2", "-f", "image2", coverOut
                };
                std::string image;
                if (runFfmpeg(extract, kFfmpegTimeout) && readWhole(coverOut, image)) {
                    const std::string kind = imageType(image);
                    if (!kind.empty() && image.size() <= kMaxCoverBytes) {
                        coverBytes = std::move(image);
                        coverType = kind;
                        break;
                    }
                }
            }
        }
        if (!coverBytes.empty() && !coverType.empty())
            source = "embedded:" + baseName(file.path);
        std::remove(coverOut.c_str());
        std::remove((coverOut + ".attachment").c_str());
#endif
        const int64_t now = static_cast<int64_t>(time(nullptr));
        const json metadata = {
            {"probe_version", kFileMediaProbeCacheVersion},
            {"media", media}, {"source", source}, {"type", coverType},
            {"bytes", coverBytes.size()}, {"at", now}, {"last_use", now}
        };
        {
            std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
            if (!coverBytes.empty() && !writeWhole(base + ".img", coverBytes)) {
                error = "file cover cache is not writable";
                return false;
            }
            if (!writeWhole(base + ".json", metadata.dump())) {
                error = "file media cache is not writable";
                return false;
            }
            std::remove((base + ".none").c_str());
        }
        if (hasCover) *hasCover = !coverBytes.empty();
        return true;
    }

    bool Core::coverValidate(const std::string &bytes, std::string &type) const {
        type = imageType(bytes);
        return !type.empty() && !bytes.empty() && bytes.size() <= kMaxCoverBytes;
    }

    // Only public IPv4 HTTP endpoints are fetched: poster URLs must not turn this route into
    // an SSRF primitive against loopback, LAN services, link-local or reserved networks.
    bool Core::fetchUrl(const std::string &input, size_t maxBytes, std::string &bytes,
                        std::string &type, std::string &error) {
        bytes.clear();
        type.clear();
        error.clear();
        if (maxBytes == 0 || maxBytes > 16u * 1024u * 1024u) {
            error = "HTTP(S) response size limit is invalid"; return false;
        }
        if (input.size() > 2048 || input.find_first_of("\r\n\t ") != std::string::npos) {
            error = "HTTP(S) URL is invalid or too long"; return false;
        }

        bool requireHttps = input.rfind("https://", 0) == 0;
        std::string url = input;
        auto setRedirect = [&](std::string target, const std::string &hostPort, bool sourceHttps) {
            const size_t first = target.find_first_not_of(" \t");
            if (first == std::string::npos) { error = "HTTP(S) redirect has an empty Location"; return false; }
            const size_t last = target.find_last_not_of(" \t\r\n");
            target = target.substr(first, last - first + 1);
            if (target.rfind("http://", 0) == 0 || target.rfind("https://", 0) == 0) url = target;
            else if (target.rfind("//", 0) == 0) url = std::string(sourceHttps ? "https:" : "http:") + target;
            else if (!target.empty() && target[0] == '/') url = std::string(sourceHttps ? "https://" : "http://") + hostPort + target;
            else { error = "HTTP(S) redirect target is invalid"; return false; }
            if (url.rfind("https://", 0) == 0) requireHttps = true;
            return true;
        };

        for (int hop = 0; hop < 4; ++hop) {
            const bool https = url.rfind("https://", 0) == 0;
            if (requireHttps && !https) { error = "HTTP(S) redirect cannot downgrade HTTPS to HTTP"; return false; }
            const bool http = url.rfind("http://", 0) == 0;
            if (!https && !http) { error = "URL must use HTTP or HTTPS"; return false; }
            if (https && !m_config.httpGet) { error = "HTTPS fetching requires a host TLS transport"; return false; }

            const size_t schemeSize = https ? 8 : 7;
            const std::string rest = url.substr(schemeSize);
            const size_t slash = rest.find_first_of("/?#");
            const std::string hostPort = rest.substr(0, slash);
            std::string path = slash == std::string::npos ? "/" : rest.substr(slash);
            const size_t fragment = path.find('#');
            if (fragment != std::string::npos) path.resize(fragment);
            if (path.empty()) path = "/";
            if (path[0] == '?') path = "/" + path;
            if (hostPort.empty() || hostPort.find('@') != std::string::npos ||
                hostPort.find_first_of("\\\r\n\t ") != std::string::npos ||
                path.find_first_of("\r\n") != std::string::npos) {
                error = "HTTP(S) URL host or path is invalid"; return false;
            }

            std::string host = hostPort, port = https ? "443" : "80";
            const size_t colon = hostPort.rfind(':');
            if (colon != std::string::npos) { host = hostPort.substr(0, colon); port = hostPort.substr(colon + 1); }
            if (host.empty() || port.empty() ||
                !std::all_of(port.begin(), port.end(), [](unsigned char ch) { return std::isdigit(ch); })) {
                error = "HTTP(S) URL host or port is invalid"; return false;
            }
            const int portNumber = std::atoi(port.c_str());
            if (portNumber < 1 || portNumber > 65535) { error = "HTTP(S) URL port is invalid"; return false; }

            addrinfo hints{};
            hints.ai_family = AF_INET;
            hints.ai_socktype = SOCK_STREAM;
            addrinfo *addresses = nullptr;
            if (getaddrinfo(host.c_str(), port.c_str(), &hints, &addresses) != 0 || !addresses) {
                error = "cannot resolve host " + host; return false;
            }

            int fd = -1;
            bool publicAddressFound = false;
            std::string pinnedResolve;
            for (addrinfo *address = addresses; address; address = address->ai_next) {
                const auto *ipv4 = reinterpret_cast<const sockaddr_in *>(address->ai_addr);
                const uint32_t value = ntohl(ipv4->sin_addr.s_addr);
                const unsigned a = (value >> 24) & 255, b = (value >> 16) & 255, d = (value >> 8) & 255;
                const bool privateAddress = a == 0 || a == 10 || a == 127 || a >= 224 ||
                    (a == 169 && b == 254) || (a == 172 && b >= 16 && b <= 31) ||
                    (a == 192 && b == 168) || (a == 100 && b >= 64 && b <= 127) ||
                    (a == 192 && b == 0) || (a == 198 && (b == 18 || b == 19)) ||
                    (a == 198 && b == 51 && d == 100) || (a == 203 && b == 0 && d == 113);
                if (privateAddress) continue;
                publicAddressFound = true;
                if (m_config.httpGet) {
                    char ip[INET_ADDRSTRLEN] = {};
                    if (!inet_ntop(AF_INET, &ipv4->sin_addr, ip, sizeof(ip))) continue;
                    pinnedResolve = host + ":" + port + ":" + ip;
                    break;
                }
                fd = socket(address->ai_family, address->ai_socktype, address->ai_protocol);
                if (fd < 0) continue;
                timeval timeout{10, 0};
                setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
                setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
                if (connect(fd, address->ai_addr, address->ai_addrlen) == 0) break;
                ::close(fd); fd = -1;
            }
            freeaddrinfo(addresses);

            if (m_config.httpGet) {
                if (pinnedResolve.empty()) { error = "URL host is not publicly reachable"; return false; }
                std::string responseBytes, responseType, redirect, fetchError;
                const int status = m_config.httpGet(url, pinnedResolve, maxBytes, responseBytes,
                                                    responseType, redirect, fetchError);
                if (status >= 300 && status < 400) {
                    if (redirect.empty()) { error = "HTTP(S) redirect has no Location header"; return false; }
                    if (!setRedirect(redirect, hostPort, https)) return false;
                    continue;
                }
                if (status != 200) {
                    error = fetchError.empty() ? "HTTP(S) server returned HTTP " + std::to_string(status) : fetchError;
                    return false;
                }
                if (responseBytes.size() > maxBytes) { error = "HTTP(S) response exceeds the configured size limit"; return false; }
                bytes = std::move(responseBytes);
                type = responseType;
                return true;
            }

            if (fd < 0) {
                error = publicAddressFound ? "cannot connect to public host " + hostPort : "URL host is not publicly reachable";
                return false;
            }
            const std::string request = "GET " + path + " HTTP/1.0\r\nHost: " + hostPort +
                "\r\nUser-Agent: P2Play\r\nAccept: */*\r\nConnection: close\r\n\r\n";
            size_t sent = 0;
            while (sent < request.size()) {
                const ssize_t count = ::send(fd, request.data() + sent, request.size() - sent, 0);
                if (count <= 0) break;
                sent += static_cast<size_t>(count);
            }

            std::string response;
            char buffer[8192];
            ssize_t count = 0;
            const size_t responseLimit = maxBytes + 32768;
            bool responseOverflow = false;
            while (sent == request.size() && (count = recv(fd, buffer, sizeof(buffer), 0)) > 0) {
                if (response.size() + static_cast<size_t>(count) > responseLimit) { responseOverflow = true; break; }
                response.append(buffer, static_cast<size_t>(count));
            }
            ::close(fd);

            const size_t headEnd = response.find("\r\n\r\n");
            if (responseOverflow || response.empty() || headEnd == std::string::npos || headEnd > 32768) {
                error = "HTTP(S) server returned an invalid or oversized response"; return false;
            }
            const std::string head = response.substr(0, headEnd);
            const size_t statusSpace = head.find(' ');
            const int status = statusSpace == std::string::npos ? 0 : std::atoi(head.substr(statusSpace + 1, 3).c_str());
            if (status >= 300 && status < 400) {
                const std::string lowered = lower(head);
                const size_t location = lowered.find("\r\nlocation:");
                if (location == std::string::npos) { error = "HTTP(S) redirect has no Location header"; return false; }
                const size_t end = head.find("\r\n", location + 2);
                std::string target = head.substr(location + 11, end == std::string::npos ? std::string::npos : end - location - 11);
                if (!setRedirect(target, hostPort, https)) return false;
                continue;
            }
            if (status != 200) { error = "HTTP(S) server returned HTTP " + std::to_string(status); return false; }
            bytes = response.substr(headEnd + 4);
            if (bytes.size() > maxBytes) {
                bytes.clear(); error = "HTTP(S) response exceeds the configured size limit"; return false;
            }

            const std::string loweredHead = lower(head);
            const size_t contentTypeHeader = loweredHead.find("\r\ncontent-type:");
            if (contentTypeHeader != std::string::npos) {
                const size_t valueStart = head.find(':', contentTypeHeader) + 1;
                const size_t valueEnd = head.find("\r\n", valueStart);
                const std::string value = head.substr(valueStart, valueEnd == std::string::npos ? std::string::npos : valueEnd - valueStart);
                const size_t first = value.find_first_not_of(" \t");
                if (first != std::string::npos) type = value.substr(first);
            }
            return true;
        }
        error = "too many HTTP(S) redirects";
        return false;
    }

    bool Core::coverFetchUrl(const std::string &input, std::string &bytes,
                             std::string &type, std::string &error) {
        if (!fetchUrl(input, kMaxCoverBytes, bytes, type, error)) return false;
        if (!coverValidate(bytes, type)) {
            bytes.clear();
            error = "poster response is not a supported image or exceeds 2 MiB";
            return false;
        }
        return true;
    }

    bool Core::coverStore(const std::string &hash, const std::string &bytes,
                          const std::string &source, std::string &error) {
        std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
        std::string type;
        if (!coverValidate(bytes, type)) {
            error = "poster must be a JPEG, PNG, WebP or GIF image no larger than 2 MiB";
            return false;
        }
        const std::string base = coverPath(m_store.dir(), hash);
        const size_t slash = base.rfind('/');
        if (slash == std::string::npos) {
            error = "cannot determine poster storage directory";
            return false;
        }
        makeDirs(base.substr(0, slash));
        if (!writeWhole(base + ".img", bytes)) {
            error = "cannot save poster on the P2Play server";
            return false;
        }
        const int64_t now = static_cast<int64_t>(time(nullptr));
        json metadata = {{"source", source}, {"type", type}, {"bytes", bytes.size()},
                         {"at", now}, {"last_use", now}};
        // The image and provider ratings share an infohash sidecar. Replacing a
        // poster must not discard a still-valid provider metadata cache entry.
        std::string previousText;
        if (readWhole(base + ".json", previousText)) {
            const json previous = json::parse(previousText, nullptr, false);
            if (previous.is_object()) {
                const auto providerMetadata = previous.find("provider_metadata");
                if (providerMetadata != previous.end() && providerMetadata->is_object())
                    metadata["provider_metadata"] = *providerMetadata;
            }
        }
        if (!writeWhole(base + ".json", metadata.dump())) {
            std::remove((base + ".img").c_str());
            error = "cannot save poster metadata on the P2Play server";
            return false;
        }
        std::remove((base + ".none").c_str());
        return true;
    }

    void Core::coverForget(const std::string &hashIn) {
        {
            std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
            const std::string base = coverPath(m_store.dir(), hashIn);
            std::remove((base + ".img").c_str());
            std::remove((base + ".json").c_str());
            std::remove((base + ".none").c_str());
            std::remove((base + ".probe.jpg").c_str());
            std::remove((base + ".probe.json").c_str());
            std::remove((base + ".probe.jpg.attachment").c_str());
            std::remove((base + ".img.tmp").c_str());
            std::remove((base + ".json.tmp").c_str());
            std::remove((base + ".none.tmp").c_str());
            std::remove((base + ".probe.jpg.tmp").c_str());
            std::remove((base + ".probe.json.tmp").c_str());
        }
        std::lock_guard<std::mutex> lock(m_coverMutex);
        m_coverQueued.erase(lower(hashIn));
    }

    void Core::coverCleanup() {
        // Scan directory entries without blocking poster reads. Serialize only the
        // small per-infohash metadata check/removal against coverStore/coverRead.
        const std::string root = m_store.dir() + "/covers";
        DIR *directory = opendir(root.c_str());
        if (directory == nullptr) return;

        std::set<std::string> hashes;
        while (dirent *entry = readdir(directory)) {
            const std::string name = entry->d_name;
            for (const char *suffix : {".probe.jpg.tmp", ".probe.json.tmp", ".probe.jpg.attachment",
                                       ".img.tmp", ".json.tmp", ".none.tmp", ".probe.jpg",
                                       ".probe.json", ".img", ".json", ".none"}) {
                const size_t length = std::strlen(suffix);
                if (name.size() > length && name.compare(name.size() - length, length, suffix) == 0) {
                    const std::string hash = name.substr(0, name.size() - length);
                    if (isCoverCacheKey(hash)) hashes.insert(hash);
                    break;
                }
            }
        }
        closedir(directory);

        const int64_t now = static_cast<int64_t>(time(nullptr));
        int removed = 0;
        for (const std::string &hash : hashes) {
            // A user-selected poster referenced by a live library record is data, not an
            // orphaned cache entry. Keep it until the last owner is removed; then normal
            // last-use expiry can reclaim it.
            bool referencedByLibrary = false;
            if (hash == torrentHashFromCacheKey(hash)) {
                if (TorrentPtr torrent = find(hash)) {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    const std::string &poster = torrent->rec.poster;
                    referencedByLibrary = poster.find("/api/v1/torrents/") != std::string::npos &&
                        poster.size() >= 7 && poster.compare(poster.size() - 7, 7, "/poster") == 0;
                }
            }
            if (referencedByLibrary) continue;

            // Never remove .probe.* scratch files while ffprobe/ffmpeg owns the
            // single-flight slot. Cleanup is opportunistic and must not wait on I/O.
            std::unique_lock<std::mutex> probeLock(g_fileProbeMutex, std::try_to_lock);
            if (!probeLock.owns_lock()) continue;
            std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
            const std::string base = coverPath(m_store.dir(), hash);
            // last_use writes are coalesced to at most once per day to avoid
            // turning poster views into repeated flash writes. Keep the same grace
            // period while the extracted helper handles old metadata and mtime fallback.
            removed += CoverCacheCleanup::removeIfExpired(
                base, now, static_cast<int64_t>(m_settings.cacheTtlDays) * 24 * 60 * 60);
        }
        if (removed > 0) log("[Cover] cache cleanup: %d stale files removed", removed);
    }

    // A byte range of a file, piece by piece through the cache (RAM or disk); fileId is the
    // core's own id (as stream() uses), not the API's zero-based index. The caller keeps the
    // torrent active, the reader window is released here.
    bool Core::fileBytes(const TorrentPtr &t, int fileId, int64_t offset, size_t length, std::string &out) {
        int pieceLength = 0;
        int64_t fileOffset = 0, fileSize = 0;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            if (!t->active || !t->gotInfo || t->fileIndex.count(fileId) == 0) return false;
            std::shared_ptr<const lt::torrent_info> ti = t->handle.torrent_file();
            if (!ti) return false;
            const lt::file_index_t fi = t->fileIndex.at(fileId);
            fileOffset = ti->files().file_offset(fi);
            fileSize = ti->files().file_size(fi);
            pieceLength = t->pieceLength;
        }
        if (pieceLength <= 0 || offset < 0 || offset >= fileSize || length == 0) return false;
        const int64_t end = std::min<int64_t>(fileSize, offset + static_cast<int64_t>(length));
        const int firstPiece = static_cast<int>((fileOffset + offset) / pieceLength);
        const int lastPiece = static_cast<int>((fileOffset + end - 1) / pieceLength);
        if (lastPiece - firstPiece > 64) return false;  // a picture, not a video

        const int reader = m_nextReader++;
        setWindow(t, reader, firstPiece, lastPiece);
        out.assign(static_cast<size_t>(end - offset), '\0');
        bool ok = true;
        size_t written = 0;
        for (int piece = firstPiece; piece <= lastPiece && ok; piece++) {
            std::shared_ptr<const std::vector<char>> data = readPiece(t, piece, std::chrono::seconds(90));
            if (!data) {
                ok = false;
                break;
            }
            const int64_t pieceStart = static_cast<int64_t>(piece) * pieceLength;
            const int64_t from = std::max<int64_t>(pieceStart, fileOffset + offset);
            const int64_t to = std::min<int64_t>(pieceStart + static_cast<int64_t>(data->size()), fileOffset + end);
            if (to <= from) continue;
            const size_t inPiece = static_cast<size_t>(from - pieceStart);
            const size_t count = static_cast<size_t>(to - from);
            if (inPiece + count > data->size() || written + count > out.size()) {
                ok = false;
                break;
            }
            std::memcpy(&out[written], data->data() + inPiece, count);
            written += count;
        }
        setWindow(t, reader, -1, -1);
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            t->lastUse = Clock::now();
        }
        if (!ok || written != out.size()) {
            out.clear();
            return false;
        }
        return true;
    }

    // Source priority: all torrent images, embedded artwork from the largest video and audio
    // files, then the main-video frame from the largest video file.
    bool Core::coverExtract(const TorrentPtr &t, std::string &bytes, std::string &type,
                            std::string &source, std::string &error) {
        auto extractionAllowed = [&] {
            expirePreviewLeases();
            std::lock_guard<std::mutex> lock(m_mutex);
            const bool libraryOwner = !t->rec.users.empty();
            const bool previewOwner = !t->previewUsers.empty();
            return (libraryOwner || previewOwner) &&
                   CoverPolicy::allowsContent(m_settings.coverMode, libraryOwner);
        };
        if (!extractionAllowed()) {
            error = "cover extraction was disabled";
            return false;
        }
        std::unique_lock<std::mutex> probeLock(g_fileProbeMutex);
        std::vector<FileInfo> files;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            files = t->rec.files;
        }
        struct Candidate { int score; int64_t length; int id; std::string path; };
        std::vector<Candidate> pictures;
        if (m_settings.coverFiles) {
            for (const FileInfo &f : files) {
                const int score = coverNameScore(f.path);
                if (score == 0 || f.length <= 0 || f.length > kMaxCoverSourceBytes) continue;
                pictures.push_back({score, f.length, f.legacyId, f.path});
            }
            std::sort(pictures.begin(), pictures.end(), [](const Candidate &a, const Candidate &b) {
                if (a.score != b.score) return a.score > b.score;
                if (a.length != b.length) return a.length < b.length;
                return a.path < b.path;
            });
            for (const Candidate &picture : pictures) {
                if (!extractionAllowed()) {
                    error = "cover extraction was disabled";
                    return false;
                }
                std::string data;
                const size_t want = static_cast<size_t>(
                        std::min<int64_t>(picture.length, static_cast<int64_t>(kMaxCoverBytes)));
                if (!fileBytes(t, picture.id, 0, want, data)) continue;
                const std::string kind = imageType(data);
                if (kind.empty()) continue;
                bytes = std::move(data);
                type = kind;
                source = "torrent:" + baseName(picture.path);
                return true;
            }
        }

        std::vector<FileInfo> videos;
        std::vector<FileInfo> audios;
        for (const FileInfo &f : files) {
            if (f.length <= 0 || f.index < 0) continue;
            if (isVideoName(f.path)) videos.push_back(f);
            else if (isAudioName(f.path)) audios.push_back(f);
        }
        const auto largestFirst = [](const FileInfo &a, const FileInfo &b) {
            if (a.length != b.length) return a.length > b.length;
            return a.index < b.index;
        };
        std::sort(videos.begin(), videos.end(), largestFirst);
        std::sort(audios.begin(), audios.end(), largestFirst);
        const FileInfo *mainVideo = videos.empty() ? nullptr : &videos.front();
        const FileInfo *mainAudio = audios.empty() ? nullptr : &audios.front();

        if (!m_settings.coverEmbedded && !m_settings.coverProbe) {
            error = "embedded artwork and frame extraction are disabled";
            return false;
        }
        if (m_http.port() == 0 || m_internalToken.empty()) {
            error = "cover extraction needs the HTTP server";
            return false;
        }

        const std::string hash = t->rec.hash;
        const std::string cacheDir = coverPath(m_store.dir(), hash);
        makeDirs(cacheDir.substr(0, cacheDir.rfind('/')));
        const std::string out = cacheDir + ".probe.jpg";
        const std::string headers = "X-P2Play-Internal: " + m_internalToken + "\r\n";
        auto readImage = [&](const std::vector<std::string> &args, const std::string &sourceName) {
            std::remove(out.c_str());
            if (!extractionAllowed()) {
                error = "cover extraction was disabled";
                return false;
            }
            if (!runFfmpeg(args, kFfmpegTimeout)) return false;
            std::string image;
            if (!readWhole(out, image) || image.empty()) return false;
            const std::string kind = imageType(image);
            if (kind.empty()) return false;
            if (image.size() > kMaxCoverBytes) image.resize(kMaxCoverBytes);
            bytes = std::move(image);
            type = kind;
            source = sourceName;
            return true;
        };

        // Probe at most one file per media kind: the largest video, then the largest
        // audio file. This keeps episodic torrents bounded while still finding an album
        // cover in mixed video+audio torrents. Other files can be probed and selected by
        // an administrator through the per-file metadata and poster-promotion API.
        if (m_settings.coverEmbedded) {
            // probeFileMedia owns the same single-flight mutex, so release the image-file
            // scan lock before entering it. Successful per-file probes are cached and
            // reused by Details and future torrent-level poster requests.
            probeLock.unlock();
            auto tryEmbeddedFile = [&](const FileInfo *candidate) {
                if (candidate == nullptr) return false;
                if (!extractionAllowed()) {
                    error = "cover extraction was disabled";
                    return false;
                }
                json fileMedia;
                bool hasEmbeddedCover = false;
                std::string fileProbeError;
                if (!probeFileMedia(t, *candidate, candidate->index, fileMedia,
                                    &hasEmbeddedCover, fileProbeError)) {
                    if (!fileProbeError.empty()) {
                        log("[Cover:%s] embedded probe of %s: %s", hash.c_str(),
                            baseName(candidate->path).c_str(), fileProbeError.c_str());
                    }
                    return false;
                }
                if (!hasEmbeddedCover) return false;

                const std::string fileBase = coverPath(
                    m_store.dir(), lower(hash) + "-f" + std::to_string(candidate->index));
                std::string candidateBytes;
                {
                    std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
                    if (!readWhole(fileBase + ".img", candidateBytes)) return false;
                }
                const std::string candidateType = imageType(candidateBytes);
                if (candidateType.empty() || candidateBytes.empty() ||
                    candidateBytes.size() > kMaxCoverBytes) return false;
                bytes = std::move(candidateBytes);
                type = candidateType;
                source = "embedded:" + baseName(candidate->path);
                return true;
            };
            // Video art wins when present; audio is still checked once even in a mixed
            // torrent, and both are ahead of the synthetic main-video frame.
            if (tryEmbeddedFile(mainVideo)) return true;
            if (error == "cover extraction was disabled") return false;
            if (tryEmbeddedFile(mainAudio)) return true;
            if (error == "cover extraction was disabled") return false;
        }

        if (!m_settings.coverProbe) {
            error = m_settings.coverEmbedded
                    ? "no embedded artwork was found; video frame extraction is disabled"
                    : "video frame extraction is disabled";
            std::remove(out.c_str());
            return false;
        }
        if (!onPath("ffmpeg")) {
            error = "ffmpeg is not on PATH";
            std::remove(out.c_str());
            return false;
        }
        if (mainVideo == nullptr) {
            error = audios.empty()
                    ? "no supported media file was available for embedded artwork or frame extraction"
                    : "no embedded artwork was found in audio files; no video frame is available";
            std::remove(out.c_str());
            return false;
        }
        const int index = mainVideo->index;
        const std::string url = "http://127.0.0.1:" + std::to_string(m_http.port()) + m_config.httpPrefix +
                                "/api/v1/torrents/" + hash + "/files/" + std::to_string(index) + "/stream";

        for (const char *seek : {"30", "0"}) {
            const std::vector<std::string> args = {"ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                "-headers", headers, "-ss", seek, "-i", url, "-map", "0:V:0", "-frames:v", "1",
                "-vf", "scale=480:-2", "-f", "image2", out};
            if (readImage(args, "probe")) {
                std::remove(out.c_str());
                return true;
            }
        }
        std::remove(out.c_str());
        error = "ffmpeg found no picture";
        return false;
    }

    void Core::coverLoop() {
        auto nextCleanup = Clock::now();
        while (!m_stopping) {
            if (Clock::now() >= nextCleanup) {
                coverCleanup();
                nextCleanup = Clock::now() + std::chrono::hours(24);
            }
            std::string hash;
            bool forceMetadata = false;
            {
                std::unique_lock<std::mutex> lock(m_coverMutex);
                if (!m_coverChanged.wait_for(lock, std::chrono::seconds(1), [this] {
                        return m_stopping.load() || !m_coverQueue.empty();
                    })) continue;
                if (m_stopping) return;
                hash = m_coverQueue.front();
                m_coverQueue.pop_front();
                m_coverQueued.erase(hash);
                forceMetadata = m_metadataForced.erase(hash) > 0;
                if (forceMetadata) m_metadataRunning.insert(hash);
            }
            // The status endpoint observes forced work from enqueue until every exit
            // path below (including early continues and exceptions).
            struct MetadataRunGuard {
                std::mutex *mutex;
                std::condition_variable *changed;
                std::set<std::string> *running;
                const std::string *hash;
                ~MetadataRunGuard() {
                    if (mutex == nullptr || running == nullptr || hash == nullptr) return;
                    {
                        std::lock_guard<std::mutex> lock(*mutex);
                        running->erase(*hash);
                    }
                    if (changed != nullptr) changed->notify_all();
                }
            } metadataRunGuard{
                forceMetadata ? &m_coverMutex : nullptr, &m_coverChanged, &m_metadataRunning, &hash
            };
            try {
                expirePreviewLeases();
                TorrentPtr t = find(hash);
                TorrentRecord record;
                bool libraryOwner = false;
                bool previewOwner = false;
                {
                    if (!t) continue;
                    std::lock_guard<std::mutex> lock(m_mutex);
                    record = t->rec;
                    libraryOwner = !record.users.empty();
                    previewOwner = !t->previewUsers.empty();
                }
                if (!CoverPolicy::allowsProviderLookup(libraryOwner, previewOwner)) continue;

                // Provider ratings/posters use the same background worker and infohash-owned
                // cover cache as in-torrent artwork. HTTP requests never wait for these sources.
                if (forceMetadata) {
                    // A forced lookup with a supported provider ID must outrank every
                    // automatically extracted cover (torrent image, embedded artwork or
                    // video frame). Explicit user posters remain protected.
                    if (CoverPolicy::shouldPrioritizeImdbPoster(
                            forceMetadata, record.tags, !record.poster.empty())) {
                        coverForget(hash);
                    } else {
                        // Older releases could have cached a representative video frame
                        // before attached-picture probing was available. Refresh that
                        // fallback even when no supported provider ID is attached.
                        std::string cachedSource;
                        if (record.poster.empty() && coverInfo(hash, cachedSource) && cachedSource == "probe") {
                            coverForget(hash);
                        } else {
                            std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
                            const std::string noCover = coverPath(m_store.dir(), hash) + ".none";
                            std::remove(noCover.c_str());
                        }
                    }
                }
                if (forceMetadata || record.metadataUpdated == 0 ||
                    static_cast<int64_t>(time(nullptr)) - record.metadataUpdated >= 30ll * 24 * 60 * 60) {
                    std::string metadataError;
                    refreshProviderMetadata(t, forceMetadata, &metadataError);
                    if (!metadataError.empty()) log("[Metadata:%s] %s", hash.c_str(), metadataError.c_str());
                }
                expirePreviewLeases();
                if (find(hash) != t) continue;

                {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    record = t->rec;
                }
                const std::string base = coverPath(m_store.dir(), hash);
                const std::string negativeCache = base + ".none";
                bool negativeCacheCurrent = false;
                if (fileExists(negativeCache)) {
                    std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
                    negativeCacheCurrent = currentNegativeCoverCache(negativeCache);
                    if (!negativeCacheCurrent) std::remove(negativeCache.c_str());
                }
                if (!record.poster.empty() || fileExists(base + ".img") || negativeCacheCurrent) {
                    std::lock_guard<std::mutex> cacheLock(g_coverCacheMutex);
                    if (fileExists(base + ".img")) touchCacheRecord(base + ".json");
                    else if (negativeCacheCurrent) touchCacheRecord(negativeCache);
                    continue;
                }

                // Re-check the live policy after the external provider requests. The
                // administrator can switch extraction off while a worker is waiting on HTTP.
                bool mayExtract = false;
                {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    const bool currentLibraryOwner = !t->rec.users.empty();
                    const bool currentPreviewOwner = !t->previewUsers.empty();
                    mayExtract = (currentLibraryOwner || currentPreviewOwner) &&
                                 CoverPolicy::allowsContent(m_settings.coverMode, currentLibraryOwner);
                }
                if (!mayExtract) continue;

                std::string error, addError;
                TemporaryLease activation = addTemporary(hash, addError);
                TorrentPtr active = activation.get();
                if (!active) {
                    error = addError.empty() ? "torrent could not be activated" : addError;
                } else {
                    bool hasOwner = false;
                    {
                        std::lock_guard<std::mutex> lock(m_mutex);
                        hasOwner = !active->rec.users.empty() || !active->previewUsers.empty();
                    }
                    // The scoped server reference releases the activation if its owner
                    // disappeared while the cover task was waiting in the queue.
                    if (!hasOwner) continue;
                    if (!waitInfo(active, kCoverInfoTimeout)) error = "torrent metadata is not ready";
                }
                bool stillAllowed = false;
                if (active) {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    const bool currentLibraryOwner = !active->rec.users.empty();
                    const bool currentPreviewOwner = !active->previewUsers.empty();
                    stillAllowed = (currentLibraryOwner || currentPreviewOwner) &&
                                   CoverPolicy::allowsContent(m_settings.coverMode, currentLibraryOwner);
                }
                std::string bytes, type, source;
                if (error.empty() && stillAllowed) coverExtract(active, bytes, type, source, error);
                if (!bytes.empty()) {
                    expirePreviewLeases();
                    std::lock_guard<std::mutex> posterLock(m_mutex);
                    const bool currentLibraryOwner = !active->rec.users.empty();
                    const bool currentPreviewOwner = !active->previewUsers.empty();
                    const bool stillOwned = currentLibraryOwner ||
                        (currentPreviewOwner && m_settings.coverMode == CoverPolicy::Mode::All);
                    // A long file read/ffmpeg operation cannot always be interrupted, but
                    // a result produced after the owner disabled extraction is not retained.
                    const bool stillAllowed = stillOwned &&
                        CoverPolicy::allowsContent(m_settings.coverMode, currentLibraryOwner);
                    if (!active->rec.poster.empty() || !stillAllowed) continue;
                    if (coverStore(hash, bytes, source, error)) {
                        log("[Cover:%s] %s, %s, %d bytes", hash.c_str(), source.c_str(), type.c_str(),
                            static_cast<int>(bytes.size()));
                        error.clear();
                    } else if (error.empty()) {
                        error = "the cover cache is not writable";
                    }
                }
                if (!error.empty() && error != "torrent metadata is not ready") {
                    makeDirs(coverPath(m_store.dir(), hash).substr(0, coverPath(m_store.dir(), hash).rfind('/')));
                    const int64_t now = static_cast<int64_t>(time(nullptr));
                    writeWhole(base + ".none",
                               json{{"reason", error}, {"extractor_version", kCoverExtractionVersion},
                                    {"at", now}, {"last_use", now}}.dump());
                    log("[Cover:%s] none: %s", hash.c_str(), error.c_str());
                } else if (error == "torrent metadata is not ready") {
                    log("[Cover:%s] metadata is not ready; will retry when it arrives", hash.c_str());
                }
            } catch (const std::exception &e) {
                log("[Cover:%s] failed: %s", hash.c_str(), e.what());
            }
        }
    }
}
