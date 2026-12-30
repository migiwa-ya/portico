import CoreFoundation
import Darwin
import Foundation

/// Credential-only worker request handling. The two listeners have separate
/// paths so Seatbelt can grant the worker access only to the claim endpoint.
struct WorkerBridge {
    enum Endpoint {
        case control, credential
    }

    typealias Authenticate = (Int32, Set<uid_t>, (BridgeEvent) -> Void) -> uid_t?

    private struct ReadKey: Hashable {
        let uid: uid_t
        let item: SecretReference
    }

    private struct Claim {
        let fd: Int32
        let key: ReadKey
        let expires: UInt64
    }

    private static let maxWaitingPerUID = 16

    private struct Request {
        static let maxFrame = 8_192
        let uid: uid_t
        let endpoint: Endpoint
        var deadline: Budget
        var data = Data()

        mutating func receive(_ fd: Int32) throws -> Data? {
            var buffer = [UInt8](repeating: 0, count: 4 + Self.maxFrame + 1)
            while true {
                _ = try deadline.remaining()
                let n = read(fd, &buffer, buffer.count - data.count)
                if n < 0 && errno == EINTR { continue }
                if n < 0 && errno == EAGAIN { return nil }
                guard n >= 0 else { throw WireError.unavailable }
                if n == 0 {
                    guard data.count >= 4, data.count == 4 + Int(unsigned(data.prefix(4)))
                        else { throw WireError.malformed }
                    return Data(data.dropFirst(4))
                }
                data.append(buffer, count: n)
                if data.count >= 4 {
                    let size = Int(unsigned(data.prefix(4)))
                    guard (10...Self.maxFrame).contains(size), data.count <= 4 + size else { throw WireError.malformed }
                }
            }
        }
    }

    private var waiting: [Int32: Request] = [:]
    private let credentials: [uid_t: LaneCredential]
    private let identify: (Int32) -> uid_t?
    private let authenticate: Authenticate
    private var grants: [uid_t: WorkerGrant]

    init(credentials: [uid_t: LaneCredential],
         identify: @escaping (Int32) -> uid_t? = { WorkerPeer.auditToken($0)?.val.1 },
         authenticate: @escaping Authenticate) {
        self.credentials = credentials
        self.identify = identify
        self.authenticate = authenticate
        grants = Dictionary(uniqueKeysWithValues: credentials.map { uid, row in
            (uid, WorkerGrant(laneUID: uid, capacity: row.concurrency))
        })
    }

    static func prepare(_ listener: Int32) throws {
        guard listen(listener, SOMAXCONN) == 0, fcntl(listener, F_SETFL, O_NONBLOCK) == 0
            else { throw WireError.unavailable }
    }

    private mutating func readyPeers(_ listeners: [Int32]) throws -> [Int32] {
        var peers = (listeners + waiting.keys).map { pollfd(fd: $0, events: Int16(POLLIN), revents: 0) }
        if peers.isEmpty { return [] }
        let earliest = waiting.values.map { $0.deadline.end }.min()
        while true {
            let wait = earliest.map { (try? Budget(absolute: $0).remaining()) ?? 0 } ?? -1
            let timeout: Int32 = listeners.isEmpty ? 0 : wait
            let ready = poll(&peers, nfds_t(peers.count), timeout)
            if ready < 0 && errno == EINTR { continue }
            let failed = Int16(POLLERR | POLLHUP | POLLNVAL)
            guard ready >= 0, peers.prefix(listeners.count).allSatisfy({ $0.revents & failed == 0 })
                else { throw WireError.unavailable }
            break
        }
        let now = clock_gettime_nsec_np(CLOCK_MONOTONIC)
        for (fd, request) in waiting where request.deadline.end <= now {
            waiting.removeValue(forKey: fd)
            close(fd)
        }
        return peers.dropFirst(listeners.count).filter { $0.revents != 0 && waiting[$0.fd] != nil }.map { $0.fd }
    }

