import Foundation

struct Secret {
    let value: String
    let forbidden: String?

    init(_ value: String, forbidden: String? = nil) {
        self.value = value
        self.forbidden = forbidden
    }
}

protocol SecretSource {
    static func decode(_ record: [String: String]) throws -> Self
    var kind: String { get }
    var identity: String { get }
    var input: String { get }
    func caller(_ value: String) throws -> SecretReference
    func resolve(uid: uid_t, gid: gid_t, budget: Budget, maximum: Int) -> Secret?
}

// The same item remains exclusive across different access paths.
struct SecretReference: Hashable {
    let source: any SecretSource

    init(_ source: any SecretSource) { self.source = source }

    static func decode(_ object: JSONObject) throws -> Self {
        guard let record = try keywords(object) as? [String: String],
              let kind = record["kind"], let decodeSource = secretDecoders[kind] else { throw WireError.malformed }
        return Self(try decodeSource(record))
    }

    static func == (lhs: Self, rhs: Self) -> Bool {
        lhs.source.kind == rhs.source.kind && lhs.source.identity == rhs.source.identity
    }

    func hash(into hasher: inout Hasher) {
        hasher.combine(source.kind)
        hasher.combine(source.identity)
    }
}

func validSecretName(_ name: String) -> Bool {
    !["bootstrap", "delete-witness"].contains(name) &&
        name.range(of: #"^[a-z][a-z0-9-]{0,62}\z"#, options: .regularExpression) != nil
}
