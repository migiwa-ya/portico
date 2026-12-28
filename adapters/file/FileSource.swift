import Foundation

struct FileSource: SecretSource {
    let kind = "file"
    let identity: String
    var input: String { "secrets/" + identity }

    static func decode(_ record: [String: String]) throws -> Self {
        guard record.count == 2, record["kind"] == "file", let name = record["name"] else {
            throw WireError.malformed
        }
        return try Self(name)
    }

    init(_ name: String) throws {
        guard validSecretName(name) else { throw WireError.malformed }
        identity = name
    }

    func caller(_ value: String) throws -> SecretReference { SecretReference(try Self(value)) }

    func resolve(uid: uid_t, gid: gid_t, budget: Budget, maximum: Int) -> Secret? {
        guard let data = protectedSecret(identity, uid: uid, gid: gid, limit: 65_536),
              let value = String(data: data, encoding: .utf8) else {
            recordBridge(.bridge_bootstrap_failed)
            return nil
        }
        recordBridge(.bridge_bootstrap_read)
        return Secret(value)
    }
}