    mutating func handleBatch(listeners: [Int32] = [], next: () throws -> (Int32, Endpoint)?,
                              record: (BridgeEvent) -> Void = recordBridge,
                              resolve: (uid_t, SecretReference, Budget) -> Secret?) throws {
        var pending: [ReadKey: [Claim]] = [:]
        var order: [ReadKey] = []
        var collectUntil = UInt64.max
        defer {
            for group in pending.values {
                for claim in group { close(claim.fd) }
            }
        }
        let ready = try readyPeers(listeners)
        var resumed = ready.makeIterator()
        // A continuous stream of accepts must not postpone a fresh read.
        for _ in 0..<(ready.count + 128) {
            if clock_gettime_nsec_np(CLOCK_MONOTONIC) >= collectUntil { break }
            let fd: Int32
            var request: Request
            if let peer = resumed.next() {
                fd = peer
                guard let queued = waiting.removeValue(forKey: fd) else { continue }
                request = queued
            } else {
                guard let (accepted, endpoint) = try next() else { break }
                fd = accepted
                let deadline = Budget(milliseconds: 1_000)
                // Defer signature and job checks until the peer has sent a complete request.
                guard let uid = identify(fd), credentials[uid] != nil else {
                    record(.bridge_peer_uid_failed)
                    close(fd)
                    continue
                }
                guard fcntl(fd, F_SETFL, O_NONBLOCK) == 0,
                      waiting.values.lazy.filter({ $0.uid == uid }).count < Self.maxWaitingPerUID else {
                    close(fd)
                    continue
                }
                request = Request(uid: uid, endpoint: endpoint, deadline: deadline)
            }
            let frame: Data
            do {
                guard let data = try request.receive(fd) else {
                    waiting[fd] = request
                    continue
                }
                frame = data
            } catch {
                record(.bridge_assignment_failed)
                close(fd)
                continue
            }
            if let claim = try? admit(fd, uid: request.uid, endpoint: request.endpoint, request: frame,
                                      admission: request.deadline, record: record) {
                if pending[claim.key] == nil { order.append(claim.key) }
                pending[claim.key, default: []].append(claim)
                collectUntil = min(collectUntil, claim.expires, Budget(milliseconds: 10).end)
            } else {
                close(fd)
            }
        }

        // Claims arriving during a read require a fresh read.
        let paused = clock_gettime_nsec_np(CLOCK_MONOTONIC)
        defer {
            // Peers may have sent their requests while this loop could not read them.
            let elapsed = clock_gettime_nsec_np(CLOCK_MONOTONIC) - paused
            for (fd, request) in waiting {
                waiting[fd]?.deadline = Budget(absolute: request.deadline.end + elapsed)
            }
        }
        for key in order {
            guard let group = pending.removeValue(forKey: key) else { continue }
            defer { for claim in group { close(claim.fd) } }
            let now = clock_gettime_nsec_np(CLOCK_MONOTONIC)
            let live = group.filter { $0.expires > now }
            try? resolveClaims(live, record: record, resolve: resolve)
        }
    }

    private mutating func admit(_ fd: Int32, uid: uid_t, endpoint: Endpoint, request: Data,
                                admission: Budget, record: (BridgeEvent) -> Void) throws -> Claim? {
        guard authenticate(fd, [uid], record) == uid,
              let row = credentials[uid], var grant = grants[uid] else { throw WireError.unavailable }

        func acknowledge() throws {
            do {
                try sendBytes(fd, data: Data([1]), budget: admission)
            } catch {
                record(.bridge_send_failed)
                throw error
            }
        }

        let assignment = Data(request.dropFirst(9))
        let checked = try row.assignment.check(assignment)
        let now = clock_gettime_nsec_np(CLOCK_MONOTONIC)
        guard now < admission.end else { throw WireError.timeout }
        switch (endpoint, request[0]) {
        case (.control, 71): // G: register
            let expires = request[1..<9].reduce(UInt64(0)) { ($0 << 8) | UInt64($1) }
            guard expires > now, expires - now <= row.maximumLease,
                  grant.register(uid: uid, assignment: assignment, expires: expires, now: now)
                  else { record(.bridge_lease_failed); throw WireError.unavailable }
            grants[uid] = grant
            try acknowledge()
            record(.bridge_registered)
        case (.control, 82): // R: revoke
            let revoked = grant.revoke(uid: uid, assignment: assignment)
            grants[uid] = grant
            try acknowledge()
            record(revoked ? .bridge_revoked : .bridge_revoke_no_match)
        case (.credential, 75): // K: claim
            guard let expires = grant.claimExpiry(uid: uid, assignment: assignment, now: now, record: record)
                  else { throw WireError.unavailable }
            grants[uid] = grant
            guard let job = try checked ?? (uniqueJSON(assignment) as? [String: Any]) else { throw WireError.malformed }
            var item = row.binding
            // WorkerAssignment serializes a missing caller as JSON null.
            if let raw = job["caller_uid"], !(raw is NSNull) {
                guard let number = raw as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
                      !CFNumberIsFloatType(number), let caller = number as? uid_t, caller > 0
                      else { throw WireError.malformed }
                item = row.callerItems[caller] ?? item
            }
            record(.bridge_claimed)
            return Claim(fd: fd, key: ReadKey(uid: uid, item: item), expires: expires)
        default:
            record(.bridge_assignment_failed)
            throw WireError.malformed
        }
        return nil
    }

    private func resolveClaims(_ claims: [Claim], record: (BridgeEvent) -> Void,
                               resolve: (uid_t, SecretReference, Budget) -> Secret?) throws {
        guard let first = claims.first else { return }
        let budget = Budget(absolute: min(claims.map { $0.expires }.min() ?? first.expires,
                                          Budget(milliseconds: 5_000).end))
        _ = try budget.remaining()
        guard let secret = resolve(first.key.uid, first.key.item, budget) else { throw WireError.unavailable }
        _ = try budget.remaining()
        let frame = try credentialFrame(secret, uid: first.key.uid, record: record)
        for claim in claims {
            let budget = Budget(absolute: min(claim.expires, Budget(milliseconds: 1_000).end))
            do {
                try sendFrame(claim.fd, data: frame, budget: budget)
                if !frame.isEmpty { record(.bridge_key_sent) }
            } catch {
                record(.bridge_send_failed)
                if claims.count == 1 { throw error }
            }
        }
    }

    private func credentialFrame(_ secret: Secret, uid: uid_t, record: (BridgeEvent) -> Void) throws -> Data {
        guard let row = credentials[uid] else { throw WireError.unavailable }
        let shape = row.credentialShape
        guard let checked = shape.validate(secret, record: record) else {
            if row.onInvalid == .empty { return Data() }
            throw WireError.unavailable
        }
        return Data(checked.utf8)
    }
}
