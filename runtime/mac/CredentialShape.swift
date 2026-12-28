import Foundation

private func require(_ condition: Bool) throws {
    if !condition { throw WireError.malformed }
}

private func number(_ value: Any?, _ min: Int = 1, _ max: Int = 2_147_483_647) throws -> Int {
    guard let n = value as? Int, (min...max).contains(n) else { throw WireError.malformed }
    return n
}

private func name(_ value: Any?) throws -> Data {
    guard let text = value as? String, !text.isEmpty else { throw WireError.malformed }
    return Data(text.utf8)
}

private struct Pattern {
    private let regex: NSRegularExpression
    private static let token = try! NSRegularExpression(pattern:
        #"\(\?:|[()]|\||\[(?:[a-zA-Z0-9 ._+/%=!:;~@,\-])+\]|\\[.rnt]|[a-zA-Z0-9 _/%=!:;~@,\-]|[?*+]|\{[0-9]+(?:,[0-9]+)?\}"#)

    init(_ value: Any?) throws {
        guard let source = value as? String, !source.isEmpty, source.utf8.allSatisfy({ $0 < 128 })
            else { throw WireError.malformed }
        var pos = 0, depth = 0
        var repeatable = false
        let ns = source as NSString
        while pos < ns.length {
            let range = NSRange(location: pos, length: ns.length - pos)
            guard let match = Self.token.firstMatch(in: source, options: .anchored, range: range)
                else { throw WireError.malformed }
            let token = ns.substring(with: match.range)
            let first = token.first!
            if "?*+{".contains(first) {
                try require(repeatable)
                if first == "{" {
                    for bound in token.dropFirst().dropLast().split(separator: ",") {
                        _ = try number(Int(bound), 0, 65535)
                    }
                }
                repeatable = false
            } else {
                try require(first != "[" || !token.contains("--"))
                if first == "(" { depth += 1 }
                if first == ")" { depth -= 1 }
                try require((0...256).contains(depth))
                repeatable = first != "(" && first != "|"
            }
            pos += match.range.length
        }
        try require(depth == 0)
        regex = try NSRegularExpression(pattern: "\\A(?:" + source + ")\\z")
    }

    func matches(_ value: String) -> Bool {
        regex.firstMatch(in: value, range: NSRange(location: 0, length: value.utf16.count)) != nil
    }
}

private enum Field {
    case integer, equals(Data), pattern(Pattern, Data?), base64(Int), text(ClosedRange<Int>, Set<UInt8>)

    init(_ value: Any, row: JSONObject) throws {
        let rule = try keywords(value)
        if let key = rule["row"] {
            try require(Set(rule.keys) == ["row", "pattern"])
            let target = row[try name(key)] as? String
            self = .pattern(try Pattern(rule["pattern"]), target.map { Data($0.utf8) })
            try require(target != nil)
            return
        }
        guard rule.count == 1, let (kind, arg) = rule.first else { throw WireError.malformed }
        switch kind {
        case "integer":
            _ = try number(arg, 1, 1)
            self = .integer
        case "equals":
            guard let expected = arg as? String else { throw WireError.malformed }
            self = .equals(Data(expected.utf8))
        case "pattern": self = .pattern(try Pattern(arg), nil)
        case "base64":
            let spec = try keywords(arg)
            try require(spec.count == 1)
            self = .base64(try number(spec["max"]))
        case "text":
            let spec = try keywords(arg)
            guard Set(spec.keys).isSubset(of: ["min", "max", "forbid"]),
                  let bytes = spec["forbid"] as? [Any] else { throw WireError.malformed }
            let bounds = try number(spec["min"] ?? 1, 0, 1)...number(spec["max"])
            self = .text(bounds, Set(try bytes.map { UInt8(try number($0, 0, 255)) }))
        default: throw WireError.malformed
        }
    }

