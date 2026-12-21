import XCTest

private typealias Object = [String: Any]

private struct Request: Decodable {
    let app: String
    let steps: [Step]
}

private struct Step: Decodable {
    let action: String
    let id, label, kind, text, direction: String?
    let x, y, toX, toY: CGFloat?
    let duration, timeout: TimeInterval?
    let absent: Bool?
}

private struct Failure: Error {
    let code: String
    let message: String

    init(_ code: String, _ message: String) {
        self.code = code
        self.message = message
    }

    static let invalid = Failure("INVALID_ARGUMENT", "XCTest 调试请求格式不正确。")
    static let action = Failure("XCTEST_ACTION_FAILED", "XCTest 未能完成当前操作。")
    static let tooLarge = Failure("XCTEST_RESULT_TOO_LARGE", "调试结果过大，请减少截图或元素树步骤。")
}

final class MobDeckUITests: XCTestCase {
    private var results = [Object]()
    private var failure: Failure?
    private var interactive = false
    private var remainingPNGBytes = 0

    private var testFailed: Bool { (testRun?.totalFailureCount ?? 0) > 0 }

    @MainActor
    func testDebug() async throws {
        let env = ProcessInfo.processInfo.environment
        interactive = env["MOBDECK_TOKEN"] != nil || env["MOBDECK_PORT"] != nil
        if interactive {
            guard let token = env["MOBDECK_TOKEN"], let port = UInt16(env["MOBDECK_PORT"] ?? "") else {
                throw Failure.invalid
            }
            // Let a failed XCTest gesture return its result before shutting down.
            continueAfterFailure = true
            let session = try Session(token: token, port: port)
            try await session.run { request, checkClient in
                defer {
                    results.removeAll()
                    failure = nil
                }
                perform(request, checkClient: checkClient)
                return (try report(), testFailed)
            }
            return
        }

        continueAfterFailure = false
        perform(Data(base64Encoded: env["MOBDECK_REQUEST"] ?? "") ?? Data())
        if let failure { XCTFail(failure.message) }
    }

    @MainActor
    private func perform(_ data: Data, checkClient: () throws -> Void = {}) {
        do {
            guard let request = try? JSONDecoder().decode(Request.self, from: data),
                  !request.app.isEmpty, (1...50).contains(request.steps.count) else { throw Failure.invalid }
            // Leave room for metadata within the 16 MiB JSON attachment and
            // 64 MiB USB frame (36 MiB of PNGs expand to 48 MiB of base64).
            var remainingTreeBytes = 15 * 1024 * 1024
            remainingPNGBytes = 36 * 1024 * 1024
            let app = XCUIApplication(bundleIdentifier: request.app)
            for step in request.steps {
                try checkClient()
                var result = try execute(step, on: app, checkClient: checkClient)
                if testFailed { throw Failure.action }
                if step.action == "tree" {
                    remainingTreeBytes -= try JSONSerialization.data(withJSONObject: result).count
                    guard remainingTreeBytes >= 0 else { throw Failure.tooLarge }
                }
                result["action"] = step.action
                results.append(result)
            }
        } catch {
            failure = error as? Failure ?? Failure.action
        }
    }

    private func report() throws -> Data {
        var report: Object = ["results": results, "error": NSNull()]
        if failure == nil, testFailed { failure = .action }
        if let failure {
            report["error"] = ["index": results.count, "code": failure.code, "message": failure.message]
        }
        return try JSONSerialization.data(withJSONObject: report, options: .withoutEscapingSlashes)
    }

    // XCTest can interrupt an action without throwing a Swift error. In that case
    // tearDown still runs and can report which steps completed.
    override func tearDownWithError() throws {
        if !interactive { attach(try report(), "public.json", "mobdeck-result.json") }
        try super.tearDownWithError()
    }

