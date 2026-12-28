import Darwin
import Foundation

struct AssignmentRule {
    let values: [String: String]
    let keys: Set<String>?

    static func decode(_ raw: Any?) throws -> Self {
        let spec = try keywords(raw)
        guard Set(spec.keys) == ["values", "keys"],
              let values = try keywords(spec["values"]) as? [String: String],
              values.allSatisfy({ !$0.key.isEmpty && !$0.value.isEmpty }) else { throw WireError.malformed }
        if spec["keys"] is NSNull { return Self(values: values, keys: nil) }
        guard let names = spec["keys"] as? [String], !names.contains(""), !names.isEmpty,
              Set(names).count == names.count, Set(names).isSuperset(of: values.keys)
              else { throw WireError.malformed }
        return Self(values: values, keys: Set(names))
    }

    func check(_ data: Data) throws -> [String: Any]? {
        // Unrestricted grants stay opaque until the claim consumes the lease.
        if values.isEmpty && keys == nil { return nil }
        guard let job = try uniqueJSON(data) as? [String: Any],
              keys == nil || keys == Set(job.keys),
              values.allSatisfy({ job[$0.key] as? String == $0.value }) else { throw WireError.malformed }
        return job
    }
}

struct LaunchJob {
    let label: String
    let script: String
    let config: String

    static func decode(_ raw: Any?) throws -> Self? {
        if raw is NSNull { return nil }
        let spec = try keywords(raw)
        func component(_ key: String, _ suffix: String) throws -> String {
            guard let value = spec[key] as? String, value.hasSuffix(suffix),
                  value.dropLast(suffix.count).range(of: #"\A[a-z0-9_-]+\z"#, options: .regularExpression) != nil
                  else { throw WireError.malformed }
            return value
        }
        guard spec.count == 3, let script = spec["script"] as? String,
              script.range(of: #"\A(?:runtime|presets)(?:/[a-z][a-z0-9_]*)+\.py\z"#,
                           options: .regularExpression) != nil else { throw WireError.malformed }
        return try Self(label: component("label", ""), script: script,
                        config: component("config", ".json"))
    }
}

enum InvalidResponse: String {
    case empty, eof
}

/// Only approved rows select sources and set the limits for authenticated peers.
struct LaneCredential {
    let binding: SecretReference
    let credentialShape: CredentialShape
    let callerItems: [uid_t: SecretReference]
    let concurrency: Int
    let maximumLease: UInt64
    let assignment: AssignmentRule
    let job: LaunchJob?
    let onInvalid: InvalidResponse

    static let limit = 65_536

    static func load(_ path: String) throws -> [uid_t: Self] {
        let bytes = try protectedProfileBytes(path, limit: limit, mode: 0o440)
        return try decode(bytes)
    }

    static func decode(_ bytes: Data) throws -> [uid_t: Self] {
        guard bytes.count <= limit, let rows = try StrictJSON.parse(bytes) as? [JSONObject] else {
            throw WireError.malformed
        }
        var result: [uid_t: Self] = [:]
        var laneIDs = Set<String>()
        var exclusiveItems = Set<SecretReference>()
        var otherItems = Set<SecretReference>()
        var inputs: [String: String] = [:]
        for object in rows {
            let row = try keywords(object)
            let credentialShape = try CredentialShape(row["credential_shape"], row: object)
            var fields: Set<String> = ["lane", "uid", "binding", "credential_shape", "exclusive",
                                       "concurrency", "lease_seconds", "assignment", "job", "on_invalid"]
            if credentialShape.hasPrefix {
                fields.insert("prefix")
                let prefix = row["prefix"] as? String
                guard prefix?.range(of: #"^[a-zA-Z0-9._-]{3,32}\z"#, options: .regularExpression) != nil
                    else { throw WireError.malformed }
            }
            if row["caller_items"] != nil { fields.insert("caller_items") }
            guard Set(row.keys) == fields,
                  let lane = row["lane"] as? String, !lane.isEmpty, laneIDs.insert(lane).inserted,
                  let number = row["uid"] as? Int, let uid = UInt32(exactly: number), uid != 0, result[uid] == nil,
                  let binding = row["binding"] as? JSONObject,
                  let exclusive = row["exclusive"] as? Bool,
                  let capacity = row["concurrency"] as? Int, capacity > 0,
                  let seconds = row["lease_seconds"] as? Int, (1...1800).contains(seconds),
                  let response = row["on_invalid"] as? String, let invalid = InvalidResponse(rawValue: response)
                  else { throw WireError.malformed }
            let credential = try SecretReference.decode(binding)
            var callerItems: [uid_t: SecretReference] = [:]
            if let raw = row["caller_items"] {
                guard let items = try keywords(raw) as? [String: String], !items.isEmpty else { throw WireError.malformed }
                for (key, value) in items {
                    guard let caller = uid_t(key), caller > 0, String(caller) == key,
                          let item = try? credential.source.caller(value), item != credential else { throw WireError.malformed }
                    callerItems[caller] = item
                }
            }
            for ref in [credential] + Array(callerItems.values) {
                let source = ref.source
                guard inputs[source.input, default: source.kind] == source.kind else { throw WireError.malformed }
                inputs[source.input] = source.kind
            }
            otherItems.formUnion(callerItems.values)
            if exclusive {
                guard exclusiveItems.insert(credential).inserted else { throw WireError.malformed }
            } else {
                otherItems.insert(credential)
            }
            result[uid] = try Self(binding: credential, credentialShape: credentialShape, callerItems: callerItems,
                                   concurrency: capacity, maximumLease: UInt64(seconds) * 1_000_000_000,
                                   assignment: AssignmentRule.decode(row["assignment"]), job: LaunchJob.decode(row["job"]),
                                   onInvalid: invalid)
        }
        guard exclusiveItems.isDisjoint(with: otherItems) else { throw WireError.malformed }
        return result
    }
}
