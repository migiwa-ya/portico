import Foundation

/// One lane's pending assignments and leases. The bridge serializes transitions.
struct WorkerGrant {
    let laneUID: UInt32
    private let capacity: Int
    private var pending: [Data: (expires: UInt64, consumed: Bool)] = [:]

    init(laneUID: UInt32, capacity: Int = 1) {
        self.laneUID = laneUID
        self.capacity = capacity
    }

    mutating func register(uid: UInt32?, assignment: Data, expires: UInt64, now: UInt64) -> Bool {
        guard matches(uid), !assignment.isEmpty, expires > now else { return false }
        pending = pending.filter { now < $0.value.expires }
        guard pending[assignment] == nil, pending.count < capacity else { return false }
        pending[assignment] = (expires, false)
        return true
    }

    mutating func claim(uid: UInt32?, assignment: Data, now: UInt64) -> Bool {
        claimExpiry(uid: uid, assignment: assignment, now: now) != nil
    }

    mutating func claimExpiry(uid: UInt32?, assignment: Data, now: UInt64,
                              record: (BridgeEvent) -> Void = recordBridge) -> UInt64? {
        guard matches(uid), !pending.isEmpty else { record(.bridge_lease_failed); return nil }
        guard let grant = pending[assignment] else { record(.bridge_assignment_failed); return nil }
        guard !grant.consumed, now < grant.expires else { record(.bridge_lease_failed); return nil }
        pending[assignment]?.consumed = true
        return grant.expires
    }

    @discardableResult
    mutating func revoke(uid: UInt32?, assignment: Data) -> Bool {
        guard matches(uid) else { return false }
        return pending.removeValue(forKey: assignment) != nil
    }

    private func matches(_ uid: UInt32?) -> Bool {
        laneUID != 0 && uid == laneUID
    }
}
