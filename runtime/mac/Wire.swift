import os.log
import Darwin
import Foundation

let base = Bundle.main.executableURL?.resolvingSymlinksInPath().deletingLastPathComponent().path ?? ""

enum WireError: Error {
    case malformed, unavailable, timeout
}

struct Budget {
    let end: UInt64
    init(milliseconds: UInt32) {
        end = clock_gettime_nsec_np(CLOCK_MONOTONIC) + UInt64(milliseconds) * 1_000_000
    }
    init(absolute: UInt64) { end = absolute }
    func remaining() throws -> Int32 {
        let now = clock_gettime_nsec_np(CLOCK_MONOTONIC)
        guard now < end else { throw WireError.timeout }
        let millis = (end - now - 1) / 1_000_000 + 1
        guard millis <= UInt64(Int32.max) else { throw WireError.malformed }
        return Int32(millis)
    }
}

func socketAddress(_ path: String) throws -> sockaddr_un {
    var address = sockaddr_un()
    address.sun_family = sa_family_t(AF_UNIX)
    address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
    let bytes = Array(path.utf8CString)
    guard bytes.count <= MemoryLayout.size(ofValue: address.sun_path) else {
        throw WireError.malformed
    }
    withUnsafeMutableBytes(of: &address.sun_path) { dest in
        bytes.withUnsafeBytes { dest.copyBytes(from: $0) }
    }
    return address
}

func unixSocket() throws -> Int32 {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0 else { throw WireError.unavailable }
    if fcntl(fd, F_SETFD, FD_CLOEXEC) == -1 {
        close(fd)
        throw WireError.unavailable
    }
    return fd
}

func exact(_ fd: Int32, count: Int, budget: Budget) throws -> Data {
    var data = Data(count: count)
    try data.withUnsafeMutableBytes { (raw: UnsafeMutableRawBufferPointer) in
        var offset = 0
        while offset < count {
            var p = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let ready = poll(&p, 1, try budget.remaining())
            if ready == 0 { throw WireError.timeout }
            if ready < 0 && errno == EINTR { continue }
            guard ready > 0 else { throw WireError.unavailable }
            let n = read(fd, raw.baseAddress!.advanced(by: offset), count - offset)
            if n < 0 && (errno == EINTR || errno == EAGAIN) { continue }
            guard n > 0 else { throw WireError.unavailable }
            offset += n
        }
    }
    return data
}

func sendBytes(_ fd: Int32, data: Data, budget: Budget) throws {
    try data.withUnsafeBytes { (raw: UnsafeRawBufferPointer) in
        var offset = 0
        while offset < raw.count {
            var p = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
            let ready = poll(&p, 1, try budget.remaining())
            if ready == 0 { throw WireError.timeout }
            if ready < 0 && errno == EINTR { continue }
            guard ready > 0 else { throw WireError.unavailable }
            let n = write(fd, raw.baseAddress!.advanced(by: offset), min(4096, raw.count - offset))
            if n < 0 && (errno == EINTR || errno == EAGAIN) { continue }
            guard n > 0 else { throw WireError.unavailable }
            offset += n
        }
    }
}

func unsigned(_ data: Data) -> UInt32 {
    data.reduce(0) { ($0 << 8) | UInt32($1) }
}

func frame(_ fd: Int32, limit: Int, budget: Budget) throws -> Data {
    let length = Int(unsigned(try exact(fd, count: 4, budget: budget)))
    guard length > 0, length <= limit else { throw WireError.malformed }
    return try exact(fd, count: length, budget: budget)
}

func sendFrame(_ fd: Int32, data: Data, budget: Budget) throws {
    var size = UInt32(data.count).bigEndian
    try sendBytes(fd, data: Data(bytes: &size, count: 4), budget: budget)
    try sendBytes(fd, data: data, budget: budget)
}

