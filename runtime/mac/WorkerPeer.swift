import Darwin
import Foundation
import Security

struct WorkerPeer {
    let executable: String
    let teamID: String
    var deployLabel: String?
    var jobs: [uid_t: LaunchJob] = [:]

    // Match the audit token to the system job and its fixed launch arguments.
    // The bridge runs under a different UID and cannot read KERN_PROCARGS2.
    static func matchesJob(_ output: String, pid: UInt32, root: String, launcher: String, job: LaunchJob) -> Bool {
        let lines = output.split(separator: "\n").map { $0.trimmingCharacters(in: .whitespaces) }
        guard lines.filter({ $0.hasPrefix("program = ") }) == ["program = " + launcher],
              pid > 0, lines.filter({ $0.hasPrefix("pid = ") }) == ["pid = \(pid)"],
              lines.filter({ $0 == "arguments = {" }).count == 1,
              let start = lines.firstIndex(of: "arguments = {") else { return false }
        let arguments = [launcher, "-I", "-B", root + "/python/" + job.script,
                         root, root + "/" + job.config, "}"]
        return lines.dropFirst(start + 1).starts(with: arguments)
    }

    func deploymentJob(_ job: LaunchJob, pid: UInt32, run: (Process) throws -> Void = { try $0.run() }) -> Bool {
        guard let label = deployLabel else { return false }
        let home = URL(fileURLWithPath: executable).deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent()
        let command = Process()
        let pipe = Pipe()
        command.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        command.arguments = ["print", "system/" + label + "." + job.label]
        command.environment = ["LC_ALL": "C"]
        command.standardOutput = pipe
        command.standardError = FileHandle.nullDevice
        do { try run(command) } catch { return false }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        command.waitUntilExit()
        guard command.terminationReason == .exit, command.terminationStatus == 0,
              let output = String(data: data, encoding: .utf8) else { return false }
        return Self.matchesJob(output, pid: pid, root: base,
                               launcher: home.path + "/bin/python" + home.lastPathComponent, job: job)
    }

    func accepts(path: String, teamID: String?, valid: Bool) -> Bool {
        valid && path == executable && teamID == self.teamID
    }

    static func auditToken(_ fd: Int32) -> audit_token_t? {
        var token = audit_token_t()
        var size = socklen_t(MemoryLayout.size(ofValue: token))
        guard getsockopt(fd, 0, 0x006, &token, &size) == 0,
              size == MemoryLayout.size(ofValue: token) else { return nil }
        return token
    }

    func authenticatedUID(_ fd: Int32, laneUIDs: Set<uid_t>, record: (BridgeEvent) -> Void = recordBridge) -> uid_t? {
        guard var token = Self.auditToken(fd) else { record(.bridge_peer_uid_failed); return nil }
        let uid = token.val.1
        guard uid != 0, laneUIDs.contains(uid) else { record(.bridge_peer_uid_failed); return nil }

        let attributes = [kSecGuestAttributeAudit as String: Data(bytes: &token, count: MemoryLayout<audit_token_t>.size)]
        var code: SecCode?
        guard SecCodeCopyGuestWithAttributes(nil, attributes as CFDictionary, [], &code) == errSecSuccess,
              let code else { record(.bridge_peer_signature_failed); return nil }
        var staticCode: SecStaticCode?
        var information: CFDictionary?
        var requirement: SecRequirement?
        guard SecCodeCopyStaticCode(code, [], &staticCode) == errSecSuccess, let staticCode,
              SecCodeCopySigningInformation(staticCode, SecCSFlags(rawValue: kSecCSSigningInformation),
                                            &information) == errSecSuccess,
              let info = information as? [String: Any] else {
            record(.bridge_peer_signature_failed)
            return nil
        }
        // SecCodeCopyPath names the bundle. Compare the signed main executable.
        guard let main = info[kSecCodeInfoMainExecutable as String] as? URL,
              main.path == executable else {
            record(.bridge_peer_executable_failed)
            return nil
        }
        guard teamID.range(of: #"^[A-Z0-9]{10}\z"#, options: .regularExpression) != nil,
              info[kSecCodeInfoTeamIdentifier as String] as? String == teamID else {
            record(.bridge_peer_team_failed)
            return nil
        }
        guard SecRequirementCreateWithString(("anchor apple generic and certificate leaf[subject.OU] = \"" +
                                               teamID + "\"") as CFString, [], &requirement) == errSecSuccess,
              let requirement, SecCodeCheckValidity(code, [], requirement) == errSecSuccess else {
            record(.bridge_peer_signature_failed)
            return nil
        }
        if let job = jobs[uid] {
            guard deploymentJob(job, pid: token.val.5) else {
                record(.bridge_peer_executable_failed)
                return nil
            }
        }
        record(.bridge_peer_verified)
        return uid
    }
}
