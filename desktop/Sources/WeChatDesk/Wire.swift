// Copyright (C) 2026 chatvault-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import Foundation

// Keep IDs as strings, money in integer minor units and optional fields distinct from null.
enum Value: Equatable, Sendable, Codable, ExpressibleByStringLiteral, ExpressibleByIntegerLiteral,
    ExpressibleByBooleanLiteral, ExpressibleByDictionaryLiteral, ExpressibleByArrayLiteral
{
    case object([String: Value])
    case list([Value])
    case text(String)
    case number(Int)
    case flag(Bool)
    case null

    init(stringLiteral value: String) { self = .text(value) }
    init(integerLiteral value: Int) { self = .number(value) }
    init(booleanLiteral value: Bool) { self = .flag(value) }
    init(dictionaryLiteral pairs: (String, Value)...) { self = .object(Dictionary(uniqueKeysWithValues: pairs)) }
    init(arrayLiteral elements: Value...) { self = .list(elements) }
    init(from decoder: Decoder) throws {
        let box = try decoder.singleValueContainer()
        if box.decodeNil() {
            self = .null
        } else if let value = try? box.decode(String.self) {
            self = .text(value)
        } else if let value = try? box.decode(Bool.self) {
            self = .flag(value)
        } else if let value = try? box.decode(Int.self) {
            self = .number(value)
        } else if let value = try? box.decode([Value].self) {
            self = .list(value)
        } else {
            self = .object(try box.decode([String: Value].self))
        }
    }
    func encode(to encoder: Encoder) throws {
        var box = encoder.singleValueContainer()
        switch self {
        case .object(let v): try box.encode(v)
        case .list(let v): try box.encode(v)
        case .text(let v): try box.encode(v)
        case .number(let v): try box.encode(v)
        case .flag(let v): try box.encode(v)
        case .null: try box.encodeNil()
        }
    }
    var string: String {
        if case .text(let v) = self { return v }
        return ""
    }
    var bool: Bool { self == .flag(true) }
    var int: Int {
        if case .number(let v) = self { return v }
        return 0
    }
    var items: [Value] {
        if case .list(let v) = self { return v }
        return []
    }
    var fields: [String: Value] {
        if case .object(let v) = self { return v }
        return [:]
    }
    var strings: [String] { items.map(\.string) }
    var id: String { self["id"].string }

    subscript(key: String) -> Value {
        get { fields[key] ?? .null }
        set {
            var values = fields
            values[key] = newValue
            self = .object(values)
        }
    }
    subscript(index: Int) -> Value {
        get { items.indices.contains(index) ? items[index] : .null }
        set {
            var values = items
            guard values.indices.contains(index) else { return }
            values[index] = newValue
            self = .list(values)
        }
    }
    var pretty: String {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
        guard let data = try? encoder.encode(self) else { return "" }
        return String(decoding: data, as: UTF8.self)
    }
    static func strings(_ values: [String]) -> Value { .list(values.map(Value.text)) }
}

enum DeskBuild {
    static let version = "0.10.0"
    static let wire = "1"
    static let info: Value = ["product": "wechat-desk", "version": .text(version), "protocol": .text(wire)]
}

struct DeskFailure: Error { let code: String }

protocol Channel: Sendable {
    func send(_ request: Value) async throws -> Value
}

actor OwnerPipe: Channel {
    func send(_ request: Value) async throws -> Value {
        var data = try JSONEncoder().encode(request)
        data.append(10)
        guard data.count <= 256 * 1024 else { throw DeskFailure(code: "request_too_large") }
        try FileHandle.standardOutput.write(contentsOf: data)
        guard let line = readLine(), line.utf8.count <= 8 * 1024 * 1024 else {
            throw DeskFailure(code: "connection_lost")
        }
        let reply = try JSONDecoder().decode(Value.self, from: Data(line.utf8))
        guard reply["state"] != "unavailable" else { throw DeskFailure(code: reply["code"].string) }
        return reply
    }
}

func writePrivate(_ data: Data, to url: URL) throws {
    let fd = open(url.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
    guard fd >= 0 else { throw DeskFailure(code: "unsafe_output") }
    let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    do {
        try file.write(contentsOf: data)
        try file.close()
    } catch {
        try? FileManager.default.removeItem(at: url)
        throw error
    }
}