    private func attach(_ data: Data, _ type: String, _ name: String) {
        let attachment = XCTAttachment(data: data, uniformTypeIdentifier: type)
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    @MainActor
    private func execute(_ step: Step, on app: XCUIApplication, checkClient: () throws -> Void) throws -> Object {
        switch step.action {
        case "state":
            return app.status()
        case "launch", "activate":
            if step.action == "launch" { app.launch() } else { app.activate() }
            try app.requireForeground()
            return app.status()
        case "terminate":
            app.terminate()
            guard app.state == .notRunning else { throw Failure.action }
            return app.status()
        case "home":
            XCUIDevice.shared.press(.home)
            return app.status()
        default:
            try app.requireForeground()
        }

        switch step.action {
        case "tree":
            let snapshot = try app.snapshot()
            try app.requireForeground()
            var tree = Tree()
            let root = tree.node(snapshot)
            return ["tree": root, "truncated": tree.truncated]
        case "screenshot":
            let png = XCUIScreen.main.screenshot().pngRepresentation
            try app.requireForeground()
            guard !testFailed else { throw Failure.action }
            remainingPNGBytes -= png.count
            guard remainingPNGBytes >= 0, png.count <= 32 * 1024 * 1024 else { throw Failure.tooLarge }
            if interactive { return ["pngBase64": png.base64EncodedString()] }
            attach(png, "public.png", "mobdeck-\(results.count).png")
        case "wait":
            try step.wait(in: app, checkClient: checkClient)
        case "type":
            guard let text = step.text else { throw Failure.invalid }
            let element = try step.element(in: app)
            try checkClient()
            element.tap()
            if testFailed { throw Failure.action }
            try app.requireForeground()
            try checkClient()
            element.typeText(text)
        case "tap", "doubleTap", "press":
            let target: TouchTarget
            if step.x != nil {
                target = try app.point(step.x, step.y)
            } else {
                target = try step.element(in: app)
            }
            try checkClient()
            switch step.action {
            case "tap": target.tap()
            case "doubleTap": target.doubleTap()
            default:
                guard let duration = step.duration, (0.01...30).contains(duration) else { throw Failure.invalid }
                target.press(forDuration: duration)
            }
        case "swipe":
            if let direction = step.direction {
                let element = step.id == nil && step.label == nil ? app : try step.element(in: app)
                try checkClient()
                switch direction {
                case "up": element.swipeUp()
                case "down": element.swipeDown()
                case "left": element.swipeLeft()
                case "right": element.swipeRight()
                default: throw Failure.invalid
                }
            } else {
                guard let duration = step.duration, (0.01...30).contains(duration) else { throw Failure.invalid }
                let from = try app.point(step.x, step.y)
                let to = try app.point(step.toX, step.toY)
                try checkClient()
                from.press(forDuration: duration, thenDragTo: to)
            }
        default:
            throw Failure.invalid
        }
        return [:]
    }
}

@MainActor
private protocol TouchTarget {
    func tap()
    func doubleTap()
    func press(forDuration duration: TimeInterval)
}

extension XCUIElement: TouchTarget {}
extension XCUICoordinate: TouchTarget {}

private extension XCUIApplication {
    func requireForeground() throws {
        guard state == .runningForeground else {
            throw Failure("APP_NOT_FOREGROUND", "目标应用不在前台，请先明确启动或激活应用。")
        }
    }

    func status() -> Object {
        switch state {
        case .runningForeground: return ["state": "foreground", "frame": frame.fields]
        case .runningBackground: return ["state": "background"]
        case .runningBackgroundSuspended: return ["state": "suspended"]
        case .notRunning: return ["state": "notRunning"]
        default: return ["state": "unknown"]
        }
    }

    func point(_ x: CGFloat?, _ y: CGFloat?) throws -> XCUICoordinate {
        guard let x, let y else { throw Failure.invalid }
        let bounds = frame
        guard bounds.contains(CGPoint(x: x, y: y)) else {
            throw Failure("COORDINATE_OUT_OF_BOUNDS", "坐标超出目标应用范围，请按屏幕点数指定。")
        }
        return coordinate(withNormalizedOffset: .zero)
            .withOffset(CGVector(dx: x - bounds.minX, dy: y - bounds.minY))
    }
}

@MainActor
private extension Step {
    func query(in app: XCUIApplication) throws -> XCUIElementQuery {
        guard let value = id ?? label, !value.isEmpty else { throw Failure.invalid }
        let predicate = NSPredicate(format: "%K == %@", id == nil ? "label" : "identifier", value)
        var type = XCUIElement.ElementType.any
        if let kind {
            guard let match = ElementKind.types[kind] else { throw Failure.invalid }
            type = match
        }
        return app.descendants(matching: type).matching(predicate)
    }