func json(_ dict: [String: Any]) -> Data {
    // Every call supplies a JSON-compatible dictionary.
    (try? JSONSerialization.data(withJSONObject: dict, options: [.sortedKeys])) ??
        Data("{\"error\":\"upstream_failure\"}".utf8)
}


// Profiles are installation metadata, never supplied by a transport caller.
func protectedProfileBytes(_ path: String, limit: Int = 4096, mode: mode_t = 0o444) throws -> Data {
    let parts = path.split(separator: "/", omittingEmptySubsequences: false)
    guard parts.first == "", parts.count >= 2,
          parts.dropFirst().allSatisfy({ !$0.isEmpty && $0 != "." && $0 != ".." }) else {
        throw WireError.malformed
    }
    var parent = open("/", O_RDONLY | O_DIRECTORY | O_CLOEXEC)
    guard parent >= 0 else { throw WireError.unavailable }
    defer { close(parent) }
    for (index, part) in parts.dropFirst().enumerated() {
        let last = index == parts.count - 2
        let flags = O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK | (last ? 0 : O_DIRECTORY)
        let next = openat(parent, String(part), flags)
        guard next >= 0 else { throw WireError.unavailable }
        close(parent)
        parent = next
        var info = stat()
        guard fstat(parent, &info) == 0, info.st_uid == 0, info.st_mode & 0o7022 == 0,
              info.st_mode & S_IFMT == (last ? S_IFREG : S_IFDIR) else { throw WireError.unavailable }
        errno = 0
        if let acl = acl_get_fd_np(parent, ACL_TYPE_EXTENDED) {
            acl_free(UnsafeMutableRawPointer(acl))
            throw WireError.unavailable
        }
        guard errno == ENOENT else { throw WireError.unavailable }
        if last {
            guard info.st_nlink == 1, info.st_mode & 0o777 == mode, (1...limit).contains(Int(info.st_size))
                  else { throw WireError.unavailable }
            let result = try exact(parent, count: Int(info.st_size), budget: Budget(milliseconds: 100))
            var extra: UInt8 = 0
            guard read(parent, &extra, 1) == 0 else { throw WireError.unavailable }
            return result
        }
    }
    throw WireError.unavailable
}