    func matches(_ value: Any, forbidden: Data?) -> Bool {
        if case .integer = self { return value as? Int == 1 }
        guard let text = value as? String else { return false }
        switch self {
        case .integer: return false
        case .equals(let expected): return text.utf8.elementsEqual(expected)
        case .pattern(let regex, let expected):
            return (expected.map { text.utf8.elementsEqual($0) } ?? true) && regex.matches(text)
        case .base64(let limit):
            guard let data = Data(base64Encoded: text), (1...limit).contains(data.count),
                  data.base64EncodedData().elementsEqual(text.utf8) else { return false }
            return forbidden.map { data.range(of: $0) == nil } ?? true
        case .text(let bounds, let excluded):
            return bounds.contains(text.utf8.count) && excluded.isDisjoint(with: text.utf8)
        }
    }
}

struct CredentialShape {
    private static let whitespace = CharacterSet(charactersIn:
        "\t\n\u{b}\u{c}\r \u{85}\u{a0}\u{1680}\u{2000}\u{2001}\u{2002}\u{2003}\u{2004}\u{2005}\u{2006}\u{2007}\u{2008}\u{2009}\u{200a}\u{200b}\u{2028}\u{2029}\u{202f}\u{205f}\u{3000}")
    let maximum: Int
    var hasPrefix: Bool { prefix != nil }
    private let trim: Bool
    private let reserved: Bool
    private let raw: Pattern?
    private var prefix: (Data, ClosedRange<Int>)?
    private var json = false
    private var required: Set<Data>?
    private var fields: [Data: Field] = [:]

    init(_ description: Any?, row: JSONObject) throws {
        let spec = try keywords(description)
        maximum = try number(spec["max"])
        guard let trim = (spec["trim"] ?? false) as? Bool,
              let reserved = (spec["reserved"] ?? false) as? Bool else { throw WireError.malformed }
        self.trim = trim
        self.reserved = reserved
        raw = try spec["raw"].map(Pattern.init)
        var allowed: Set<String> = ["type", "max", "trim", "reserved", "raw"]
        switch spec["type"] as? String {
        case "text":
            try require(raw != nil)
            if let arg = spec["prefix"] {
                allowed.formUnion(["prefix", "suffix_min", "suffix_max"])
                let ref = try keywords(arg)
                try require(ref.count == 1)
                let minimum = try number(spec["suffix_min"])
                prefix = try (name(row[name(ref["row"])]), minimum...number(spec["suffix_max"], minimum))
            }
        case "json":
            json = true
            if let any = spec["any_fields"] {
                allowed.insert("any_fields")
                try require(any as? Bool == true)
            } else {
                allowed.formUnion(["fields", "optional"])
                guard let mandatory = spec["fields"] as? JSONObject,
                      let optional = (spec["optional"] ?? JSONObject()) as? JSONObject
                    else { throw WireError.malformed }
                required = Set(mandatory.keys)
                for group in [mandatory, optional] {
                    for (key, rule) in group {
                        try require(!key.isEmpty && fields[key] == nil)
                        fields[key] = try Field(rule, row: row)
                    }
                }
            }
        default: throw WireError.malformed
        }
        try require(Set(spec.keys).isSubset(of: allowed))
    }

    func validate(_ secret: Secret, record: (BridgeEvent) -> Void) -> String? {
        let forbidden = secret.forbidden.flatMap { $0.isEmpty ? nil : Data($0.utf8) }
        func reject(_ reason: BridgeEvent) -> String? { record(reason); return nil }
        func reflects(_ data: Data) -> Bool { forbidden.map { data.range(of: $0) != nil } ?? false }
        func blocked(_ text: String) -> Bool {
            reserved && ["portico-sdk-local-", "portico-b-dummy-local-"].contains { text.utf8.starts(with: $0.utf8) }
        }
        if reflects(Data(secret.value.utf8)) { return reject(.bridge_credential_equals_bootstrap) }
        let text = trim ? secret.value.trimmingCharacters(in: Self.whitespace) : secret.value
        let length = text.utf8.count
        if length != secret.value.utf8.count { record(.bridge_credential_trimmed) }
        guard (1...maximum).contains(length) else { return reject(.bridge_credential_length_invalid) }
        if blocked(text) { return reject(.bridge_credential_reserved_prefix) }
        if let (start, bounds) = prefix {
            guard text.utf8.starts(with: start) else { return reject(.bridge_credential_prefix_invalid) }
            guard bounds.contains(length - start.count) else { return reject(.bridge_credential_length_invalid) }
        }
        if raw?.matches(text) == false { return reject(.bridge_credential_charset_invalid) }
        if !json { return text }
        guard let object = (try? StrictJSON.parse(Data(text.utf8))) as? JSONObject,
              required?.isSubset(of: object.keys) != false else { return reject(.bridge_credential_charset_invalid) }
        for (key, part) in object {
            if reflects(key) { return reject(.bridge_credential_equals_bootstrap) }
            if let string = part as? String {
                if reflects(Data(string.utf8)) { return reject(.bridge_credential_equals_bootstrap) }
                if blocked(string) { return reject(.bridge_credential_reserved_prefix) }
            }
            guard required == nil ? part is String : fields[key]?.matches(part, forbidden: forbidden) == true
                else { return reject(.bridge_credential_charset_invalid) }
        }
        return text
    }
}
