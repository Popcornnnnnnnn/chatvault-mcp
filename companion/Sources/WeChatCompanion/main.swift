// Copyright (C) 2026 chatvault-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import Darwin
import Foundation

// This child owns neither a listener nor a client. Its only data source is a
// read-only registration in the directory descriptor inherited from the parent.
let version = 1
let maxRequest = 4096
let maxResponse = 512 * 1024
let maxRegistry = 256 * 1024
let boot = UUID().uuidString.lowercased()
let decoder = JSONDecoder()
let encoder = JSONEncoder()

enum Failure: String, Error {
    case malformed, unsupported, unavailable, permission, tooLarge, handshake
}

struct Request: Decodable {
    let id: String
    let op: String
    let versions: [Int]?
    let account: String?
    let boot: String?
}

struct Change: Codable {
    let seq: Int
    let kind: String
}

struct Conversation: Codable {
    let id: String
    let head: Int
    let events: [Change]
}

struct Instance: Codable {
    let account: String
    let id: String
    let build: String
    let generation: Int
    let observed_at: Int
    let connected: Bool
    let logged_in: Bool
    let enabled: Bool
    let grants: [String]
    let conversations: [Conversation]
}

struct Registry: Decodable {
    let version: Int
    let instances: [Instance]
}

struct Response: Encodable {
    let id: String
    let boot: String
    let version: Int
    var error: String?
    var platform: String?
    var capabilities: [String]?
    var max_frame: Int?
    var instances: [Instance]?
}

func readRegistry(_ directory: Int32, account: String) throws -> [Instance] {
    let fd = openat(directory, "instances.json", O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK)
    guard fd >= 0 else { throw Failure.unavailable }
    let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    defer { try? file.close() }
    var info = stat()
    guard fstat(fd, &info) == 0, info.st_uid == geteuid(), info.st_nlink == 1,
          info.st_mode & S_IFMT == S_IFREG, info.st_mode & 0o077 == 0 else {
        throw Failure.permission
    }
    guard info.st_size <= maxRegistry else { throw Failure.tooLarge }
    var data = Data()
    while let block = try file.read(upToCount: 8192), !block.isEmpty {
        data.append(block)
        guard data.count <= maxRegistry else { throw Failure.tooLarge }
    }
    let registry = try decoder.decode(Registry.self, from: data)
    guard registry.version == version else { throw Failure.unsupported }
    guard registry.instances.count <= 32 else { throw Failure.tooLarge }
    // Never send another account's entries or extra fields from a provider over the pipe.
    return registry.instances.filter { $0.account == account }
}

func send(_ response: Response) throws {
    var data = try encoder.encode(response)
    guard data.count <= maxResponse else { throw Failure.tooLarge }
    data.append(10)
    try FileHandle.standardOutput.write(contentsOf: data)
}

func serve(_ directory: Int32) throws {
    var info = stat()
    guard fstat(directory, &info) == 0, info.st_uid == geteuid(),
          info.st_mode & S_IFMT == S_IFDIR, info.st_mode & 0o077 == 0 else {
        throw Failure.permission
    }
    var account: String?
    var frame = Data()
    while true {
        let chunk = FileHandle.standardInput.availableData
        if chunk.isEmpty { return }
        for byte in chunk {
            if byte != 10 {
                guard frame.count < maxRequest else { throw Failure.tooLarge }
                frame.append(byte)
                continue
            }
            let request = try decoder.decode(Request.self, from: frame)
            frame.removeAll(keepingCapacity: true)
            guard request.id.utf8.count == 32 else { throw Failure.malformed }
            var reply = Response(id: request.id, boot: boot, version: version)
            do {
                switch request.op {
                case "hello":
                    guard account == nil, let key = request.account, key.utf8.count == 64,
                          key.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else {
                        throw Failure.handshake
                    }
                    guard request.versions?.contains(version) == true else { throw Failure.unsupported }
                    account = key
                    reply.platform = "macos"
                    reply.capabilities = ["discover", "events"]
                    reply.max_frame = maxResponse
                case "discover":
                    guard let account, request.boot == boot else { throw Failure.handshake }
                    reply.instances = try readRegistry(directory, account: account)
                default:
                    throw Failure.unsupported
                }
            } catch let failure as Failure {
                reply.error = failure.rawValue
            } catch {
                reply.error = Failure.malformed.rawValue
            }
            try send(reply)
        }
    }
}

if Array(CommandLine.arguments.dropFirst()) == ["--build-info"] {
    let info = ["product": "wechat-companion", "version": "0.10.0", "protocol": String(version)]
    FileHandle.standardOutput.write(try encoder.encode(info))
    exit(0)
}

guard CommandLine.arguments.count == 3, CommandLine.arguments[1] == "--directory-fd",
      let directory = Int32(CommandLine.arguments[2]), directory > 2 else {
    FileHandle.standardError.write(Data("Use chatvault-mcp companion status with an explicit profile.\n".utf8))
    exit(64)
}
do {
    try serve(directory)
} catch {
    exit(65)
}
