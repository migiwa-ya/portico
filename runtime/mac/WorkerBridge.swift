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

    private let credentials: [uid_t: LaneCredential]
    private let authenticate: Authenticate
    private var grants: [uid_t: WorkerGrant]

    init(credentials: [uid_t: LaneCredential], authenticate: @escaping Authenticate) {
        self.credentials = credentials
        self.authenticate = authenticate
        grants = Dictionary(uniqueKeysWithValues: credentials.map { uid, row in
            (uid, WorkerGrant(laneUID: uid, capacity: row.concurrency))
        })
    }

    mutating func handle(_ fd: Int32, endpoint: Endpoint,
                         record: (BridgeEvent) -> Void = recordBridge,
                         resolve: (uid_t, SecretReference, Budget) -> Secret?) throws {
        if let claim = try admit(fd, endpoint: endpoint, record: record) {
            try resolveClaims([claim], record: record, resolve: resolve)
        }
    }

    // The listener supplies an initial connection and then only queued connections.
    // Ownership transfers here so control acknowledgments and refused claims can close promptly.
    mutating func handleBatch(next: () throws -> (Int32, Endpoint)?,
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
        while clock_gettime_nsec_np(CLOCK_MONOTONIC) < collectUntil, let (fd, endpoint) = try next() {
            if let claim = try? admit(fd, endpoint: endpoint, record: record) {
                if pending[claim.key] == nil { order.append(claim.key) }
                pending[claim.key, default: []].append(claim)
                collectUntil = min(collectUntil, claim.expires)
            } else {
                close(fd)
            }
        }

        // All claims in the batch arrived before the fresh read starts.
        // A later connection waits in the listener for the next batch.
        for key in order {
            guard let group = pending.removeValue(forKey: key) else { continue }
            defer { for claim in group { close(claim.fd) } }
            let now = clock_gettime_nsec_np(CLOCK_MONOTONIC)
            let live = group.filter { $0.expires > now }
            try? resolveClaims(live, record: record, resolve: resolve)
        }
    }

    private mutating func admit(_ fd: Int32, endpoint: Endpoint,
                                record: (BridgeEvent) -> Void) throws -> Claim? {
        guard let uid = authenticate(fd, Set(grants.keys), record),
              let row = credentials[uid], var grant = grants[uid] else { throw WireError.unavailable }
        guard fcntl(fd, F_SETFL, O_NONBLOCK) == 0 else {
            record(.bridge_assignment_failed)
            throw WireError.unavailable
        }
        let admission = Budget(milliseconds: 1_000)
        let request: Data
        do {
            request = try frame(fd, limit: 8_192, budget: admission)
            guard request.count > 9 else { throw WireError.malformed }
            var peer = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            var extra: UInt8 = 0
            guard poll(&peer, 1, try admission.remaining()) > 0,
                  read(fd, &extra, 1) == 0 else { throw WireError.malformed }
        } catch {
            record(.bridge_assignment_failed)
            throw error
        }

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
