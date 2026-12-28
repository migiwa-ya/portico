import Darwin
import Foundation

private func activate(_ name: String) throws -> Int32 {
    let placeholder = UnsafeMutablePointer<Int32>.allocate(capacity: 1)
    defer { placeholder.deallocate() }
    var sockets = placeholder
    var count = 0
    guard launch_activate_socket(name, &sockets, &count) == 0, sockets != placeholder else {
        throw WireError.unavailable
    }
    defer { free(sockets) }
    guard count == 1 else {
        for index in 0..<count { close(sockets[index]) }
        throw WireError.unavailable
    }
    return sockets[0]
}

@main struct WorkerBridgeService {
    static func main() {
        signal(SIGPIPE, SIG_IGN)
        unsetenv("RUST_LOG")
        do {
            let identityBytes = try protectedProfileBytes(base + "/bridge-identity.json")
            let pythonBytes = try protectedProfileBytes(base + "/python-release.json")
            guard let identity = try uniqueJSON(identityBytes) as? [String: UInt32],
                  let bridgeUID = identity["uid"], bridgeUID != 0,
                  geteuid() == bridgeUID, getegid() == bridgeUID,
                  let python = try uniqueJSON(pythonBytes) as? [String: String],
                  let executable = python["executable"], let teamID = python["team_id"] else {
                throw WireError.unavailable
            }
            let credentials = try LaneCredential.load(base + "/lane-bindings.json")
            var peer = WorkerPeer(executable: executable, teamID: teamID)
            peer.jobs = credentials.compactMapValues { $0.job }
            if !peer.jobs.isEmpty {
                let gateway = try protectedProfileBytes(base + "/gateway-settings.json", limit: 65_536)
                guard let metadata = try uniqueJSON(gateway) as? [String: Any],
                      let label = metadata["label"] as? String,
                      label.range(of: #"^[a-zA-Z0-9.-]+\z"#, options: .regularExpression) != nil
                      else { throw WireError.malformed }
                peer.deployLabel = label
            }
            var bridge = WorkerBridge(credentials: credentials, authenticate: peer.authenticatedUID)
            let control = try activate("WorkerControl")
            defer { close(control) }
            let credential = try activate("WorkerKey")
            defer { close(credential) }
            var listeners = [pollfd(fd: control, events: Int16(POLLIN), revents: 0),
                             pollfd(fd: credential, events: Int16(POLLIN), revents: 0)]
            for listener in listeners {
                guard fcntl(listener.fd, F_SETFL, O_NONBLOCK) == 0 else { throw WireError.unavailable }
            }
            var readyListeners: [Int32] = []
            while true {
                var timeout: Int32 = -1
                try bridge.handleBatch(next: {
                    while true {
                        if readyListeners.isEmpty {
                            let ready = poll(&listeners, nfds_t(listeners.count), timeout)
                            if ready < 0 && errno == EINTR { continue }
                            guard ready >= 0 else { throw WireError.unavailable }
                            if ready == 0 { return nil }
                            if listeners.contains(where: { $0.revents & Int16(POLLERR | POLLHUP | POLLNVAL) != 0 }) {
                                throw WireError.unavailable
                            }
                            readyListeners = listeners.filter { $0.revents & Int16(POLLIN) != 0 }.map { $0.fd }
                            if readyListeners.isEmpty { continue }
                        }
                        let listener = readyListeners.removeFirst()
                        let fd = accept(listener, nil, nil)
                        if fd < 0 {
                            if errno == EINTR { readyListeners.insert(listener, at: 0) }
                            else if errno != EAGAIN { recordBridge(.bridge_accept_failed) }
                            continue
                        }
                        timeout = 0
                        return (fd, listener == control ? .control : .credential)
                    }
                }) { uid, item, budget in
                    guard let row = credentials[uid] else { return nil }
                    return item.source.resolve(uid: bridgeUID, gid: bridgeUID, budget: budget,
                                               maximum: row.credentialShape.maximum)
                }
            }
        } catch {
            recordBridge(.bridge_stopped)
            exit(1)
        }
    }
}
