import Foundation

let descriptions = try! JSONSerialization.jsonObject(
    with: Data(contentsOf: URL(fileURLWithPath: base + "/shapes.json"))) as! [String: Any]

func fixtureShape(_ key: String, _ row: [String: Any] = [:]) -> CredentialShape {
    let object = try! StrictJSON.parse(json(row)) as! JSONObject
    return try! CredentialShape(StrictJSON.parse(json(descriptions[key] as! [String: Any])), row: object)
}

func fixtureRows(_ rows: [[String: Any]]) throws -> Data {
    try JSONSerialization.data(withJSONObject: rows.map { row in
        var result: [String: Any] = [
            "credential_shape": descriptions["api-key"]!, "exclusive": false, "on_invalid": "eof",
            "concurrency": 1, "lease_seconds": 600, "job": NSNull(),
            "assignment": ["values": [String: String](), "keys": NSNull()] as [String: Any]
        ]
        result.merge(row) { _, replacement in replacement }
        return result
    })
}

extension CredentialShape {
    func permits(_ value: String, bootstrap: String = "") -> Bool {
        validate(Secret(value, forbidden: bootstrap), record: { _ in }) != nil
    }
}