    func element(in app: XCUIApplication) throws -> XCUIElement {
        let matches = try query(in: app)
        guard try uniqueMatch(matches) else {
            throw Failure("ELEMENT_NOT_FOUND", "未找到匹配的元素。")
        }
        let element = matches.element
        if action == "type", ![.textField, .secureTextField, .searchField, .textView].contains(element.elementType) {
            throw Failure("ELEMENT_NOT_EDITABLE", "目标元素不是输入框，请用标识或标签选中可编辑的文本控件。")
        }
        guard element.isEnabled, element.isHittable else {
            throw Failure("ELEMENT_NOT_HITTABLE", "目标元素不可交互，请检查遮挡、滚动位置和启用状态。")
        }
        try app.requireForeground()
        return element
    }

    func uniqueMatch(_ matches: XCUIElementQuery) throws -> Bool {
        let count = matches.count
        guard count <= 1 else {
            throw Failure("ELEMENT_AMBIGUOUS", "匹配到多个元素，请使用唯一的标识或标签。")
        }
        return count == 1
    }

    func wait(in app: XCUIApplication, checkClient: () throws -> Void) throws {
        guard let timeout, (0...120).contains(timeout), let absent else { throw Failure.invalid }
        let matches = try query(in: app)
        let deadline = ProcessInfo.processInfo.systemUptime + timeout
        while true {
            try checkClient()
            let found = try uniqueMatch(matches)
            try app.requireForeground()
            if found != absent { return }
            let remaining = deadline - ProcessInfo.processInfo.systemUptime
            guard remaining > 0 else { throw Failure("WAIT_TIMEOUT", "等待元素状态变化超时。") }
            RunLoop.current.run(until: Date(timeIntervalSinceNow: min(0.2, remaining)))
        }
    }
}

private extension CGRect {
    var fields: [String: CGFloat] {
        guard !isNull, !isInfinite, [minX, minY, width, height].allSatisfy(\.isFinite) else { return [:] }
        return ["x": minX, "y": minY, "width": width, "height": height]
    }
}

@MainActor
private struct Tree {
    private var nodes = 1000
    private var bytes = 128 * 1024
    private(set) var truncated = false

    private mutating func limited(_ text: String) -> String {
        let limit = min(bytes, 512)
        let utf8 = text.utf8
        if utf8.count <= limit {
            bytes -= utf8.count
            return text
        }
        truncated = true
        bytes -= limit
        return String(decoding: utf8.prefix(limit), as: UTF8.self)
    }

    mutating func node(_ snapshot: XCUIElementSnapshot, depth: Int = 0) -> Object {
        nodes -= 1
        let type = snapshot.elementType
        var item: Object = [
            "type": ElementKind.names[type] ?? "element-\(type.rawValue)",
            "identifier": "", "label": "", "frame": snapshot.frame.fields,
            "enabled": snapshot.isEnabled, "selected": snapshot.isSelected,
            "value": NSNull(),
        ]
        var children = [Object]()
        if type != .secureTextField {
            item["identifier"] = limited(snapshot.identifier)
            item["label"] = limited(snapshot.label)
            if let value = snapshot.value { item["value"] = limited(String(describing: value)) }
            for child in snapshot.children {
                guard depth < 32, nodes > 0 else {
                    truncated = true
                    break
                }
                children.append(node(child, depth: depth + 1))
            }
        }
        item["children"] = children
        return item
    }

}

private enum ElementKind {
    static let types: [String: XCUIElement.ElementType] = [
        "application": .application, "window": .window, "other": .other, "group": .group,
        "sheet": .sheet, "alert": .alert, "dialog": .dialog, "button": .button,
        "keyboard": .keyboard, "key": .key, "navigationBar": .navigationBar,
        "tabBar": .tabBar, "toolbar": .toolbar, "table": .table, "cell": .cell,
        "collectionView": .collectionView, "slider": .slider, "segmentedControl": .segmentedControl,
        "picker": .picker, "switch": .switch, "link": .link, "image": .image,
        "searchField": .searchField, "scrollView": .scrollView, "staticText": .staticText,
        "textField": .textField, "secureTextField": .secureTextField, "textView": .textView,
        "webView": .webView, "menu": .menu, "menuItem": .menuItem,
    ]
    static let names = Dictionary(uniqueKeysWithValues: types.map { ($1, $0) })
}
