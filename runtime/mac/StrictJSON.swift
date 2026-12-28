import Foundation

// Only the JSON subset used by bindings and credentials. Keep keys as bytes
// (String dictionaries collapse canonically equivalent spellings). Decode
// individual quoted tokens with Foundation, never numbers or containers.
typealias JSONObject = [Data: Any]

struct StrictJSON {
    private let bytes: [UInt8]
    private var pos = 0

    static func parse(_ data: Data) throws -> Any {
        var reader = Self(bytes: Array(data))
        let result = try reader.value(depth: 0)
        reader.space()
        guard reader.pos == reader.bytes.count else { throw WireError.malformed }
        return result
    }

    private mutating func space() {
        while pos < bytes.count && [9, 10, 13, 32].contains(bytes[pos]) { pos += 1 }
    }

    private mutating func take(_ byte: UInt8) -> Bool {
        guard pos < bytes.count, bytes[pos] == byte else { return false }
        pos += 1
        return true
    }

    private mutating func string() throws -> String {
        let start = pos
        guard take(34) else { throw WireError.malformed }
        while pos < bytes.count {
            if take(34) {
                return try JSONDecoder().decode(String.self, from: Data(bytes[start..<pos]))
            }
            if take(92) && pos == bytes.count { throw WireError.malformed }
            pos += 1
        }
        throw WireError.malformed
    }

    private mutating func value(depth: Int) throws -> Any {
        space()
        guard depth < 24, pos < bytes.count else { throw WireError.malformed }
        if take(123) {
            var result = JSONObject()
            space()
            if take(125) { return result }
            repeat {
                space()
                let key = Data(try string().utf8)
                space()
                guard result[key] == nil, take(58) else { throw WireError.malformed }
                result[key] = try value(depth: depth + 1)
                space()
            } while take(44)
            guard take(125) else { throw WireError.malformed }
            return result
        }
        if take(91) {
            var result: [Any] = []
            space()
            if take(93) { return result }
            repeat {
                result.append(try value(depth: depth + 1))
                space()
            } while take(44)
            guard take(93) else { throw WireError.malformed }
            return result
        }
        if bytes[pos] == 34 { return try string() }
        if bytes[pos...].starts(with: "true".utf8) { pos += 4; return true }
        if bytes[pos...].starts(with: "false".utf8) { pos += 5; return false }
        if bytes[pos...].starts(with: "null".utf8) { pos += 4; return NSNull() }
        let start = pos
        _ = take(45)
        if !take(48) {
            while pos < bytes.count && (48...57).contains(bytes[pos]) { pos += 1 }
        }
        guard let number = Int(String(decoding: bytes[start..<pos], as: UTF8.self)) else {
            throw WireError.malformed
        }
        return number
    }
}

// Schema keywords and lane setting names are ASCII. Dynamic JSON field
// names, by contrast, remain byte strings throughout compilation and use.
func keywords(_ value: Any?) throws -> [String: Any] {
    guard let object = value as? JSONObject else { throw WireError.malformed }
    var result: [String: Any] = [:]
    for (key, part) in object {
        guard let name = String(data: key, encoding: .ascii) else { throw WireError.malformed }
        result[name] = part
    }
    return result
}
