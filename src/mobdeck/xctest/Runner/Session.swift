import Darwin
import Foundation

/// One authenticated request per usbmux connection. Only the UI operation
/// runs on the main actor. Socket waits never block the XCTest run loop.
final class Session {
    private struct Header: Decodable {
        enum Command: String, Decodable { case execute, ping, stop }
        let token: String
        let command: Command
    }

    private let queue = DispatchQueue(label: "com.mobdeck.session")
    private let listener: Int32
    private let token: String

    init(token: String, port: UInt16) throws {
        guard port > 0, token.utf8.count == 64, token.allSatisfy(\.isHexDigit) else {
            throw POSIXError(.EINVAL)
        }
        self.token = token
        let fd = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP)
        guard fd >= 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .ENOTSOCK) }
        var address = sockaddr_in()
        address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        address.sin_family = sa_family_t(AF_INET)
        address.sin_port = port.bigEndian
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        var yes: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, socklen_t(MemoryLayout<Int32>.size))
        let bound = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard bound == 0, listen(fd, 4) == 0, fcntl(fd, F_SETFL, O_NONBLOCK) == 0 else {
            let code = POSIXErrorCode(rawValue: errno)
            close(fd)
            throw POSIXError(code ?? .EADDRNOTAVAIL)
        }
        listener = fd
    }

    deinit { close(listener) }

    @MainActor
    func run(execute: (Data, () throws -> Void) throws -> (response: Data, stop: Bool)) async throws {
        while let (client, command, request) = await io({ self.nextRequest() }) {
            defer { close(client) }
            let response: Data
            let stop: Bool
            if command == .execute {
                (response, stop) = try execute(request) { try checkClient(client) }
            } else {
                response = Data(#"{"ok":true}"#.utf8)
                stop = command == .stop
            }
            await io { self.reply(response, to: client) }
            if stop { return }
        }
    }

    // This protocol has exactly one frame per connection. EOF, a socket error
    // or an unexpected second frame all cancel the remaining operations.
    private func checkClient(_ fd: Int32) throws {
        var byte: UInt8 = 0
        while recv(fd, &byte, 1, MSG_PEEK | MSG_DONTWAIT) < 0 {
            if errno == EAGAIN { return }
            if errno != EINTR { break }
        }
        throw POSIXError(.ECONNRESET)
    }

    private func io<T>(_ work: @escaping () -> T) async -> T {
        await withCheckedContinuation { continuation in
            queue.async { continuation.resume(returning: work()) }
        }
    }

    private var now: TimeInterval { ProcessInfo.processInfo.systemUptime }

    private func nextRequest() -> (Int32, Header.Command, Data)? {
        let idle = now + 180
        while ready(listener, POLLIN, until: idle) {
            let client = accept(listener, nil, nil)
            if client < 0 && (errno == EAGAIN || errno == EINTR || errno == ECONNABORTED) { continue }
            guard client >= 0 else { return nil }
            let deadline = min(idle, now + 5)
            var yes: Int32 = 1
            guard setsockopt(client, SOL_SOCKET, SO_NOSIGPIPE, &yes, socklen_t(MemoryLayout<Int32>.size)) == 0,
                  let prefix = read(client, bytes: 4, until: deadline),
                  case let size = prefix.reduce(0, { ($0 << 8) | Int($1) }),
                  (1...131072).contains(size),
                  let data = read(client, bytes: size, until: deadline),
                  let header = try? JSONDecoder().decode(Header.self, from: data),
                  header.token == token else {
                close(client)
                continue
            }
            return (client, header.command, data)
        }
        return nil
    }

    private func ready(_ fd: Int32, _ event: Int32, until deadline: TimeInterval) -> Bool {
        var item = pollfd(fd: fd, events: Int16(event), revents: 0)
        while deadline > now {
            let wait = Int32(max(1, (deadline - now) * 1000))
            let status = poll(&item, 1, wait)
            if status < 0 && errno == EINTR { continue }
            return status > 0 && item.revents & item.events != 0
        }
        return false
    }

    private func read(_ fd: Int32, bytes: Int, until deadline: TimeInterval) -> Data? {
        var data = Data(count: bytes)
        let complete = data.withUnsafeMutableBytes { buffer -> Bool in
            var offset = 0
            while offset < bytes {
                guard ready(fd, POLLIN, until: deadline) else { return false }
                let count = recv(fd, buffer.baseAddress! + offset, bytes - offset, MSG_DONTWAIT)
                if count < 0 && (errno == EINTR || errno == EAGAIN) { continue }
                guard count > 0 else { return false }
                offset += count
            }
            return true
        }
        return complete ? data : nil
    }

    private func reply(_ data: Data, to fd: Int32) {
        guard var length = UInt32(exactly: data.count)?.bigEndian else { return }
        let deadline = now + 20
        for part in [Data(bytes: &length, count: 4), data] {
            let complete = part.withUnsafeBytes { buffer -> Bool in
                var offset = 0
                while offset < buffer.count {
                    guard ready(fd, POLLOUT, until: deadline) else { return false }
                    let count = send(fd, buffer.baseAddress! + offset, buffer.count - offset, MSG_DONTWAIT)
                    if count < 0 && (errno == EINTR || errno == EAGAIN) { continue }
                    guard count > 0 else { return false }
                    offset += count
                }
                return true
            }
            if !complete { break }
        }
    }
}
