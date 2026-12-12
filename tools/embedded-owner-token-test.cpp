#include "p2play.h"
#include "../third_party/nlohmann/json.hpp"

#include <arpa/inet.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <string>

namespace {
    using json = nlohmann::json;

    bool check(bool condition, const char *message) {
        std::cout << (condition ? "OK   " : "FAIL ") << message << '\n';
        return condition;
    }

    bool sendAll(int fd, const std::string &data) {
        size_t offset = 0;
        while (offset < data.size()) {
            const ssize_t sent = send(fd, data.data() + offset, data.size() - offset, MSG_NOSIGNAL);
            if (sent <= 0) return false;
            offset += static_cast<size_t>(sent);
        }
        return true;
    }

    bool request(int port, const std::string &method, const std::string &path,
                 const std::string &body, const std::string &token,
                 int *status, json *response) {
        const int fd = socket(AF_INET, SOCK_STREAM, 0);
        if (fd < 0) return false;
        timeval timeout{3, 0};
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));

        sockaddr_in address{};
        address.sin_family = AF_INET;
        address.sin_port = htons(static_cast<uint16_t>(port));
        if (inet_pton(AF_INET, "127.0.0.1", &address.sin_addr) != 1 ||
            connect(fd, reinterpret_cast<sockaddr *>(&address), sizeof(address)) != 0) {
            close(fd);
            return false;
        }

        std::string requestText = method + " " + path + " HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            "Connection: close\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: " + std::to_string(body.size()) + "\r\n";
        if (!token.empty()) requestText += "Authorization: Bearer " + token + "\r\n";
        requestText += "\r\n";
        requestText += body;
        if (!sendAll(fd, requestText)) {
            close(fd);
            return false;
        }

        std::string received;
        char buffer[4096];
        size_t expected = 0;
        size_t bodyOffset = std::string::npos;
        while (true) {
            const ssize_t count = recv(fd, buffer, sizeof(buffer), 0);
            if (count < 0) {
                close(fd);
                return false;
            }
            if (count == 0) break;
            received.append(buffer, static_cast<size_t>(count));
            if (bodyOffset == std::string::npos) {
                const size_t headerEnd = received.find("\r\n\r\n");
                if (headerEnd != std::string::npos) {
                    bodyOffset = headerEnd + 4;
                    const size_t lengthPos = received.find("Content-Length:");
                    if (lengthPos != std::string::npos && lengthPos < headerEnd) {
                        const size_t valueStart = received.find_first_not_of(' ', lengthPos + 15);
                        const size_t valueEnd = received.find("\r\n", valueStart);
                        if (valueStart != std::string::npos && valueEnd != std::string::npos) {
                            expected = static_cast<size_t>(std::stoull(received.substr(valueStart, valueEnd - valueStart)));
                        }
                    }
                }
            }
            if (bodyOffset != std::string::npos && received.size() >= bodyOffset + expected) break;
        }
        close(fd);

        const size_t headerEnd = received.find("\r\n\r\n");
        if (headerEnd == std::string::npos) return false;
        const size_t firstSpace = received.find(' ');
        if (firstSpace == std::string::npos || firstSpace + 4 > headerEnd) return false;
        try {
            *status = std::stoi(received.substr(firstSpace + 1, 3));
            *response = json::parse(received.substr(headerEnd + 4), nullptr, false);
        } catch (...) {
            return false;
        }
        return response->is_object();
    }
}

int main() {
    char dataDir[] = "/tmp/p2play-embedded-owner-test-XXXXXX";
    if (mkdtemp(dataDir) == nullptr) {
        std::cerr << "FAIL create temporary data directory\n";
        return 1;
    }

    const std::string ownerPassword = "embedded-owner-password";
    const std::string ownerToken = "p2p-embedded-owner-runtime-test-token-000000000000";
    p2play_config config{};
    config.data_dir = dataDir;
    config.http_port = -1;
    config.loopback_only = 1;
    config.owner_password = ownerPassword.c_str();
    config.owner_token = ownerToken.c_str();
    config.embedded_host = 1;

    bool ok = check(p2play_start(&config) == 0, "C API starts the embedded core with a host-owned owner token");
    if (!ok) {
        std::remove((std::string(dataDir) + "/p2play.db").c_str());
        return 1;
    }

    int port = p2play_http_port();
    ok &= check(port > 0, "embedded HTTP server binds an ephemeral loopback port");

    int status = 0;
    json response;
    const bool loginRequest = request(port, "POST", "/api/v1/auth/login",
        json{{"username", "owner"}, {"password", ownerPassword}}.dump(), "", &status, &response);
    ok &= check(loginRequest && status == 200 && response.value("token", std::string()) == ownerToken,
                "embedded owner login returns the configured stable token");

    const bool rotateRequest = request(port, "POST", "/api/v1/users/owner/regenerate-token",
        "{}", ownerToken, &status, &response);
    ok &= check(rotateRequest && status == 403 &&
                response.value("error", std::string()).find("token is fixed") != std::string::npos,
                "embedded owner token regeneration is rejected with HTTP 403");

    const bool meRequest = request(port, "GET", "/api/v1/auth/me", "", ownerToken, &status, &response);
    ok &= check(meRequest && status == 200 && response.value("id", std::string()) == "owner",
                "the original embedded owner token remains valid after the rejected rotation");

    p2play_stop();

    config.embedded_host = 0;
    config.owner_password = nullptr;
    ok &= check(p2play_start(&config) == -1,
                "standalone C API refuses an embedded owner token");

    std::cout << (ok ? "PASS embedded owner token runtime contract\n" : "FAIL embedded owner token runtime contract\n");
    return ok ? 0 : 1;
}
