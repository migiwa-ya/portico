import Darwin
import Foundation

@main struct FileChecks {
    static func main() throws {
        let data = FileHandle.standardInput.readDataToEndOfFile()
        let lanes = try LaneCredential.decode(data)
        let lane = lanes.values.first { !$0.callerItems.isEmpty }!
        let source = lane.callerItems[501]!.source
        precondition(source.identity == "alternate" && lane.binding.source.identity != source.identity)
        let dir = base + "/secrets"
        let path = dir + "/alternate"
        precondition(mkdir(dir, 0o700) == 0)
        func read(_ owner: uid_t = geteuid(), _ group: gid_t = getegid()) -> String? {
            source.resolve(uid: owner, gid: group, budget: Budget(milliseconds: 500), maximum: lane.credentialShape.maximum)?.value
        }
        func write(_ bytes: Data) throws {
            try bytes.write(to: URL(fileURLWithPath: path))
            precondition(chmod(path, 0o600) == 0)
        }
        try write(Data(repeating: 97, count: 65_536))
        precondition(read()?.utf8.count == 65_536)
        precondition(read(geteuid() &+ 1) == nil && read(geteuid(), getegid() &+ 1) == nil)
        precondition(chmod(dir, 0o755) == 0 && read() == nil && chmod(dir, 0o700) == 0)
        precondition(chmod(path, 0o640) == 0 && read() == nil && chmod(path, 0o600) == 0)
        let other = dir + "/other"
        precondition(link(path, other) == 0 && read() == nil && unlink(path) == 0)
        precondition(symlink(other, path) == 0 && read() == nil && unlink(path) == 0)
        precondition(mkdir(path, 0o700) == 0 && read() == nil && rmdir(path) == 0)
        precondition(mkfifo(path, 0o600) == 0 && read() == nil && unlink(path) == 0)
        for bytes in [Data(), Data([255]), Data(repeating: 97, count: 65_537)] {
            try write(bytes)
            precondition(read() == nil)
        }
        for name in ["", "..", "x/y", "bootstrap", "delete-witness", "X", "file\n", String(repeating: "a", count: 64)] {
            precondition((try? source.caller(name)) == nil)
        }

        var row = (try JSONSerialization.jsonObject(with: data) as! [[String: Any]])[0]
        func rejects(_ bytes: Data) { precondition((try? LaneCredential.decode(bytes)) == nil) }
        rejects(data + Data(repeating: 32, count: LaneCredential.limit + 1 - data.count))
        let original = row.removeValue(forKey: "credential_shape") as! [String: Any]
        rejects(try JSONSerialization.data(withJSONObject: [row]))
        for (key, value) in ["extra": true, "max": false, "trim": 1] as [String: Any] {
            var shape = original
            shape[key] = value
            row["credential_shape"] = shape
            rejects(try JSONSerialization.data(withJSONObject: [row]))
        }
        row["credential_shape"] = original
        for binding in [["kind": "file", "name": "valid", "extra": "x"],
                        ["kind": "file", "name": "bootstrap"], ["kind": "other", "name": "valid"]] {
            precondition((try? FileSource.decode(binding)) == nil)
        }
        for kind in ["unknown", "sample"] {
            row["binding"] = ["kind": kind, "item": UUID().uuidString.lowercased(),
                              "region": "us", "bootstrap": "secrets/example"]
            rejects(try JSONSerialization.data(withJSONObject: [row]))
        }
        for invalid in [#"{"k":1,}"#, #"[1,]"#, #"{"k":1,"\u006b":2}"#, "1.0", "1e0",
                        #"{"a":"\ud800"}"#] {
            precondition((try? StrictJSON.parse(Data(invalid.utf8))) == nil)
        }
        let spec = try StrictJSON.parse(Data(#"{"type":"json","max":100,"fields":{"é":{"equals":"é"}}}"#.utf8))
        let shape = try CredentialShape(spec, row: [:])
        for value in [#"{"é":"e\u0301"}"#, #"{"e\u0301":"é"}"#] {
            precondition(shape.validate(Secret(value), record: { _ in }) == nil)
        }
        precondition(shape.validate(Secret(#"{"é":"é"}"#), record: { _ in }) != nil)
    }
}
