import Foundation

// Isolate WorkerGrant from Wire's Darwin sockets and system log.
enum BridgeEvent { case bridge_assignment_failed, bridge_lease_failed }
func recordBridge(_ event: BridgeEvent) {}

@main struct LeaseChecks {
    static func main() {
        let uid: UInt32 = 420
        // Expiries arrive in assignment order: a, b, c.
        let expiries = Dictionary(uniqueKeysWithValues: zip("abc", CommandLine.arguments.dropFirst().map { UInt64($0)! }))
        while let line = readLine() {
            let fields = line.split(separator: " ")
            var grant = WorkerGrant(laneUID: uid, capacity: Int(fields[0])!)
            var now: UInt64 = 0
            var result = ""
            for step in fields.dropFirst() {
                let name = step.last!
                let assignment = Data(String(name).utf8)
                let accepted: Bool
                switch step.first {
                case "T":
                    now += 1
                    result.append("-")
                    continue
                case "G":
                    accepted = grant.register(uid: uid, assignment: assignment,
                                              expires: expiries[name]!, now: now)
                case "K":
                    accepted = grant.claim(uid: uid, assignment: assignment, now: now)
                case "R":
                    // WorkerBridge acknowledges even a revoke with no matching grant.
                    grant.revoke(uid: uid, assignment: assignment)
                    accepted = true
                default:
                    preconditionFailure("Unknown lease operation")
                }
                result.append(accepted ? "1" : "0")
            }
            print(result)
        }
    }
}
