#include "store_file.hpp"

#include <cassert>
#include <map>
#include <string>

struct FakeFs {
    std::map<std::string, std::string> files;
    bool noReplace = true;
    bool failInstallAfterBackup = false;
    bool failBackupRestore = false;

    static FakeFs *active;

    static bool exists(const std::string &path) {
        return active->files.find(path) != active->files.end();
    }

    static bool rename(const std::string &from, const std::string &to) {
        auto source = active->files.find(from);
        if (source == active->files.end()) return false;
        if (active->failBackupRestore && from == "settings.bak" && to == "settings.json") return false;
        if (active->failInstallAfterBackup && from == "settings.tmp" &&
            to == "settings.json" && !exists(to)) {
            active->failInstallAfterBackup = false;
            return false;
        }
        if (active->noReplace && exists(to)) return false;
        active->files[to] = source->second;
        active->files.erase(source);
        return true;
    }

    static bool remove(const std::string &path) {
        active->files.erase(path);
        return true;
    }

    p2p::StoreFile::Ops ops() {
        active = this;
        return {exists, rename, remove};
    }
};

FakeFs *FakeFs::active = nullptr;

int main() {
    const std::string path = "settings.json";
    const std::string temp = "settings.tmp";
    const std::string backup = "settings.bak";

    // Console-style rename cannot replace an existing destination, but the
    // backup-assisted path installs the new file and removes the old backup.
    {
        FakeFs fs;
        fs.files[path] = "old";
        fs.files[temp] = "new";
        assert(p2p::StoreFile::replacePreservingOriginal(temp, path, backup, fs.ops()));
        assert(fs.files[path] == "new");
        assert(!FakeFs::exists(backup));
        assert(!FakeFs::exists(temp));
    }

    // A failed temp installation restores the previous settings unchanged.
    {
        FakeFs fs;
        fs.files[path] = "old";
        fs.files[temp] = "new";
        fs.failInstallAfterBackup = true;
        assert(!p2p::StoreFile::replacePreservingOriginal(temp, path, backup, fs.ops()));
        assert(fs.files[path] == "old");
        assert(fs.files[temp] == "new");
        assert(!FakeFs::exists(backup));
    }

    // If the process/filesystem cannot restore immediately, startup recovery
    // restores the backup before attempting to parse settings.json.
    {
        FakeFs fs;
        fs.files[path] = "old";
        fs.files[temp] = "new";
        fs.failInstallAfterBackup = true;
        fs.failBackupRestore = true;
        assert(!p2p::StoreFile::replacePreservingOriginal(temp, path, backup, fs.ops()));
        assert(!FakeFs::exists(path));
        assert(fs.files[backup] == "old");
        fs.failBackupRestore = false;
        assert(p2p::StoreFile::recoverBackup(path, backup, fs.ops()));
        assert(fs.files[path] == "old");
        assert(!FakeFs::exists(backup));
    }

    // A completed replacement interrupted only before backup cleanup keeps the
    // new primary and drops the stale backup on startup.
    {
        FakeFs fs;
        fs.files[path] = "new";
        fs.files[backup] = "old";
        assert(p2p::StoreFile::recoverBackup(path, backup, fs.ops()));
        assert(fs.files[path] == "new");
        assert(!FakeFs::exists(backup));
    }

    // First-run settings have no existing destination and remain a direct rename.
    {
        FakeFs fs;
        fs.files[temp] = "first";
        assert(p2p::StoreFile::replacePreservingOriginal(temp, path, backup, fs.ops()));
        assert(fs.files[path] == "first");
    }

    return 0;
}
