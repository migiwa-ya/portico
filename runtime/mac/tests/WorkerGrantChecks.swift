import Darwin
import Foundation

@main struct WorkerGrantChecks {
    static func checkLivePython(_ launcher: String, _ executable: String, _ teamID: String) throws {
        let uid = geteuid()
        precondition(uid != 0)
        let path = FileManager.default.currentDirectoryPath + "/peer.sock"
        var address = try socketAddress(path)
        let listener = try unixSocket()
        defer { close(listener); unlink(path) }
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(listener, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        precondition(bound == 0 && listen(listener, 1) == 0)
        try WorkerBridge.prepare(listener)
        let child = Process()
        child.executableURL = URL(fileURLWithPath: launcher)
        child.arguments = ["-I", "-B", "-c",
                           "import socket, sys; s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); s.recv(1)",
                           path]
        try child.run()
        defer { if child.isRunning { child.terminate() }; child.waitUntilExit() }
        var ready = pollfd(fd: listener, events: Int16(POLLIN), revents: 0)
        precondition(poll(&ready, 1, 5000) == 1)
        let peerFD = accept(listener, nil, nil)
        precondition(peerFD >= 0)
        defer { close(peerFD) }
        let expected = WorkerPeer(executable: executable, teamID: teamID)
        precondition(expected.authenticatedUID(peerFD, laneUIDs: [uid]) == uid)
        precondition(expected.authenticatedUID(peerFD, laneUIDs: [uid &+ 1]) == nil)
        precondition(WorkerPeer(executable: executable + "2", teamID: teamID)
                     .authenticatedUID(peerFD, laneUIDs: [uid]) == nil)
        let otherTeam = teamID == "AAAAAAAAAA" ? "BBBBBBBBBB" : "AAAAAAAAAA"
        precondition(WorkerPeer(executable: executable, teamID: otherTeam)
                     .authenticatedUID(peerFD, laneUIDs: [uid]) == nil)
    }

    static func checkClaimBatches() throws {
        let uid: uid_t = 420
        let other: uid_t = 421
        let streamUID: uid_t = 423
        var peers: [Int32: uid_t] = [:]
        var queue: [(Int32, WorkerBridge.Endpoint)] = []
        var clients: [Int32] = []
        defer { for client in clients { close(client) } }
        let expiry = Budget(milliseconds: 10_000).end
        let lane = "sample-first"
        func payload(_ lease: Int) -> Data {
            json(["lane_id": lane, "seat": lane, "driver": lane,
                  "operation": "first.passthrough", "lease": lease])
        }
        func request(_ operation: UInt8, _ assignment: Data, as uid: uid_t = uid,
                     expires: UInt64? = nil) throws -> Int32 {
            var sockets = [Int32](repeating: -1, count: 2)
            precondition(socketpair(AF_UNIX, SOCK_STREAM, 0, &sockets) == 0)
            let server = sockets[0]
            let client = sockets[1]
            clients.append(client)
            peers[server] = uid
            var start = (expires ?? expiry).bigEndian
            let data = Data([operation]) + withUnsafeBytes(of: &start) { Data($0) } + assignment
            try sendFrame(client, data: data, budget: Budget(milliseconds: 1_000))
            precondition(shutdown(client, SHUT_WR) == 0)
            queue.append((server, operation == 75 ? .credential : .control))
            return client
        }

        func next() -> (Int32, WorkerBridge.Endpoint)? {
            queue.isEmpty ? nil : queue.removeFirst()
        }

        func readResponse(_ client: Int32, count: Int) throws -> Data {
            let budget = Budget(milliseconds: 1_000)
            let data = count == 0 ? Data() : try exact(client, count: count, budget: budget)
            var peer = pollfd(fd: client, events: Int16(POLLIN), revents: 0)
            var byte: UInt8 = 0
            precondition(poll(&peer, 1, try! budget.remaining()) == 1)
            precondition(read(client, &byte, 1) == 0)
            return data
        }

        func expect(_ client: Int32, _ data: Data) throws {
            let actual = try readResponse(client, count: data.count)
            precondition(actual == data)
        }

        func keyFrame(_ value: String) -> Data {
            let data = Data(value.utf8)
            precondition(data.count < 256)
            return Data([0, 0, 0, UInt8(data.count)]) + data
        }

        var authenticated = 0
        let standard = SecretReference(try FileSource("standard"))
        let overrideItem = try standard.source.caller("alternate")
        let api = fixtureShape("api-key", ["prefix": "synthetic-"])
        func credential(_ shape: CredentialShape, values: [String: String] = [:], exact: Bool = false,
                        capacity: Int = 1, empty: Bool = false, callers: [uid_t: SecretReference] = [:]) -> LaneCredential {
            let rule = AssignmentRule(values: values, keys: exact ? ["lane_id", "request_id", "expires_at"] : nil)
            return LaneCredential(binding: standard, credentialShape: shape, callerItems: callers, concurrency: capacity,
                                  maximumLease: 600_000_000_000, assignment: rule, job: nil, onInvalid: empty ? .empty : .eof)
        }
        let streamLane = "sample-second"
        var streamJob = ["lane_id": streamLane, "seat": streamLane, "driver": streamLane,
                        "operation": "second.passthrough"]
        var bridge = WorkerBridge(credentials: [
            uid: credential(api, values: ["lane_id": lane, "seat": lane, "driver": lane,
                                          "operation": "first.passthrough"], capacity: 12),
            other: credential(api, callers: [501: overrideItem]),
            streamUID: credential(fixtureShape("oauth-refresh"), values: streamJob, capacity: 2)
        ], identify: { peers[$0] }, authenticate: { fd, laneUIDs, _ in
            authenticated += 1
            guard let uid = peers.removeValue(forKey: fd), laneUIDs.contains(uid) else { return nil }
            return uid
        })
        let wrongUID = try request(71, json(streamJob), as: uid)
        let registerStream = try request(71, json(streamJob), as: streamUID)
        streamJob["operation"] = "first.passthrough"
        let wrongOperation = try request(71, json(streamJob), as: streamUID)
        let registers = try (0..<12).map { try request(71, payload($0)) }
        let otherAssignment = json(["lease": "other-binding"])
        let registerOther = try request(71, otherAssignment, as: other)
        try bridge.handleBatch(next: next, record: { _ in }) { _, _, _ in
            preconditionFailure("control called source")
        }
        for client in registers + [registerOther, registerStream] { try expect(client, Data([1])) }
        for client in [wrongUID, wrongOperation] { try expect(client, Data()) }

        let revoked = try request(82, payload(11))
        let mismatch = try request(75, payload(99))
        let revokedClaim = try request(75, payload(11))
        let unknownPeer = try request(75, payload(0), as: 422)
        let keyClients = try (0..<10).map { try request(75, payload($0)) }
        let otherKey = try request(75, otherAssignment, as: other)
        let first = "synthetic-first-credential"
        let second = "synthetic-second-credential"
        var late: Int32?
        var reads: [uid_t] = []
        try bridge.handleBatch(next: next, record: { _ in }) { reader, _, _ in
            reads.append(reader)
            if reader == other { return Secret(second) }
            late = try! request(75, payload(10))
            return Secret(first)
        }
        precondition(reads == [uid, other])
        try expect(revoked, Data([1]))
        for client in [mismatch, revokedClaim, unknownPeer] { try expect(client, Data()) }
        for client in keyClients { try expect(client, keyFrame(first)) }
        try expect(otherKey, keyFrame(second))
        try bridge.handleBatch(next: next, record: { _ in }) { reader, _, _ in
            reads.append(reader)
            return Secret(second)
        }
        precondition(reads == [uid, other, uid])
        try expect(late!, keyFrame(second))

        let revokeFirst = try request(82, payload(0))
        let revokeSecond = try request(82, payload(1))
        let registerFirst = try request(71, payload(0))
        let registerSecond = try request(71, payload(1))
        let failed = try [request(75, payload(0)), request(75, payload(1))]
        try bridge.handleBatch(next: next, record: { _ in }) { reader, _, _ in
            reads.append(reader)
            return nil
        }
        for client in [revokeFirst, revokeSecond, registerFirst, registerSecond] {
            try expect(client, Data([1]))
        }
        for client in failed { try expect(client, Data()) }
        precondition(reads == [uid, other, uid, uid])
        let consumed = try request(75, payload(0))
        try bridge.handleBatch(next: next, record: { _ in }) { _, _, _ in
            preconditionFailure("failed read restored lease")
        }
        try expect(consumed, Data())
        // Revoke and re-register within one batch, as on a single-slot lane.
        var keys: [Int32] = []
        var forged: Int32?
        _ = try request(82, otherAssignment, as: other)
        for raw in ["501", "502", "null", nil, "true", "0", "-1", "4294967296", "501.0", #""501""#] {
            let job = Data((raw.map { "{\"caller_uid\":\($0)}" } ?? "{}").utf8)
            _ = try request(71, job, as: other)
            if raw == "502" { forged = try request(75, json(["caller_uid": 501]), as: other) }
            keys.append(try request(75, job, as: other))
            _ = try request(82, job, as: other)
        }
        var items: [SecretReference] = []
        try bridge.handleBatch(next: next, record: { _ in }) { reader, item, _ in
            precondition(reader == other)
            items.append(item)
            return Secret(item == overrideItem ? first : second)
        }
        precondition(items == [overrideItem, standard])
        try expect(forged!, Data())
        try expect(keys[0], keyFrame(first))
        for client in keys[1...3] { try expect(client, keyFrame(second)) }
        for client in keys.dropFirst(4) { try expect(client, Data()) }

        let shortExpiry = Budget(milliseconds: 250).end
        let shortLease = try request(71, payload(12), expires: shortExpiry)
        let tooLate = try request(75, payload(12))
        try bridge.handleBatch(next: next, record: { _ in }) { _, _, budget in
            precondition(budget.end == shortExpiry)
            while (try? budget.remaining()) != nil { usleep(1_000) }
            return Secret(first)
        }
        try expect(shortLease, Data([1]))
        try expect(tooLate, Data())
        precondition(authenticated == clients.count - 1)  // The unknown UID never reaches signature checks.

        let idle = (0..<17).map { _ -> Int32 in
            var sockets = [Int32](repeating: -1, count: 2)
            precondition(socketpair(AF_UNIX, SOCK_STREAM, 0, &sockets) == 0)
            peers[sockets[0]] = uid
            queue.append((sockets[0], .control))
            clients.append(sockets[1])
            return sockets[1]
        }
        var end = expiry.bigEndian
        let body = Data([82]) + withUnsafeBytes(of: &end) { Data($0) } + payload(0)
        var size = UInt32(body.count).bigEndian
        let wire = withUnsafeBytes(of: &size) { Data($0) } + body
        try sendBytes(idle[0], data: wire.prefix(2), budget: Budget(milliseconds: 500))
        try sendBytes(idle[1], data: wire, budget: Budget(milliseconds: 500))
        try sendBytes(idle[2], data: wire.dropLast(), budget: Budget(milliseconds: 500))
        let prompt = try request(71, otherAssignment, as: other, expires: Budget(milliseconds: 600).end)
        let promptKey = try request(75, otherAssignment, as: other)
        try bridge.handleBatch(next: next, record: { _ in }) { reader, _, _ in
            precondition(reader == other)
            return Secret(second)
        }
        try expect(prompt, Data([1]))
        try expect(promptKey, keyFrame(second))
        try expect(idle[16], Data())
        try sendBytes(idle[0], data: wire.dropFirst(2), budget: Budget(milliseconds: 500))
        precondition(shutdown(idle[0], SHUT_WR) == 0)
        try sendBytes(idle[1], data: Data([1]), budget: Budget(milliseconds: 500))
        precondition(shutdown(idle[1], SHUT_WR) == 0)
        for client in idle[3..<16] { precondition(shutdown(client, SHUT_WR) == 0) }
        try bridge.handleBatch(next: next, record: { _ in }) { _, _, _ in preconditionFailure() }
        try expect(idle[0], Data([1]))
        try expect(idle[1], Data())
        // A quiet listener must wake for the incomplete frame.
        var quiet = [Int32](repeating: -1, count: 2)
        precondition(socketpair(AF_UNIX, SOCK_STREAM, 0, &quiet) == 0)
        defer { for fd in quiet { close(fd) } }
        try bridge.handleBatch(listeners: [quiet[0]], next: next, record: { _ in }) { _, _, _ in preconditionFailure() }
        for client in idle[2..<16] { try expect(client, Data()) }

        // A slow read must not use up another peer's time to send its request.
        var delayed = [Int32](repeating: -1, count: 2)
        precondition(socketpair(AF_UNIX, SOCK_STREAM, 0, &delayed) == 0)
        clients.append(delayed[1])
        peers[delayed[0]] = uid
        queue.append((delayed[0], .control))
        let slowExpiry = Budget(milliseconds: 5_000).end
        let slow = try request(71, otherAssignment, as: other, expires: slowExpiry)
        let slowKey = try request(75, otherAssignment, as: other, expires: slowExpiry)
        try bridge.handleBatch(next: next, record: { _ in }) { _, _, _ in
            try! sendBytes(delayed[1], data: wire, budget: Budget(milliseconds: 500))
            precondition(shutdown(delayed[1], SHUT_WR) == 0)
            usleep(1_100_000)
            return Secret(second)
        }
        try expect(slow, Data([1]))
        try expect(slowKey, keyFrame(second))
        try bridge.handleBatch(next: next, record: { _ in }) { _, _, _ in preconditionFailure() }
        try expect(delayed[1], Data([1]))

        // A rejected value and an unavailable source have distinct wire results
        // only on the two lanes with a zero-frame policy.
        for (id, assignment, empty) in [(streamUID, json(["lane_id": streamLane, "seat": streamLane,
                "driver": streamLane, "operation": "second.passthrough"]), true),
                (other, otherAssignment, false), (uid_t(448), otherAssignment, true)] {
            let shape = id == streamUID ? fixtureShape("oauth-refresh") :
                (id == other ? api : fixtureShape("sample-config"))
            for available in [true, false] {
                var test = WorkerBridge(credentials: [id: credential(shape, empty: empty)],
                                        identify: { peers[$0] }, authenticate: { fd, _, _ in peers[fd] })
                let grant = try request(71, assignment, as: id)
                let key = try request(75, assignment, as: id)
                try test.handleBatch(next: next, record: { _ in }) { _, _, _ in
                    available ? Secret("invalid") : nil
                }
                try expect(grant, Data([1]))
                try expect(key, available && empty ? Data([0, 0, 0, 0]) : Data())
            }
        }

        var verifier = WorkerBridge(credentials: [
            453: credential(fixtureShape("sample-verify"), values: ["lane_id": "sample-verify"], exact: true)
        ], identify: { peers[$0] }, authenticate: { fd, _, _ in peers[fd] })
        let job = json(["lane_id": "sample-verify", "request_id": "test", "expires_at": 123])
        let wrong = try request(71, json(["lane_id": "sample-publish", "request_id": "test",
                                         "expires_at": 123]), as: 453)
        let lease = try request(71, job, as: 453)
        let key = try request(75, job, as: 453)
        let replay = try request(75, job, as: 453)
        try verifier.handleBatch(next: next, record: { _ in }) { uid, item, _ in
            precondition(uid == 453 && item == standard)
            return Secret("github_pat_fixture")
        }
        try expect(wrong, Data())
        try expect(lease, Data([1]))
        try expect(key, keyFrame("github_pat_fixture"))
        try expect(replay, Data())

        var processor = WorkerBridge(credentials: [
            454: credential(fixtureShape("sample-process"), values: ["lane_id": "sample-process"], exact: true)
        ], identify: { peers[$0] }, authenticate: { fd, _, _ in peers[fd] })
        let processAssignment = json(["lane_id": "sample-process", "request_id": "test", "expires_at": 123])
        let rejected = try request(71, job, as: 454)
        let grant = try request(71, processAssignment, as: 454)
        let claim = try request(75, processAssignment, as: 454)
        let again = try request(75, processAssignment, as: 454)
        let value = #"{"access_key_id":"EXAMPLE","secret_access_key":"a/b+="}"#
        precondition(fixtureShape("sample-process").permits(value))
        precondition(!fixtureShape("sample-process").permits(value, bootstrap: "EXAMPLE"))
        precondition(!fixtureShape("sample-process").permits("github_pat_fixture"))
        try processor.handleBatch(next: next, record: { _ in }) { uid, item, _ in
            precondition(uid == 454 && item == standard)
            return Secret(value)
        }
        try expect(rejected, Data())
        try expect(grant, Data([1]))
        try expect(claim, keyFrame(value))
        try expect(again, Data())
    }

    static func main() throws {
        func decodeJob(_ path: String) throws -> LaunchJob? {
            let raw = try StrictJSON.parse(json(["label": "job", "script": path, "config": "job.json"]))
            return try LaunchJob.decode(raw)
        }
        for path in ["runtime/mac/lane_entry.py", "presets/colab/relay.py", "runtime/a1_b.py"] {
            let job = try decodeJob(path)
            precondition(job?.script == path)
        }
        for path in ["job.py", "setup/job.py", "/runtime/job.py", "other/job.py", "runtime/../job.py", "runtime/./job.py",
                     "runtime//job.py", "runtime/a-b.py", "runtime/1job.py", "runtime/_job.py", "runtime/Job.py",
                     "runtime/job.py/", "runtime/job.py.py", "runtime/job.py\n", "presets/a\0b.py", "runtime/job"] {
            do {
                _ = try decodeJob(path)
                preconditionFailure("invalid script")
            } catch WireError.malformed {}
        }
        let verify = LaunchJob(label: "sample-verify", script: "presets/fixture/sample_verify_daemon.py", config: "sample-verify.json")
        let processJob = LaunchJob(label: "sample-process", script: "presets/fixture/sample_process_daemon.py", config: "sample-process.json")
        let publishJob = LaunchJob(label: "sample-publish", script: "presets/fixture/sample_publish_daemon.py", config: "sample-publish.json")
        var worker = WorkerPeer(executable: "/approved/Python", teamID: "ABCDE12345")
        precondition(!worker.deploymentJob(verify, pid: 123))
        worker.deployLabel = "local.example"
        var attempted = false
        let accepted = worker.deploymentJob(verify, pid: 123) { command in
            attempted = true
            precondition(command.executableURL?.path == "/bin/launchctl")
            precondition(command.arguments == ["print", "system/local.example.sample-verify"])
            throw WireError.unavailable
        }
        precondition(attempted && !accepted)
        let output = """
            program = /python
            arguments = {
                /python
                -I
                -B
                /root/python/presets/fixture/sample_verify_daemon.py
                /root
                /root/sample-verify.json
            }
            pid = 123
            """
        precondition(WorkerPeer.matchesJob(output, pid: 123, root: "/root", launcher: "/python", job: verify))
        precondition(!WorkerPeer.matchesJob(output, pid: 12, root: "/root", launcher: "/python", job: verify))
        for field in ["/python", "-I", "-B", "sample_verify_daemon.py", "sample-verify.json"] {
            let forged = output.replacingOccurrences(of: field, with: "other")
            precondition(!WorkerPeer.matchesJob(forged, pid: 123, root: "/root", launcher: "/python", job: verify))
        }
        let processor = output.replacingOccurrences(of: "sample_verify", with: "sample_process")
            .replacingOccurrences(of: "sample-verify", with: "sample-process")
        precondition(WorkerPeer.matchesJob(processor, pid: 123, root: "/root", launcher: "/python", job: processJob))
        precondition(!WorkerPeer.matchesJob(processor, pid: 123, root: "/root", launcher: "/python", job: publishJob))
        precondition(!WorkerPeer.matchesJob(output, pid: 123, root: "/root", launcher: "/python", job: processJob))
        let published = output.replacingOccurrences(of: "sample_verify", with: "sample_publish")
            .replacingOccurrences(of: "sample-verify", with: "sample-publish")
        precondition(WorkerPeer.matchesJob(published, pid: 123, root: "/root", launcher: "/python", job: publishJob))
        let swapped = published.replacingOccurrences(of: "-I", with: "-X")
            .replacingOccurrences(of: "-B", with: "-I").replacingOccurrences(of: "-X", with: "-B")
        for bad in [swapped, output, published + "\npid = 123", published.replacingOccurrences(of: "123", with: "12"),
                    published.replacingOccurrences(of: "-I", with: "-c"),
                    published.replacingOccurrences(of: "program = /python", with: "program = /other")] {
            precondition(!WorkerPeer.matchesJob(bad, pid: 123, root: "/root", launcher: "/python", job: publishJob))
        }
        let args = Array(CommandLine.arguments.dropFirst())
        if args.count == 3 {
            try checkLivePython(args[0], args[1], args[2])
        } else {
            precondition(args.isEmpty)
        }
        var sockets = [Int32](repeating: -1, count: 2)
        precondition(socketpair(AF_UNIX, SOCK_STREAM, 0, &sockets) == 0)
        defer { close(sockets[1]) }
        let peer = WorkerPeer(executable: "/approved/Python", teamID: "ABCDE12345")
        precondition(peer.authenticatedUID(sockets[0], laneUIDs: [geteuid()]) == nil)
        let row = LaneCredential(binding: SecretReference(try FileSource("test")), credentialShape: fixtureShape("api-key", ["prefix": "synthetic-"]),
                                 callerItems: [:], concurrency: 1, maximumLease: 1, assignment: AssignmentRule(values: [:], keys: nil),
                                 job: nil, onInvalid: .eof)
        var bridge = WorkerBridge(credentials: [geteuid(): row], authenticate: peer.authenticatedUID)
        try sendFrame(sockets[1], data: Data(repeating: 75, count: 10), budget: Budget(milliseconds: 500))
        precondition(shutdown(sockets[1], SHUT_WR) == 0)
        var incoming = [(sockets[0], WorkerBridge.Endpoint.credential)].makeIterator()
        try bridge.handleBatch(next: { incoming.next() }) { _, _, _ in
            preconditionFailure("unapproved executable reached credential endpoint")
        }
        var byte: UInt8 = 0
        precondition(recv(sockets[1], &byte, 1, MSG_DONTWAIT) == 0)
        precondition(peer.accepts(path: "/approved/Python", teamID: "ABCDE12345", valid: true))
        precondition(!peer.accepts(path: "/other/Python", teamID: "ABCDE12345", valid: true))
        precondition(!peer.accepts(path: "/approved/Python", teamID: "WRONG12345", valid: true))
        precondition(!peer.accepts(path: "/approved/Python", teamID: "ABCDE12345", valid: false))

        let laneUID: UInt32 = 420
        let otherUID: UInt32 = 421
        let assignment = Data([1])
        let otherAssignment = Data([2])
        var grant = WorkerGrant(laneUID: laneUID)
        precondition(!grant.register(uid: otherUID, assignment: assignment, expires: 10, now: 1))
        precondition(grant.register(uid: laneUID, assignment: assignment, expires: 10, now: 1))
        precondition(!grant.claim(uid: otherUID, assignment: assignment, now: 2))
        precondition(!grant.claim(uid: nil, assignment: assignment, now: 2))
        precondition(!grant.claim(uid: laneUID, assignment: otherAssignment, now: 2))
        precondition(grant.claim(uid: laneUID, assignment: assignment, now: 3))
        precondition(!grant.claim(uid: laneUID, assignment: assignment, now: 4))
        precondition(!grant.register(uid: laneUID, assignment: assignment, expires: 10, now: 4))
        precondition(grant.register(uid: laneUID, assignment: otherAssignment, expires: 20, now: 10))
        grant.revoke(uid: otherUID, assignment: otherAssignment)
        precondition(grant.claim(uid: laneUID, assignment: otherAssignment, now: 11))
        grant.revoke(uid: laneUID, assignment: otherAssignment)
        precondition(grant.register(uid: laneUID, assignment: assignment, expires: 20, now: 12))
        precondition(!grant.claim(uid: laneUID, assignment: assignment, now: 20))
        try checkClaimBatches()
        print("worker_grant_checks_ok")
    }
}