// Foundation accepts duplicate members. Scan JSON string tokens and scope
// keys to their containing object after Foundation has checked JSON syntax.
func uniqueJSON(_ data: Data) throws -> Any {
    guard !data.starts(with: [0xef, 0xbb, 0xbf]), !data.contains(0),
          let source = String(data: data, encoding: .utf8) else { throw WireError.malformed }
    let value = try JSONSerialization.jsonObject(with: data)
    let tokens = try NSRegularExpression(pattern: #""(?:[^"\\]|\\.)*"\s*:?|[{}]"#)
    var objects: [Set<Data>] = []
    for match in tokens.matches(in: source, range: NSRange(source.startIndex..., in: source)) {
        guard let range = Range(match.range, in: source) else { throw WireError.malformed }
        let token = source[range]
        if token == "{" { objects.append([]) }
        else if token == "}" {
            guard !objects.isEmpty else { throw WireError.malformed }
            objects.removeLast()
        } else if token.last == ":" {
            let encoded = Data(token.dropLast().trimmingCharacters(in: .whitespacesAndNewlines).utf8)
            let key = try JSONDecoder().decode(String.self, from: encoded)
            guard !objects.isEmpty, objects[objects.count - 1].insert(Data(key.utf8)).inserted else {
                throw WireError.malformed
            }
        }
    }
    return value
}

func protectedSecret(_ name: String, uid: uid_t, gid: gid_t, limit: Int, root: String = base) -> Data? {
    guard validSecretName(name) else { return nil }
    let directory = open(root + "/secrets", O_RDONLY | O_NOFOLLOW | O_DIRECTORY | O_CLOEXEC)
    guard directory >= 0 else { return nil }
    defer { close(directory) }
    let fd = openat(directory, name,
                    O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
    guard fd >= 0 else { return nil }
    defer { close(fd) }
    for (descriptor, type, mode) in [(directory, S_IFDIR, 0o700), (fd, S_IFREG, 0o600)] {
        var info = stat()
        guard fstat(descriptor, &info) == 0, info.st_uid == uid, info.st_gid == gid,
              info.st_mode & S_IFMT == mode_t(type), info.st_mode & 0o7777 == mode_t(mode),
              type != S_IFREG || info.st_nlink == 1 else { return nil }
        errno = 0
        if let acl = acl_get_fd_np(descriptor, ACL_TYPE_EXTENDED) {
            acl_free(UnsafeMutableRawPointer(acl))
            return nil
        }
        guard errno == ENOENT else { return nil }
    }
    var info = stat()
    guard fstat(fd, &info) == 0, (1...limit).contains(Int(info.st_size)),
          let data = try? exact(fd, count: Int(info.st_size), budget: Budget(milliseconds: 100)) else { return nil }
    var extra: UInt8 = 0
    guard read(fd, &extra, 1) == 0 else { return nil }
    return data
}

struct BridgeEvent: Equatable {
    let rawValue: String
    init(rawValue: StaticString) { self.rawValue = rawValue.description }

    static let bridge_accept_failed = BridgeEvent(rawValue: "bridge_accept_failed")
    static let bridge_stopped = BridgeEvent(rawValue: "bridge_stopped")
    static let bridge_peer_uid_failed = BridgeEvent(rawValue: "bridge_peer_uid_failed")
    static let bridge_peer_executable_failed = BridgeEvent(rawValue: "bridge_peer_executable_failed")
    static let bridge_peer_team_failed = BridgeEvent(rawValue: "bridge_peer_team_failed")
    static let bridge_peer_signature_failed = BridgeEvent(rawValue: "bridge_peer_signature_failed")
    static let bridge_peer_verified = BridgeEvent(rawValue: "bridge_peer_verified")
    static let bridge_assignment_failed = BridgeEvent(rawValue: "bridge_assignment_failed")
    static let bridge_lease_failed = BridgeEvent(rawValue: "bridge_lease_failed")
    static let bridge_registered = BridgeEvent(rawValue: "bridge_registered")
    static let bridge_revoked = BridgeEvent(rawValue: "bridge_revoked")
    static let bridge_revoke_no_match = BridgeEvent(rawValue: "bridge_revoke_no_match")
    static let bridge_claimed = BridgeEvent(rawValue: "bridge_claimed")
    static let bridge_bootstrap_failed = BridgeEvent(rawValue: "bridge_bootstrap_failed")
    static let bridge_bootstrap_read = BridgeEvent(rawValue: "bridge_bootstrap_read")
    static let bridge_credential_trimmed = BridgeEvent(rawValue: "bridge_credential_trimmed")
    static let bridge_credential_equals_bootstrap = BridgeEvent(rawValue: "bridge_credential_equals_bootstrap")
    static let bridge_credential_prefix_invalid = BridgeEvent(rawValue: "bridge_credential_prefix_invalid")
    static let bridge_credential_reserved_prefix = BridgeEvent(rawValue: "bridge_credential_reserved_prefix")
    static let bridge_credential_length_invalid = BridgeEvent(rawValue: "bridge_credential_length_invalid")
    static let bridge_credential_charset_invalid = BridgeEvent(rawValue: "bridge_credential_charset_invalid")
    static let bridge_send_failed = BridgeEvent(rawValue: "bridge_send_failed")
    static let bridge_key_sent = BridgeEvent(rawValue: "bridge_key_sent")
}

func recordBridge(_ event: BridgeEvent) {
    os_log("%{public}@", log: bridgeLog, type: .default, event.rawValue)
}

private let bridgeLog = OSLog(subsystem: "portico-worker-bridge", category: "stages")
