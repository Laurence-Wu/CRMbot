import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

private let beeperBundleID = "com.automattic.beeper.desktop"

private struct Room: Decodable, Equatable {
    let projectSlug: String
    let title: String
    let chatID: String

    enum CodingKeys: String, CodingKey {
        case projectSlug = "project_slug", title, chatID = "chat_id"
    }
}

private struct Completion: Decodable, Equatable {
    let insert: String
    let display: String
    let desc: String
    let submenu: Bool?
    let latency: String?

    init(insert: String, display: String, desc: String, submenu: Bool? = nil, latency: String? = nil) {
        self.insert = insert
        self.display = display
        self.desc = desc
        self.submenu = submenu
        self.latency = latency
    }

    var insertion: String {
        guard let placeholder = insert.range(of: #"\s+[<\[]"#, options: .regularExpression) else { return insert }
        return String(insert[..<placeholder.lowerBound])
    }

    var opensSubmenu: Bool {
        submenu ?? ["/project", "/project open", "/project setup"].contains(insertion)
    }

    var takesArgument: Bool { opensSubmenu || insertion != insert || display.contains(" <") }

    var draftText: String { insertion + (takesArgument ? " " : "") }

}

private enum CompletionList {
    static let quick = [
        Completion(insert: "/inbox", display: "/inbox", desc: "查看待处理事项"),
        Completion(insert: "/updates", display: "/updates", desc: "查看跨平台最新动态", submenu: true),
        Completion(insert: "/brief", display: "/brief [问题]", desc: "查看跨平台简报", latency: "local"),
        Completion(insert: "/ask", display: "/ask <问题>", desc: "结合项目资料回答问题", latency: "model"),
        Completion(insert: "/search", display: "/search <关键词>", desc: "搜索本项目已同步的消息"),
        Completion(insert: "/draft", display: "/draft <议题编号> [要求]", desc: "生成可审阅的回复草稿", submenu: true, latency: "model"),
        Completion(insert: "/help", display: "/help [命令或 all]", desc: "查看常用命令和用法", submenu: true),
    ]
    private static let otherDefaults = [
        Completion(insert: "/clear", display: "/clear", desc: "清空当前对话"),
        Completion(insert: "/open", display: "/open <编号>", desc: "打开一条议题或消息", submenu: true),
        Completion(insert: "/project", display: "/project [操作]", desc: "查看或管理项目", submenu: true),
        Completion(insert: "/status", display: "/status", desc: "查看连接状态"),
    ]

    static func permitsLookup(_ prefix: Prefix, catalogue: [Completion]) -> Bool {
        let query = prefix.query.lowercased()
        let words = query.split(separator: " ")
        guard prefix.hasArguments, let command = words.first, command != "/" else { return false }
        if query.hasPrefix("/matrix bind ") { return false }
        if ["/draft", "/topic", "/snooze"].contains(command),
           words.count > 2 || (words.count == 2 && prefix.text.hasSuffix(" ")) { return false }
        if let item = (catalogue + quick).first(where: { $0.insertion == command }), let submenu = item.submenu {
            return submenu
        }
        return ["/open", "/project", "/watch", "/group", "/matrix", "/notify", "/topic", "/snooze"].contains(command)
    }

    static func commands(_ catalogue: [Completion], prefix: Prefix, recent: [String]) -> [Completion] {
        if prefix.query == "/" {
            return quick.map { fallback in
                catalogue.first { $0.insertion == fallback.insertion } ?? fallback
            }
        }
        let needle = prefix.query.lowercased()
        let preferred = recent + quick.map(\.insertion)
        var seen = Set<String>()
        let matches = (catalogue + quick + otherDefaults).filter { item in
            let key = item.insertion.lowercased()
            return key.range(of: #"^/[a-z0-9_-]+\z"#, options: .regularExpression) != nil
                && (key.hasPrefix(needle) || key.dropFirst().contains(needle.dropFirst()))
                && seen.insert(key).inserted
        }
        let directMatches = matches.filter { $0.insertion.lowercased().hasPrefix(needle) }
        func score(_ item: Completion) -> (Int, Int) {
            let command = item.insertion.lowercased()
            let match = command == needle ? 0 : (command.hasPrefix(needle) ? 1 : 2)
            return (match, preferred.firstIndex(of: command) ?? preferred.count)
        }
        return (directMatches.isEmpty ? matches : directMatches).enumerated().sorted {
            let lhs = score($0.element)
            let rhs = score($1.element)
            return (lhs.0, lhs.1, $0.offset) < (rhs.0, rhs.1, $1.offset)
        }.map(\.element)
    }

    static func arguments(_ items: [Completion], prefix: Prefix) -> [Completion] {
        let needle = prefix.query.lowercased()
        var seen = Set<String>()
        let matches = items.filter { item in
            let key = item.insertion.lowercased()
            return key.hasPrefix(needle) && key.count <= 160 && !key.contains(where: \.isNewline) && seen.insert(key).inserted
        }
        guard let exact = matches.firstIndex(where: { $0.insertion.lowercased() == needle }), exact > 0 else { return matches }
        var ordered = matches
        ordered.insert(ordered.remove(at: exact), at: 0)
        return ordered
    }
}

private struct CompletionCache {
    struct Key: Hashable {
        let roomID: String
        let query: String
    }

    private struct Entry {
        let items: [Completion]
        let expiration: TimeInterval
    }

    private var entries: [Key: Entry] = [:]

    func items(for key: Key, now: TimeInterval) -> [Completion]? {
        guard let entry = entries[key], entry.expiration > now else { return nil }
        return entry.items
    }

    mutating func put(_ items: [Completion], for key: Key, now: TimeInterval, lifetime: TimeInterval = 10) {
        entries = entries.filter { $0.value.expiration > now }
        if entries.count >= 64, let oldest = entries.min(by: { $0.value.expiration < $1.value.expiration }) {
            entries.removeValue(forKey: oldest.key)
        }
        entries[key] = Entry(items: items, expiration: now + lifetime)
    }
}

private struct Prefix: Equatable {
    let text: String
    let query: String
    let range: CFRange
    let needsSpace: Bool

    var hasArguments: Bool { query.contains(" ") }

    init?(draft: String, selection: CFRange) {
        let value = draft as NSString
        guard selection.length == 0, (1...64).contains(selection.location),
              selection.location <= value.length else { return nil }
        let beforeCaret = value.substring(to: selection.location)
        let indentation = beforeCaret.prefix(while: { $0 == " " || $0 == "\t" })
        let text = beforeCaret.dropFirst(indentation.count)
        guard text.first == "/" || text.first == "／" else { return nil }
        let query = "/" + text.dropFirst().drop(while: { $0 == " " || $0 == "\t" })
        guard query.range(of: #"^/[A-Za-z0-9_-]*(?: [A-Za-z0-9_@./#-]+){0,2} ?\z"#, options: .regularExpression) != nil else { return nil }
        let atEnd = selection.location == value.length
        if !atEnd {
            guard let following = Unicode.Scalar(value.character(at: selection.location)),
                  CharacterSet.whitespacesAndNewlines.contains(following) else { return nil }
        }
        self.text = String(text)
        self.query = query
        let start = indentation.utf16.count
        self.range = CFRange(location: start, length: selection.location - start)
        self.needsSpace = atEnd
    }

    static func == (lhs: Prefix, rhs: Prefix) -> Bool {
        lhs.text == rhs.text && lhs.range.location == rhs.range.location && lhs.needsSpace == rhs.needsSpace
    }

    func insertion(of completion: Completion) -> (range: CFRange, text: String, replacement: String) {
        let replacement = needsSpace ? completion.draftText : completion.insertion
        if replacement.hasPrefix(text) {
            return (CFRange(location: range.location + range.length, length: 0), String(replacement.dropFirst(text.count)), replacement)
        }
        return (range, replacement, replacement)
    }
}

private enum ComposerShortcut: Equatable {
    case previous, next, dismiss, tab, enter

    init?(keyCode: Int64, flags: CGEventFlags) {
        let modifiers = flags.intersection([.maskCommand, .maskShift, .maskAlternate, .maskControl])
        if keyCode == 48 && modifiers == .maskShift {
            self = .previous
            return
        }
        guard modifiers.isEmpty else { return nil }
        switch keyCode {
        case 126: self = .previous
        case 125: self = .next
        case 53: self = .dismiss
        case 48: self = .tab
        case 36, 76: self = .enter
        default: return nil
        }
    }
}

private enum TabCompletionAction: Equatable {
    case insert(Completion), lookup, passThrough

    init(prefix: Prefix, choice: Completion?, canLookup: Bool, dismissed: Bool) {
        if dismissed {
            self = .passThrough
        } else if let choice {
            let edit = prefix.insertion(of: choice)
            self = edit.text.isEmpty && edit.range.length == 0 ? .passThrough : .insert(choice)
        } else {
            self = canLookup ? .lookup : .passThrough
        }
    }
}

private func keyboardTextChunks(_ value: String) -> [[UInt16]] {
    var chunks: [[UInt16]] = []
    var chunk: [UInt16] = []
    for scalar in value.unicodeScalars {
        let units = Array(String(scalar).utf16)
        // Core Graphics can truncate long Unicode strings attached to one event.
        if chunk.count + units.count > 16 {
            chunks.append(chunk)
            chunk.removeAll(keepingCapacity: true)
        }
        chunk.append(contentsOf: units)
    }
    if !chunk.isEmpty { chunks.append(chunk) }
    return chunks
}

private final class LocalAPI {
    private struct Rooms: Decodable { let rooms: [Room] }
    private struct Completions: Decodable { let items: [Completion] }
    struct Projects: Decodable {
        let projects: [ProjectPanelProject]
        let active_project: String
    }
    struct CreatedProject: Decodable { let project: ProjectPanelProject }
    struct Status: Decodable { let ok: Bool }
    struct OpenedActivity: Decodable { let url: String?; let focused: Bool? }
    struct SyncResult: Decodable {
        struct SourceError: Decodable { let source: String }
        let errors: [SourceError]
    }
    struct Failure: Error { let message: String }
    private struct HTTPFailure: Decodable { let detail: String }

    private let base: URL
    private let session: URLSession

    init(base: URL) {
        self.base = base
        let config = URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary = ["HTTPEnable": false, "HTTPSEnable": false, "SOCKSEnable": false]
        config.timeoutIntervalForRequest = 2
        config.timeoutIntervalForResource = 90
        self.session = URLSession(configuration: config)
    }

    func rooms(_ receive: @escaping ([Room]?) -> Void) {
        let url = base.appendingPathComponent("api/agent/composer/rooms")
        send(URLRequest(url: url)) { data in
            receive(data.flatMap { try? JSONDecoder().decode(Rooms.self, from: $0).rooms })
        }
    }

    @discardableResult
    func completions(room: Room, prefix: String, catalog: Bool = false,
                     receive: @escaping ([Completion]?) -> Void) -> URLSessionDataTask? {
        var parts = URLComponents(url: base.appendingPathComponent("api/agent/completions"), resolvingAgainstBaseURL: false)
        parts?.queryItems = [URLQueryItem(name: "project_slug", value: room.projectSlug),
                            URLQueryItem(name: "prefix", value: prefix)]
        if catalog { parts?.queryItems?.append(URLQueryItem(name: "catalog", value: "true")) }
        guard let url = parts?.url else { return nil }
        return send(URLRequest(url: url)) { data in
            receive(data.flatMap { try? JSONDecoder().decode(Completions.self, from: $0).items })
        }
    }

    func projects(_ receive: @escaping (Result<Projects, Failure>) -> Void) {
        request("api/projects", receive: receive)
    }

    func botCreatorURL(project slug: String?) -> URL? {
        var parts = URLComponents(url: base.appendingPathComponent("bot-creator"), resolvingAgainstBaseURL: false)
        parts?.queryItems = [URLQueryItem(name: "embedded", value: "1")]
        if let slug { parts?.queryItems?.append(URLQueryItem(name: "project", value: slug)) }
        return parts?.url
    }

    func replyActions(reference: ReplyActionReference, action: ReplyAction? = nil,
                      receive: @escaping (Result<ReplyActionState, Failure>) -> Void) {
        request("api/message-actions/\(reference.token)", method: action == nil ? "GET" : "POST",
                query: [URLQueryItem(name: "view", value: reference.view)],
                body: action.map { ["action": $0.rawValue] },
                origin: action == nil ? nil : ReplyActionReference.origin(of: base), timeout: 12,
                receive: receive)
    }

    func project(_ slug: String, receive: @escaping (Result<ProjectPanelDetail, Failure>) -> Void) {
        request("api/projects/\(slug)", query: [URLQueryItem(name: "include_activity", value: "true")], receive: receive)
    }

    func createProject(slug: String, name: String, firstURL: String?, receive: @escaping (Result<CreatedProject, Failure>) -> Void) {
        var fields: [String: Any] = ["slug": slug, "name": name]
        if let firstURL { fields["first_source_url"] = firstURL }
        request("api/projects", method: "POST", body: fields, timeout: 45, receive: receive)
    }

    func addLink(_ slug: String, url: String, monitor: Bool, receive: @escaping (Result<Status, Failure>) -> Void) {
        request("api/projects/\(slug)/links", method: "POST", body: ["url": url, "monitor": monitor],
                timeout: 20, receive: receive)
    }

    func focusProject(_ slug: String, receive: @escaping (Result<Status, Failure>) -> Void) {
        request("api/projects/\(slug)/focus", method: "POST", timeout: 45, receive: receive)
    }

    func openActivity(_ slug: String, id: Int, receive: @escaping (Result<OpenedActivity, Failure>) -> Void) {
        request("api/projects/\(slug)/activity/\(id)/open", method: "POST", timeout: 10, receive: receive)
    }

    func syncProject(_ slug: String, receive: @escaping (Result<SyncResult, Failure>) -> Void) {
        request("api/sync", method: "POST", query: [URLQueryItem(name: "project_slug", value: slug)],
                timeout: 75, receive: receive)
    }

    func configureNotifications(_ slug: String, enabled: Bool, receive: @escaping (Result<Status, Failure>) -> Void) {
        request("api/projects/\(slug)/notifications", method: "PATCH", body: ["enabled": enabled], receive: receive)
    }

    private func request<Response: Decodable>(
        _ path: String, method: String = "GET", query: [URLQueryItem] = [],
        body: [String: Any]? = nil, origin: String? = nil, timeout: TimeInterval = 4,
        receive: @escaping (Result<Response, Failure>) -> Void
    ) {
        var components = URLComponents(url: base.appendingPathComponent(path), resolvingAgainstBaseURL: false)
        if !query.isEmpty { components?.queryItems = query }
        guard let url = components?.url else { receive(.failure(Failure(message: "项目地址无效。"))); return }
        var request = URLRequest(url: url, timeoutInterval: timeout)
        request.httpMethod = method
        if let body {
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        }
        if let origin { request.setValue(origin, forHTTPHeaderField: "Origin") }
        session.dataTask(with: request) { data, response, _ in
            let result: Result<Response, Failure>
            if let data, let response = response as? HTTPURLResponse {
                if (200..<300).contains(response.statusCode), let value = try? JSONDecoder().decode(Response.self, from: data) {
                    result = .success(value)
                } else {
                    let detail = try? JSONDecoder().decode(HTTPFailure.self, from: data).detail
                    result = .failure(Failure(message: detail ?? "项目操作暂时无法完成。"))
                }
            } else {
                result = .failure(Failure(message: "项目服务暂时没有响应，请稍后重试。"))
            }
            DispatchQueue.main.async { receive(result) }
        }.resume()
    }

    @discardableResult
    private func send(_ request: URLRequest, receive: @escaping (Data?) -> Void) -> URLSessionDataTask {
        let task = session.dataTask(with: request) { data, response, _ in
            let code = (response as? HTTPURLResponse)?.statusCode ?? 0
            DispatchQueue.main.async { receive((200..<300).contains(code) ? data : nil) }
        }
        task.resume()
        return task
    }
}

enum AX {
    static func get(_ element: AXUIElement, _ attribute: String) -> CFTypeRef? {
        var value: CFTypeRef?
        return AXUIElementCopyAttributeValue(element, attribute as CFString, &value) == .success ? value : nil
    }

    static func element(_ element: AXUIElement, _ attribute: String) -> AXUIElement? {
        guard let value = get(element, attribute), CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
        return (value as! AXUIElement)
    }

    static func string(_ element: AXUIElement, _ attribute: String) -> String? {
        get(element, attribute) as? String
    }

    static func children(_ element: AXUIElement) -> [AXUIElement] {
        get(element, kAXChildrenAttribute) as? [AXUIElement] ?? []
    }

    static func isSelectedThread(_ element: AXUIElement) -> Bool {
        isSelectedThread(get(element, "AXDOMClassList") as? [String] ?? [])
    }

    static func isSelectedThread(_ classes: [String]) -> Bool {
        classes.contains("ThreadListItem-module__isSelected")
    }

    static func frame(_ element: AXUIElement) -> CGRect? {
        guard let point = get(element, kAXPositionAttribute), CFGetTypeID(point) == AXValueGetTypeID(),
              let size = get(element, kAXSizeAttribute), CFGetTypeID(size) == AXValueGetTypeID() else { return nil }
        var origin = CGPoint.zero
        var dimensions = CGSize.zero
        guard AXValueGetValue(point as! AXValue, .cgPoint, &origin),
              AXValueGetValue(size as! AXValue, .cgSize, &dimensions),
              origin.x.isFinite, origin.y.isFinite, dimensions.width > 0, dimensions.height > 0 else { return nil }
        return CGRect(origin: origin, size: dimensions)
    }

    static func selection(_ element: AXUIElement) -> CFRange? {
        guard let value = get(element, kAXSelectedTextRangeAttribute), CFGetTypeID(value) == AXValueGetTypeID() else { return nil }
        var range = CFRange()
        return AXValueGetValue(value as! AXValue, .cfRange, &range) ? range : nil
    }

    static func select(_ element: AXUIElement, _ range: CFRange) -> Bool {
        var range = range
        guard let value = AXValueCreate(.cfRange, &range) else { return false }
        return AXUIElementSetAttributeValue(element, kAXSelectedTextRangeAttribute as CFString, value) == .success
    }
}

private struct Composer {
    let room: Room
    let pid: pid_t
    let field: AXUIElement
    let frame: CGRect
    let prefix: Prefix?
}

private final class BeeperAccessibility {
    private struct Heading {
        let room: Room
        let element: AXUIElement
        let attribute: String
        let selectedThread: AXUIElement?

        var stillMatches: Bool {
            guard AX.string(element, attribute)?.precomposedStringWithCanonicalMapping == room.title.precomposedStringWithCanonicalMapping else {
                return false
            }
            return selectedThread.map(AX.isSelectedThread) ?? true
        }
    }

    private var application: (pid_t, AXUIElement)?
    private var lastHeading: (window: AXUIElement, field: AXUIElement, heading: Heading, expires: TimeInterval)?
    private var rejectedField: (window: AXUIElement, field: AXUIElement, expires: TimeInterval)?

    private func frontApplication() -> (pid_t, AXUIElement)? {
        guard let running = NSWorkspace.shared.frontmostApplication,
              running.bundleIdentifier == beeperBundleID else { return nil }
        let pid = running.processIdentifier
        if application?.0 != pid {
            let app = AXUIElementCreateApplication(pid)
            AXUIElementSetMessagingTimeout(app, 0.12)
            AXUIElementSetAttributeValue(app, "AXManualAccessibility" as CFString, kCFBooleanTrue)
            application = (pid, app)
            lastHeading = nil
            rejectedField = nil
        }
        return application
    }

    func frontWindow() -> AXUIElement? {
        guard let (_, app) = frontApplication() else { return nil }
        return AX.element(app, kAXFocusedWindowAttribute)
    }

    func focusedComposer(rooms: [Room], forceHeading: Bool = false) -> Composer? {
        guard !rooms.isEmpty, let (pid, app) = frontApplication(),
              let field = AX.element(app, kAXFocusedUIElementAttribute),
              let window = AX.element(app, kAXFocusedWindowAttribute) else { return nil }

        let now = ProcessInfo.processInfo.systemUptime
        if !forceHeading, let rejected = rejectedField, now < rejected.expires,
           CFEqual(window, rejected.window), CFEqual(field, rejected.field) { return nil }
        guard let fieldFrame = AX.frame(field) else { return nil }
        let room: Room
        if !forceHeading, let cached = lastHeading, (now < cached.expires || cached.heading.selectedThread != nil),
           CFEqual(window, cached.window), CFEqual(field, cached.field),
           rooms.contains(cached.heading.room), cached.heading.stillMatches {
            room = cached.heading.room
        } else {
            guard let windowFrame = AX.frame(window),
                  windowFrame.contains(CGPoint(x: fieldFrame.midX, y: fieldFrame.midY)),
                  isComposer(field, frame: fieldFrame, window: windowFrame),
                  let found = Self.roomAtHeading(window: window, frame: windowFrame, composer: fieldFrame, rooms: rooms) else {
                lastHeading = nil
                rejectedField = (window, field, now + 0.35)
                return nil
            }
            room = found.room
            rejectedField = nil
            lastHeading = (window, field, found, now + 0.35)
        }
        guard let selection = AX.selection(field) else { return nil }
        let draft = AX.string(field, kAXValueAttribute) ?? ""
        guard !draft.isEmpty || selection.location == 0 && selection.length == 0 else { return nil }
        let prefix = Prefix(draft: draft, selection: selection)
        return Composer(room: room, pid: pid, field: field, frame: fieldFrame, prefix: prefix)
    }

    private func isComposer(_ field: AXUIElement, frame: CGRect, window: CGRect) -> Bool {
        let role = AX.string(field, kAXRoleAttribute)
        guard role == kAXTextAreaRole || role == kAXTextFieldRole else { return false }
        var node = field
        for depth in 0..<7 {
            if ["AXDOMIdentifier", kAXIdentifierAttribute].contains(where: { AX.string(node, $0) == "message-input" }) {
                return true
            }
            if (2...4).contains(depth), frame.maxY >= window.maxY - 220,
               hasNearbySendButton(node, composer: frame) {
                return true
            }
            guard let parent = AX.element(node, kAXParentAttribute) else { return false }
            node = parent
        }
        return false
    }

    private func hasNearbySendButton(_ element: AXUIElement, composer: CGRect) -> Bool {
        let vicinity = composer.insetBy(dx: -130, dy: -38)
        var nodes = AX.children(element)
        var inspected = 0
        while let node = nodes.popLast(), inspected < 32 {
            inspected += 1
            if let bounds = AX.frame(node), !bounds.intersects(vicinity) { continue }
            if AX.string(node, kAXRoleAttribute) == kAXButtonRole,
               [kAXTitleAttribute, kAXDescriptionAttribute].contains(where: {
                   AX.string(node, $0) == "Send the message in the composer"
               }) {
                return true
            }
            nodes.append(contentsOf: AX.children(node))
        }
        return false
    }

    static func replyRoom(window: AXUIElement, frame: CGRect, viewport: CGRect, rooms: [Room]) -> ReplyActionRoom? {
        let chatColumn = CGRect(x: viewport.minX, y: viewport.maxY - 65, width: viewport.width, height: 65)
        guard !rooms.isEmpty, let heading = roomAtHeading(window: window, frame: frame, composer: chatColumn,
                                                        rooms: rooms) else { return nil }
        return ReplyActionRoom(chatID: heading.room.chatID, isCurrent: { heading.stillMatches })
    }

    private static func roomAtHeading(window: AXUIElement, frame: CGRect, composer: CGRect, rooms: [Room]) -> Heading? {
        let byTitle = Dictionary(grouping: rooms, by: { $0.title.precomposedStringWithCanonicalMapping })
        if let title = AX.string(window, kAXTitleAttribute)?.precomposedStringWithCanonicalMapping,
           let exact = byTitle[title], exact.count == 1 {
            return Heading(room: exact[0], element: window, attribute: kAXTitleAttribute, selectedThread: nil)
        }

        // The selected conversation header lies within the chat column, above the message history.
        let header = CGRect(x: max(frame.minX, composer.minX - 90), y: frame.minY,
                            width: min(frame.maxX, composer.maxX + 100) - max(frame.minX, composer.minX - 90),
                            height: min(104, max(0, composer.minY - frame.minY)))
        guard header.height > 0 else { return nil }
        var nodes = AX.children(window)
        var matches: [String: Heading] = [:]
        var inspected = 0
        while let node = nodes.popLast(), inspected < 140 {
            inspected += 1
            let bounds = AX.frame(node)
            if let bounds, !bounds.intersects(header) { continue }
            let role = AX.string(node, kAXRoleAttribute)
            if let bounds, header.contains(CGPoint(x: bounds.midX, y: bounds.midY)),
               role == kAXHeadingRole || role == kAXButtonRole || role == kAXStaticTextRole {
                for property in [kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute] {
                    if let label = AX.string(node, property)?.precomposedStringWithCanonicalMapping,
                       let exact = byTitle[label], exact.count == 1 {
                        matches[exact[0].chatID] = Heading(room: exact[0], element: node, attribute: property, selectedThread: nil)
                    }
                }
            }
            nodes.append(contentsOf: AX.children(node))
        }
        if matches.count == 1 { return matches.values.first }
        return roomAtSelectedThread(window: window, frame: frame, composer: composer, byTitle: byTitle)
    }

    private static func roomAtSelectedThread(window: AXUIElement, frame: CGRect, composer: CGRect,
                                             byTitle: [String: [Room]]) -> Heading? {
        // Beeper can hide the conversation title above the composer. Its selected list row stays accessible.
        let sidebar = CGRect(x: frame.minX, y: frame.minY,
                             width: composer.minX - frame.minX, height: frame.height)
        guard sidebar.width > 0 else { return nil }
        var nodes = AX.children(window)
        var selectedThread: AXUIElement?
        var inspected = 0
        while let node = nodes.popLast(), inspected < 480 {
            inspected += 1
            if let bounds = AX.frame(node), !bounds.intersects(sidebar) { continue }
            if AX.isSelectedThread(node) {
                guard selectedThread == nil else { return nil }
                selectedThread = node
            } else {
                nodes.append(contentsOf: AX.children(node))
            }
        }
        guard inspected < 480, nodes.isEmpty, let selectedThread else { return nil }
        nodes = AX.children(selectedThread)
        inspected = 0
        while let node = nodes.popLast(), inspected < 40 {
            inspected += 1
            if AX.string(node, kAXRoleAttribute) == kAXHeadingRole,
               let title = AX.string(node, kAXTitleAttribute)?.precomposedStringWithCanonicalMapping,
               let exact = byTitle[title], exact.count == 1 {
                return Heading(room: exact[0], element: node, attribute: kAXTitleAttribute, selectedThread: selectedThread)
            }
            nodes.append(contentsOf: AX.children(node))
        }
        return nil
    }
}

private final class SuggestionRow: NSView {
    private let choose: () -> Void
    private let keycap = NSTextField(labelWithString: "Tab")
    private let chevron = NSTextField(labelWithString: "›")
    private var pointerArea: NSTrackingArea?
    private var hovered = false
    private var selected = false

    init(frame: NSRect, entry: Completion, commandWidth: CGFloat, choose: @escaping () -> Void) {
        self.choose = choose
        super.init(frame: frame)
        wantsLayer = true
        layer?.cornerRadius = 6
        setAccessibilityElement(true)
        setAccessibilityRole(.button)
        setAccessibilityLabel("\(entry.display)，\(entry.desc)")

        let command = NSTextField(labelWithString: entry.insertion)
        command.font = .monospacedSystemFont(ofSize: 12, weight: .medium)
        command.textColor = .labelColor
        command.toolTip = entry.display
        command.lineBreakMode = .byTruncatingTail
        command.frame = CGRect(x: 10, y: 9, width: commandWidth, height: 16)
        addSubview(command)

        let description = NSTextField(labelWithString: entry.desc)
        description.font = .systemFont(ofSize: 11)
        description.textColor = .secondaryLabelColor
        description.lineBreakMode = .byTruncatingTail
        let descriptionX = 17 + commandWidth
        description.frame = CGRect(x: descriptionX, y: 9, width: max(0, frame.width - descriptionX - 45), height: 16)
        addSubview(description)

        chevron.stringValue = entry.opensSubmenu ? "›" : ""
        chevron.frame = CGRect(x: frame.width - 22, y: 8, width: 12, height: 18)
        chevron.textColor = .tertiaryLabelColor
        chevron.alignment = .center
        addSubview(chevron)

        keycap.frame = CGRect(x: frame.width - 39, y: 9, width: 29, height: 16)
        keycap.font = .systemFont(ofSize: 10, weight: .medium)
        keycap.textColor = .secondaryLabelColor
        keycap.alignment = .center
        keycap.wantsLayer = true
        keycap.layer?.cornerRadius = 4
        keycap.layer?.backgroundColor = NSColor.labelColor.withAlphaComponent(0.075).cgColor
        keycap.isHidden = true
        addSubview(keycap)
    }

    required init?(coder: NSCoder) { return nil }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override func hitTest(_ point: NSPoint) -> NSView? {
        super.hitTest(point) == nil ? nil : self
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let pointerArea { removeTrackingArea(pointerArea) }
        let area = NSTrackingArea(rect: .zero, options: [.inVisibleRect, .mouseEnteredAndExited, .activeAlways],
                                  owner: self, userInfo: nil)
        addTrackingArea(area)
        pointerArea = area
    }

    override func mouseEntered(with event: NSEvent) { hovered = true; updateFill() }
    override func mouseExited(with event: NSEvent) { hovered = false; updateFill() }

    override func mouseDown(with event: NSEvent) {}

    override func mouseUp(with event: NSEvent) {
        if bounds.contains(convert(event.locationInWindow, from: nil)) { choose() }
    }

    override func accessibilityPerformPress() -> Bool {
        choose()
        return true
    }

    func highlight(_ active: Bool, showsTab: Bool) {
        selected = active
        keycap.isHidden = !showsTab
        chevron.isHidden = showsTab
        updateFill()
    }

    private func updateFill() {
        layer?.backgroundColor = selected ? NSColor.controlAccentColor.withAlphaComponent(0.15).cgColor
            : hovered ? NSColor.labelColor.withAlphaComponent(0.065).cgColor : nil
    }
}

private final class SuggestionList: NSView {
    override var isFlipped: Bool { true }
}

private struct SuggestionPlacement: Equatable {
    static let rowHeight: CGFloat = 34
    static let padding: CGFloat = 4

    let frame: CGRect
    let rows: Int

    init?(anchor: CGRect, visible: CGRect, itemCount: Int) {
        let gap: CGFloat = 4
        let overhead = 2 * Self.padding
        let above = visible.maxY - anchor.maxY - gap
        let below = anchor.minY - visible.minY - gap
        let placeAbove = above >= Self.rowHeight + overhead
        let available = min(visible.height, placeAbove ? above : below)
        let width = min(max(anchor.width, 306), min(420, visible.width - 16))
        guard available >= Self.rowHeight + overhead, width >= 150 else { return nil }
        let capacity = min(7, Int((available - overhead) / Self.rowHeight))
        rows = min(capacity, max(itemCount, 1))
        let height = CGFloat(rows) * Self.rowHeight + overhead
        let x = min(max(visible.minX + 8, anchor.minX), visible.maxX - width - 8)
        let y = placeAbove ? anchor.maxY + gap : anchor.minY - gap - height
        frame = CGRect(x: x, y: min(max(y, visible.minY), visible.maxY - height), width: width, height: height)
    }
}

private final class SuggestionPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }

    private var presentedItems: [Completion] = []
    private var placement: SuggestionPlacement?
    private var highlighted: Int?
    private var rows: [SuggestionRow] = []
    private weak var list: SuggestionList?

    init() {
        super.init(contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel],
                   backing: .buffered, defer: false)
        title = "CRMbot Commands"
        level = .floating
        collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary, .ignoresCycle]
        backgroundColor = .clear
        isOpaque = false
        hasShadow = true
        hidesOnDeactivate = false
        isReleasedWhenClosed = false
    }

    func render(items: [Completion], selected: Int, composer: CGRect, loading: Bool,
                keyboardAvailable: Bool, canCompleteWithTab: Bool, choose: @escaping (Completion) -> Void) {
        guard !items.isEmpty || loading, let primary = NSScreen.screens.first else { orderOut(nil); return }
        let anchor = CGRect(x: composer.minX, y: primary.frame.maxY - composer.maxY,
                            width: composer.width, height: composer.height)
        let screen = NSScreen.screens.first { $0.frame.contains(CGPoint(x: anchor.midX, y: anchor.midY)) } ?? primary
        guard let placement = SuggestionPlacement(anchor: anchor, visible: screen.visibleFrame, itemCount: items.count) else {
            orderOut(nil)
            return
        }
        let selection = keyboardAvailable && items.indices.contains(selected) ? selected : nil
        if isVisible, presentedItems == items, self.placement == placement {
            updateSelection(selection, canCompleteWithTab: canCompleteWithTab)
            return
        }

        let scrollOrigin = isVisible && presentedItems == items ? list?.visibleRect.origin : nil
        presentedItems = items
        self.placement = placement
        highlighted = nil
        rows.removeAll()
        list = nil
        let rowHeight = SuggestionPlacement.rowHeight
        let pad = SuggestionPlacement.padding
        let width = placement.frame.width
        let height = placement.frame.height
        let content = NSVisualEffectView(frame: CGRect(x: 0, y: 0, width: width, height: height))
        content.material = .menu
        content.blendingMode = .behindWindow
        content.state = .active
        content.wantsLayer = true
        content.layer?.cornerRadius = 10
        content.layer?.masksToBounds = true
        content.layer?.borderColor = NSColor.separatorColor.cgColor
        content.layer?.borderWidth = 0.6

        if items.isEmpty {
            let status = NSTextField(labelWithString: "查找指令…")
            status.font = .systemFont(ofSize: 12)
            status.textColor = .secondaryLabelColor
            status.frame = CGRect(x: 14, y: 13, width: width - 28, height: 16)
            content.addSubview(status)
        } else {
            let area = CGRect(x: pad, y: pad, width: width - 2 * pad,
                              height: CGFloat(placement.rows) * rowHeight)
            let scrollView = NSScrollView(frame: area)
            scrollView.borderType = .noBorder
            scrollView.drawsBackground = false
            scrollView.scrollerStyle = .overlay
            scrollView.hasVerticalScroller = items.count > placement.rows
            scrollView.verticalScrollElasticity = .none
            let document = SuggestionList(frame: CGRect(x: 0, y: 0, width: area.width,
                                                        height: CGFloat(items.count) * rowHeight))
            let commandFont = NSFont.monospacedSystemFont(ofSize: 12, weight: .medium)
            let longest = items.map { $0.insertion.size(withAttributes: [.font: commandFont]).width }.max() ?? 0
            let commandWidth = min(max(72, ceil(longest)), area.width * 0.53)
            for (index, entry) in items.enumerated() {
                let row = SuggestionRow(frame: CGRect(x: 0, y: CGFloat(index) * rowHeight,
                                                      width: area.width, height: rowHeight), entry: entry,
                                        commandWidth: commandWidth) { choose(entry) }
                document.addSubview(row)
                rows.append(row)
            }
            scrollView.documentView = document
            content.addSubview(scrollView)
            list = document
            if let scrollOrigin {
                let clip = scrollView.contentView
                clip.scroll(to: clip.constrainBoundsRect(CGRect(origin: scrollOrigin, size: clip.bounds.size)).origin)
                scrollView.reflectScrolledClipView(clip)
            }
        }
        contentView = content
        setFrame(placement.frame, display: true)
        updateSelection(selection, canCompleteWithTab: canCompleteWithTab)
        orderFrontRegardless()
    }

    private func updateSelection(_ selected: Int?, canCompleteWithTab: Bool) {
        if selected != highlighted {
            if let highlighted { rows[highlighted].highlight(false, showsTab: false) }
            if let selected { list?.scrollToVisible(rows[selected].frame) }
            highlighted = selected
        }
        if let selected { rows[selected].highlight(true, showsTab: canCompleteWithTab) }
    }
}

private enum ComposerPolling {
    case background
    case waitingForAccessibility
    case active

    init(beeperForeground: Bool, accessibilityTrusted: Bool) {
        if !beeperForeground {
            self = .background
        } else {
            self = accessibilityTrusted ? .active : .waitingForAccessibility
        }
    }

    var interval: TimeInterval? {
        switch self {
        case .background: return nil
        case .waitingForAccessibility: return 2
        case .active: return 0.085
        }
    }
}

private enum ComposerAccess {
    case accessibility, keyboard

    var menuTitle: String {
        switch self {
        case .accessibility: return "开启辅助功能以显示 / 命令"
        case .keyboard: return "开启输入监控以使用 Tab"
        }
    }

    var settingsURL: URL? {
        let pane = self == .accessibility ? "Accessibility" : "ListenEvent"
        return URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_\(pane)")
    }
}

private final class ComposerApp: NSObject, NSApplicationDelegate {
    private typealias DetailReceiver = (Result<ProjectPanelDetail, LocalAPI.Failure>) -> Void
    private typealias ProjectsReceiver = (Result<LocalAPI.Projects, LocalAPI.Failure>) -> Void

    private let api: LocalAPI
    private let shouldRequestAccess: Bool
    private let accessibility = BeeperAccessibility()
    private let panel = SuggestionPanel()
    private let projectToolbar = ProjectToolbar()
    private let projectPanel = ProjectPanel()
    private let replyActions: BeeperReplyActions
    private var rooms: [Room] = []
    private var active: Composer?
    private var suggestions: [Completion] = []
    private var selected = 0
    private var loading = false
    private var cache = CompletionCache()
    private var recentCommands: [String: [String]] = [:]
    private var catalogue: [Completion]?
    private var catalogueTask: URLSessionDataTask?
    private var nextCatalogueRefresh: TimeInterval = 0
    private var lookupID = UUID()
    private var pendingTab: (id: UUID, composer: Composer, prefix: Prefix)?
    private var scheduledLookup: DispatchWorkItem?
    private var lookupTask: URLSessionDataTask?
    private var dismissed: (room: String, original: Prefix, replacement: String?)?
    private var nextRoomRefresh: TimeInterval = 0
    private var nextToolbarRefresh: TimeInterval = 0
    private var projects: [ProjectPanelProject] = []
    private var defaultProjectSlug: String?
    private var projectsValidUntil: TimeInterval = 0
    private var projectCatalogGeneration = 0
    private var projectListWaiters: [ProjectsReceiver] = []
    private var workspaceDetails: [String: (value: ProjectPanelDetail, validUntil: TimeInterval)] = [:]
    private var workspaceReads: [String: (id: UUID, receivers: [DetailReceiver])] = [:]
    private var workspaceWarmedInForeground = false
    private var warmedProjectSlug: String?
    private var lastProjectSlug: String?
    private var projectDetailRequest = UUID()
    private var projectPanelRequest = UUID()
    private var pendingProject: (name: String, slug: String)?
    private var projectFormSuspended = false
    private var tap: CFMachPort?
    private var nextKeyboardAttempt: TimeInterval = 0
    private var polling = ComposerPolling.background
    private var pollTimer: Timer?
    private var activationObserver: NSObjectProtocol?
    private var requestedKeyboardAccess = false
    private var accessNotice: ComposerAccess?
    private var accessStatusItem: NSStatusItem?

    init(apiURL: URL, requestAccess: Bool) {
        self.api = LocalAPI(base: apiURL)
        self.replyActions = BeeperReplyActions(base: apiURL)
        self.shouldRequestAccess = requestAccess
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        bindProjectControls()
        replyActions.read = { [weak self] reference, receive in
            self?.api.replyActions(reference: reference) { result in
                switch result {
                case .success(let state): receive(state)
                case .failure: receive(nil)
                }
            }
        }
        replyActions.perform = { [weak self] reference, action, receive in
            self?.api.replyActions(reference: reference, action: action) { result in
                switch result {
                case .success(let state):
                    receive(state.ok != false, state.status ?? "操作已完成。", state.can_update)
                case .failure(let failure):
                    receive(false, failure.message, nil)
                }
            }
        }
        if shouldRequestAccess {
            let options = ["AXTrustedCheckOptionPrompt": true] as CFDictionary
            _ = AXIsProcessTrustedWithOptions(options)
        }
        if !AXIsProcessTrusted() {
            print("Grant CRMbot Composer Accessibility in System Settings → Privacy & Security → Accessibility.")
        }
        activationObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main
        ) { [weak self] _ in
            self?.nextToolbarRefresh = 0
            self?.tick()
        }
        tick()
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let activationObserver { NSWorkspace.shared.notificationCenter.removeObserver(activationObserver) }
        pollTimer?.invalidate()
        catalogueTask?.cancel()
        cancelLookup()
        projectToolbar.dismissCreator()
        projectPanel.orderOut(nil)
        replyActions.hide()
    }

    private func showAccessNotice(_ issue: ComposerAccess?) {
        guard issue != accessNotice else { return }
        accessNotice = issue
        if let item = accessStatusItem { NSStatusBar.system.removeStatusItem(item) }
        accessStatusItem = nil
        guard let issue else { return }
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.title = "CRMbot"
        item.button?.toolTip = issue.menuTitle
        item.menu = Self.accessMenu(for: issue, target: self)
        accessStatusItem = item
    }

    fileprivate static func accessMenu(for issue: ComposerAccess, target: ComposerApp?) -> NSMenu {
        let menu = NSMenu(title: "CRMbot")
        let settings = NSMenuItem(title: issue.menuTitle, action: #selector(openAccessSettings), keyEquivalent: "")
        settings.target = target
        menu.addItem(settings)
        let copy = NSMenuItem(title: "复制 / 命令", action: nil, keyEquivalent: "")
        let commands = NSMenu(title: copy.title)
        for completion in CompletionList.quick {
            let command = NSMenuItem(title: completion.display, action: #selector(copyCommand(_:)), keyEquivalent: "")
            command.target = target
            command.representedObject = completion.draftText
            command.toolTip = completion.desc
            commands.addItem(command)
        }
        copy.submenu = commands
        menu.addItem(copy)
        return menu
    }

    @objc private func copyCommand(_ sender: NSMenuItem) {
        guard let command = sender.representedObject as? String else { return }
        let clipboard = NSPasteboard.general
        clipboard.clearContents()
        clipboard.setString(command, forType: .string)
    }

    @objc private func openAccessSettings() {
        if accessNotice == .keyboard, !CGPreflightListenEventAccess() {
            _ = CGRequestListenEventAccess()
        }
        if let url = accessNotice?.settingsURL { NSWorkspace.shared.open(url) }
    }

    private func bindProjectControls() {
        projectToolbar.onProjects = { [weak self] in self?.openProjectPanel() }
        projectToolbar.onCreator = { [weak self] in self?.openBotCreator() }
        projectToolbar.onCreatorClosed = { [weak self] in
            guard let self else { return }
            self.projectsValidUntil = 0
            self.projectCatalogGeneration += 1
            self.workspaceDetails.removeAll()
            self.warmedProjectSlug = nil
            self.nextRoomRefresh = 0
            self.nextToolbarRefresh = 0
        }
        projectPanel.onSelectProject = { [weak self] slug in self?.loadProject(slug) }
        projectPanel.onCreateProject = { [weak self] name, url in self?.createProject(name: name, firstURL: url) }
        projectPanel.onDiscoverSources = { [weak self] slug in self?.openBotCreator(project: slug) }
        projectPanel.onAddLink = { [weak self] slug, url, monitor in
            self?.api.addLink(slug, url: url, monitor: monitor) { [weak self] result in
                self?.reloadProject(slug, after: result)
            }
        }
        projectPanel.onFocusProject = { [weak self] slug in
            self?.api.focusProject(slug) { [weak self] result in
                guard let self else { return }
                switch result {
                case .success:
                    self.lastProjectSlug = slug
                    self.nextRoomRefresh = 0
                    self.projectPanel.orderOut(nil)
                case .failure(let failure): self.projectPanel.showError(failure.message)
                }
            }
        }
        projectPanel.onOpenSignal = { [weak self] slug, id in
            self?.api.openActivity(slug, id: id) { [weak self] result in
                guard let self else { return }
                switch result {
                case .success(let item):
                    if item.focused == true {
                        self.projectPanel.orderOut(nil)
                    } else if let raw = item.url, let url = webURL(raw), NSWorkspace.shared.open(url) {
                        self.projectPanel.orderOut(nil)
                    } else {
                        self.projectPanel.showError("暂时无法打开原文。")
                    }
                case .failure(let failure): self.projectPanel.showError(failure.message)
                }
            }
        }
        projectPanel.onSync = { [weak self] slug in
            self?.api.syncProject(slug) { [weak self] result in
                switch result {
                case .success(let sync):
                    self?.loadProject(slug, refresh: true, note: sync.errors.isEmpty ? nil : "部分来源未能同步，已有动态仍可查看。")
                case .failure(let failure): self?.projectPanel.showError(failure.message)
                }
            }
        }
        projectPanel.onToggleNotifications = { [weak self] slug, enabled in
            self?.api.configureNotifications(slug, enabled: enabled) { [weak self] result in
                self?.reloadProject(slug, after: result)
            }
        }
    }

    private func openBotCreator(project slug: String? = nil) {
        guard projectToolbar.isVisible, let url = api.botCreatorURL(project: slug) else { return }
        if projectPanel.isVisible {
            projectFormSuspended = projectPanel.editingProjectForm
            projectPanel.orderOut(nil)
        }
        resetSuggestions()
        replyActions.hide()
        projectToolbar.presentCreator(BotCreatorView(url: url))
    }

    private func openProjectPanel() {
        projectToolbar.dismissCreator()
        if projectPanel.editingProjectForm && (projectPanel.isVisible || projectFormSuspended) {
            projectFormSuspended = false
            projectPanel.resume(at: projectToolbar.frame)
            return
        }
        let request = UUID()
        projectPanelRequest = request
        if projectPanel.isVisible {
            projectPanel.dismiss()
            return
        }
        resetSuggestions()
        let anchor = projectToolbar.frame
        let preferred = active?.room.projectSlug ?? lastProjectSlug ?? defaultProjectSlug ?? projects.first?.slug
        let initialDetail = preferred.flatMap { workspaceDetails[$0]?.value }
        projectPanel.present(anchor: anchor, projects: projects, slug: preferred,
                             awaitingProjects: true, initialDetail: initialDetail)
        readProjects { [weak self] result in
            guard let self, self.projectPanelRequest == request, self.projectPanel.isVisible else { return }
            switch result {
            case .success(let list):
                self.projectPanel.setProjects(list.projects, preferred: preferred ?? list.active_project)
            case .failure(let failure):
                self.projectPanel.showError(failure.message)
            }
        }
    }

    private func readProjects(_ receive: @escaping ProjectsReceiver) {
        if let defaultProjectSlug, ProcessInfo.processInfo.systemUptime < projectsValidUntil {
            receive(.success(.init(projects: projects, active_project: defaultProjectSlug)))
            return
        }
        projectListWaiters.append(receive)
        guard projectListWaiters.count == 1 else { return }
        fetchProjectList()
    }

    private func fetchProjectList() {
        let generation = projectCatalogGeneration
        api.projects { [weak self] result in
            guard let self else { return }
            if self.projectCatalogGeneration != generation {
                self.fetchProjectList()
                return
            }
            if case .success(let list) = result {
                self.projects = list.projects
                self.defaultProjectSlug = list.active_project
                self.projectsValidUntil = ProcessInfo.processInfo.systemUptime + 25
            }
            let waiters = self.projectListWaiters
            self.projectListWaiters.removeAll(keepingCapacity: true)
            for waiter in waiters { waiter(result) }
        }
    }

    private func readProject(_ slug: String, refresh: Bool = false, receive: @escaping DetailReceiver) {
        if !refresh, let cached = workspaceDetails[slug], ProcessInfo.processInfo.systemUptime < cached.validUntil {
            receive(.success(cached.value))
            return
        }
        if !refresh, workspaceReads[slug] != nil {
            workspaceReads[slug]?.receivers.append(receive)
            return
        }
        if refresh { workspaceDetails.removeValue(forKey: slug) }
        let id = UUID()
        workspaceReads[slug] = (id, (workspaceReads[slug]?.receivers ?? []) + [receive])
        api.project(slug) { [weak self] result in
            guard let self, let pending = self.workspaceReads[slug], pending.id == id else { return }
            self.workspaceReads.removeValue(forKey: slug)
            if case .success(let value) = result {
                if self.workspaceDetails.count >= 16,
                   let oldest = self.workspaceDetails.min(by: { $0.value.validUntil < $1.value.validUntil }) {
                    self.workspaceDetails.removeValue(forKey: oldest.key)
                }
                self.workspaceDetails[slug] = (value, ProcessInfo.processInfo.systemUptime + 12)
            }
            for receiver in pending.receivers { receiver(result) }
        }
    }

    private func loadProject(_ slug: String, refresh: Bool = false, note: String? = nil) {
        let request = UUID()
        projectDetailRequest = request
        readProject(slug, refresh: refresh) { [weak self] result in
            guard let self, self.projectDetailRequest == request, self.projectPanel.isVisible || self.projectFormSuspended else { return }
            switch result {
            case .success(let detail):
                self.projectPanel.showProject(detail)
                if let note { self.projectPanel.showError(note) }
            case .failure(let failure): self.projectPanel.showError(failure.message)
            }
        }
    }

    private func reloadProject(_ slug: String, after result: Result<LocalAPI.Status, LocalAPI.Failure>) {
        switch result {
        case .success: loadProject(slug, refresh: true)
        case .failure(let failure): projectPanel.showError(failure.message)
        }
    }

    private func createProject(name: String, firstURL: String?) {
        if pendingProject?.name != name { pendingProject = (name, newProjectSlug(name)) }
        guard let pendingProject else { return }
        api.createProject(slug: pendingProject.slug, name: name, firstURL: firstURL) { [weak self] result in
            guard let self else { return }
            switch result {
            case .success(let created):
                if !self.projects.contains(where: { $0.slug == created.project.slug }) { self.projects.append(created.project) }
                self.projectPanel.setProjects(self.projects)
                self.lastProjectSlug = created.project.slug
                self.nextRoomRefresh = 0
                self.projectsValidUntil = 0
                self.projectCatalogGeneration += 1
                self.loadProject(created.project.slug, refresh: true)
                self.pendingProject = nil
            case .failure(let failure): self.projectPanel.showError(failure.message)
            }
        }
    }

    private func updatePolling(_ next: ComposerPolling) {
        guard polling != next else { return }
        polling = next
        pollTimer?.invalidate()
        pollTimer = nil
        if let tap { CGEvent.tapEnable(tap: tap, enable: next == .active) }
        guard let interval = next.interval else { return }
        let timer = Timer(timeInterval: interval, repeats: true) { [weak self] _ in self?.tick() }
        if next == .waitingForAccessibility { timer.tolerance = 0.2 }
        pollTimer = timer
        RunLoop.main.add(timer, forMode: .common)
    }

    private func tick() {
        let frontmost = NSWorkspace.shared.frontmostApplication
        let beeperForeground = frontmost?.bundleIdentifier == beeperBundleID
        let accessibilityTrusted = AXIsProcessTrusted()
        if !accessibilityTrusted {
            showAccessNotice(.accessibility)
        } else if tap != nil || accessNotice == .accessibility {
            showAccessNotice(nil)
        }
        updatePolling(ComposerPolling(beeperForeground: beeperForeground, accessibilityTrusted: accessibilityTrusted))
        guard polling == .active else {
            if frontmost?.processIdentifier != getpid() {
                projectToolbar.dismissCreator()
            }
            if !projectToolbar.creatorIsVisible { projectToolbar.orderOut(nil) }
            if frontmost?.processIdentifier != getpid() || !replyActions.contextIsVisible {
                replyActions.hide()
            }
            if !beeperForeground && frontmost?.processIdentifier != getpid() {
                workspaceWarmedInForeground = false
                warmedProjectSlug = nil
            }
            if frontmost?.processIdentifier != getpid() && projectPanel.isVisible {
                projectFormSuspended = projectPanel.editingProjectForm
                projectPanel.orderOut(nil)
            }
            changeComposer(nil)
            return
        }
        let now = ProcessInfo.processInfo.systemUptime
        if !workspaceWarmedInForeground {
            workspaceWarmedInForeground = true
            readProjects { [weak self] result in
                guard let self, case .success(let list) = result else { return }
                self.warmProject(self.active?.room.projectSlug ?? self.lastProjectSlug ?? list.active_project)
            }
        }
        if now >= nextToolbarRefresh {
            nextToolbarRefresh = now + 0.25
            if let window = accessibility.frontWindow(), let frame = AX.frame(window) {
                projectToolbar.show(over: frame)
                if projectToolbar.isVisible && !projectToolbar.creatorIsVisible {
                    if projectFormSuspended {
                        projectFormSuspended = false
                        projectPanel.resume(at: projectToolbar.frame)
                    } else if projectPanel.isVisible {
                        projectPanel.align(to: projectToolbar.frame)
                    }
                }
                if !projectPanel.isVisible && !projectToolbar.creatorIsVisible {
                    let projectRooms = rooms
                    replyActions.track(window: window, frame: frame,
                                       avoiding: panel.isVisible ? panel.frame : nil, now: now) { viewport in
                        BeeperAccessibility.replyRoom(window: window, frame: frame, viewport: viewport,
                                                     rooms: projectRooms)
                    }
                }
            } else {
                projectToolbar.dismissCreator()
                projectToolbar.orderOut(nil)
                replyActions.hide()
            }
        }
        projectToolbar.markExpanded(projectPanel.isVisible)
        if projectPanel.isVisible || projectToolbar.creatorIsVisible {
            replyActions.hide()
            changeComposer(nil)
            return
        }
        if tap == nil, now >= nextKeyboardAttempt {
            nextKeyboardAttempt = now + 2
            if installKeyboardTapIfNeeded() {
                showAccessNotice(nil)
                render()
            } else {
                showAccessNotice(.keyboard)
                if shouldRequestAccess, !requestedKeyboardAccess {
                    requestedKeyboardAccess = true
                    _ = CGRequestListenEventAccess()
                }
            }
        }
        if now >= nextRoomRefresh {
            nextRoomRefresh = now + 4
            api.rooms { [weak self] rooms in
                guard let self, let rooms else { return }
                self.rooms = rooms
                if let room = self.active?.room ?? rooms.first {
                    self.warmCatalogue(for: room, now: ProcessInfo.processInfo.systemUptime)
                }
            }
        }
        changeComposer(accessibility.focusedComposer(rooms: rooms))
    }

    private func changeComposer(_ composer: Composer?) {
        let old = active
        active = composer
        let sameField = old.flatMap { previous in composer.map { sameComposer(previous, $0) } } ?? false
        if !sameField && (old != nil || composer != nil) {
            dismissed = nil
            resetSuggestions()
        }
        if let composer {
            lastProjectSlug = composer.room.projectSlug
            warmCatalogue(for: composer.room, now: ProcessInfo.processInfo.systemUptime)
            warmProject(composer.room.projectSlug)
        }
        guard let composer, let prefix = composer.prefix else {
            if old?.prefix != nil { resetSuggestions() }
            dismissed = nil
            return
        }
        if isDismissed(composer.room, prefix: prefix) {
            return
        }
        dismissed = nil
        if sameField, old?.prefix == prefix {
            if old?.frame != composer.frame { render() }
            return
        }
        updateSuggestions(for: composer.room, prefix: prefix)
    }

    private func warmProject(_ slug: String) {
        guard warmedProjectSlug != slug else { return }
        warmedProjectSlug = slug
        readProject(slug) { [weak self] result in
            guard let self, self.warmedProjectSlug == slug, case .success(let detail) = result else { return }
            self.projectPanel.prepareActivity(projects: self.projects, detail: detail)
        }
    }

    private func warmCatalogue(for room: Room, now: TimeInterval) {
        guard catalogueTask == nil, now >= nextCatalogueRefresh else { return }
        nextCatalogueRefresh = now + 5
        catalogueTask = api.completions(room: room, prefix: "/", catalog: true) { [weak self] items in
            guard let self else { return }
            self.catalogueTask = nil
            if let items, !items.isEmpty {
                self.catalogue = items
                self.nextCatalogueRefresh = ProcessInfo.processInfo.systemUptime + 60
            }
            if let current = self.active, let prefix = current.prefix, !prefix.hasArguments,
               !self.isDismissed(current.room, prefix: prefix) {
                self.updateSuggestions(for: current.room, prefix: prefix)
            }
        }
    }

    private func updateSuggestions(for room: Room, prefix: Prefix) {
        cancelLookup()
        if !prefix.hasArguments {
            let matches = immediateSuggestions(for: room, prefix: prefix)
            show(matches, loading: matches.isEmpty && catalogueTask != nil)
            return
        }
        guard CompletionList.permitsLookup(prefix, catalogue: catalogue ?? []) else { show([]); return }
        let now = ProcessInfo.processInfo.systemUptime
        let key = CompletionCache.Key(roomID: room.chatID, query: prefix.query.lowercased())
        if let items = cache.items(for: key, now: now) {
            show(CompletionList.arguments(items, prefix: prefix))
            return
        }
        let matches = CompletionList.arguments(suggestions, prefix: prefix)
        show(matches, loading: true)
        let id = lookupID
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.lookupID == id else { return }
            self.lookupTask = self.api.completions(room: room, prefix: prefix.query) { [weak self] items in
                guard let self, self.lookupID == id, let current = self.active,
                      current.room == room, current.prefix == prefix, !self.isDismissed(room, prefix: prefix) else { return }
                self.lookupTask = nil
                if let items {
                    self.cache.put(items, for: key, now: ProcessInfo.processInfo.systemUptime)
                    self.show(CompletionList.arguments(items, prefix: prefix))
                } else {
                    self.cache.put(matches, for: key, now: ProcessInfo.processInfo.systemUptime, lifetime: 1)
                    self.show(matches)
                }
                if let pending = self.pendingTab, pending.id == id {
                    self.pendingTab = nil
                    if self.sameComposer(pending.composer, current), pending.prefix == prefix,
                       case .insert(let choice) = TabCompletionAction(prefix: prefix, choice: self.suggestions.first,
                                                                     canLookup: false, dismissed: false),
                       let focused = self.focusedMatch(for: pending.composer, prefix: prefix, forceHeading: false) {
                        self.accept(choice, composer: focused, prefix: prefix)
                    }
                }
            }
        }
        scheduledLookup = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.12, execute: work)
    }

    private func immediateSuggestions(for room: Room, prefix: Prefix) -> [Completion] {
        if !prefix.hasArguments {
            return CompletionList.commands(catalogue ?? [], prefix: prefix, recent: recentCommands[room.chatID] ?? [])
        }
        guard CompletionList.permitsLookup(prefix, catalogue: catalogue ?? []) else { return [] }
        let key = CompletionCache.Key(roomID: room.chatID, query: prefix.query.lowercased())
        let items = cache.items(for: key, now: ProcessInfo.processInfo.systemUptime) ?? []
        return CompletionList.arguments(items, prefix: prefix)
    }

    private func cancelLookup() {
        lookupID = UUID()
        pendingTab = nil
        scheduledLookup?.cancel()
        scheduledLookup = nil
        lookupTask?.cancel()
        lookupTask = nil
    }

    private func resetSuggestions() {
        cancelLookup()
        suggestions.removeAll()
        selected = 0
        loading = false
        panel.orderOut(nil)
    }

    private func show(_ items: [Completion], loading: Bool = false) {
        let previous = suggestions.indices.contains(selected) ? suggestions[selected].insertion : nil
        suggestions = items
        selected = items.firstIndex { $0.insertion == previous } ?? 0
        self.loading = loading
        render()
    }

    private func render() {
        guard let active, let prefix = active.prefix, !isDismissed(active.room, prefix: prefix),
              NSWorkspace.shared.frontmostApplication?.processIdentifier == active.pid else {
            panel.orderOut(nil)
            return
        }
        let keyboardAvailable = tap.map { CGEvent.tapIsEnabled(tap: $0) } ?? false
        let choice = suggestions.indices.contains(selected) ? suggestions[selected] : nil
        let action = TabCompletionAction(prefix: prefix, choice: choice, canLookup: false, dismissed: false)
        let canCompleteWithTab: Bool
        if case .insert = action { canCompleteWithTab = keyboardAvailable }
        else { canCompleteWithTab = false }
        panel.render(items: suggestions, selected: selected, composer: active.frame, loading: loading,
                     keyboardAvailable: keyboardAvailable, canCompleteWithTab: canCompleteWithTab) { [weak self] item in
            self?.choose(item)
        }
    }

    private func choose(_ item: Completion) {
        guard panel.isVisible, suggestions.contains(item), let active, let prefix = active.prefix,
              let current = focusedMatch(for: active, prefix: prefix, forceHeading: true) else { return }
        accept(item, composer: current, prefix: prefix)
    }

    private func focusedMatch(for expected: Composer, prefix: Prefix, forceHeading: Bool) -> Composer? {
        guard let current = accessibility.focusedComposer(rooms: rooms, forceHeading: forceHeading),
              sameComposer(current, expected), current.prefix == prefix else { return nil }
        return current
    }

    private func sameComposer(_ first: Composer, _ second: Composer) -> Bool {
        first.room == second.room && first.pid == second.pid && CFEqual(first.field, second.field)
    }

    private func isDismissed(_ room: Room, prefix: Prefix) -> Bool {
        guard let dismissed, dismissed.room == room.chatID else { return false }
        return dismissed.original == prefix
            || (dismissed.original.range.location == prefix.range.location && dismissed.replacement == prefix.text)
    }

    private func installKeyboardTapIfNeeded() -> Bool {
        if tap != nil { return true }
        let mask = CGEventMask(1) << CGEventType.keyDown.rawValue
        guard let port = CGEvent.tapCreate(tap: .cgSessionEventTap, place: .headInsertEventTap,
                                            options: .defaultTap, eventsOfInterest: mask,
                                            callback: { _, type, event, pointer in
            guard let pointer else { return Unmanaged.passUnretained(event) }
            let app = Unmanaged<ComposerApp>.fromOpaque(pointer).takeUnretainedValue()
            if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
                if app.polling == .active, let tap = app.tap { CGEvent.tapEnable(tap: tap, enable: true) }
            } else if type == .keyDown && app.handleKey(event) {
                return nil
            }
            return Unmanaged.passUnretained(event)
        }, userInfo: Unmanaged.passUnretained(self).toOpaque()) else { return false }
        if let source = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, port, 0) {
            CFRunLoopAddSource(CFRunLoopGetMain(), source, .commonModes)
        }
        CGEvent.tapEnable(tap: port, enable: true)
        tap = port
        return true
    }

    private func handleKey(_ event: CGEvent) -> Bool {
        guard polling == .active, !projectPanel.isVisible,
              let shortcut = ComposerShortcut(keyCode: event.getIntegerValueField(.keyboardEventKeycode),
                                              flags: event.flags) else { return false }
        if shortcut == .tab { return acceptTab() }
        guard panel.isVisible, let previous = active,
              let current = accessibility.focusedComposer(rooms: rooms, forceHeading: shortcut == .enter),
              sameComposer(current, previous) else { return false }

        if shortcut == .dismiss {
            dismissed = current.prefix.map { (current.room.chatID, $0, nil) }
            active = current
            resetSuggestions()
            return true
        }

        if previous.prefix != current.prefix { changeComposer(current) }
        guard panel.isVisible, let prefix = current.prefix, !suggestions.isEmpty else { return false }
        switch shortcut {
        case .previous:
            selected = (selected + suggestions.count - 1) % suggestions.count
            render()
        case .next:
            selected = (selected + 1) % suggestions.count
            render()
        case .enter:
            guard suggestions.indices.contains(selected) else { return true }
            return accept(suggestions[selected], composer: current, prefix: prefix)
        case .tab, .dismiss: return false
        }
        return true
    }

    private func acceptTab() -> Bool {
        guard let current = accessibility.focusedComposer(rooms: rooms),
              let prefix = current.prefix else { return false }
        if active.map({ sameComposer($0, current) }) != true { changeComposer(current) }
        let currentMenu = panel.isVisible && active?.prefix == prefix
        let choice = currentMenu && suggestions.indices.contains(selected)
            ? suggestions[selected]
            : immediateSuggestions(for: current.room, prefix: prefix).first
        let action = TabCompletionAction(prefix: prefix, choice: choice,
                                         canLookup: CompletionList.permitsLookup(prefix, catalogue: catalogue ?? []),
                                         dismissed: isDismissed(current.room, prefix: prefix))
        switch action {
        case .passThrough:
            return false
        case .insert(let choice):
            active = current
            return accept(choice, composer: current, prefix: prefix)
        case .lookup:
            if !currentMenu || !loading {
                active = current
                updateSuggestions(for: current.room, prefix: prefix)
            }
            guard loading else { return false }
            pendingTab = (lookupID, current, prefix)
            return true
        }
    }

    @discardableResult
    private func accept(_ item: Completion, composer: Composer, prefix: Prefix) -> Bool {
        let edit = prefix.insertion(of: item)
        guard insert(edit.text, replacing: edit.range, into: composer, prefix: prefix) else { NSSound.beep(); return false }
        let command = item.insertion.split(separator: " ").first.map(String.init) ?? "/"
        let recent = [command] + (recentCommands[composer.room.chatID] ?? []).filter { $0 != command }
        recentCommands[composer.room.chatID] = Array(recent.prefix(3))
        let followUp = prefix.needsSpace && item.opensSubmenu
        dismissed = (composer.room.chatID, prefix, followUp ? nil : edit.replacement)
        cancelLookup()
        panel.orderOut(nil)
        return true
    }

    private func insert(_ value: String, replacing range: CFRange, into composer: Composer, prefix: Prefix) -> Bool {
        if value.isEmpty { return true }
        if range.length > 0, !AX.select(composer.field, range) { return false }
        guard let focused = accessibility.focusedComposer(rooms: rooms),
              focused.room == composer.room, focused.pid == composer.pid, CFEqual(focused.field, composer.field),
              let selection = AX.selection(composer.field),
              selection.location == range.location, selection.length == range.length else { return false }

        // Beeper's Electron composer can acknowledge AXSelectedText without updating its draft.
        if CGPreflightPostEventAccess(),
           let keyDown = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: true),
           let keyUp = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: false) {
            for units in keyboardTextChunks(value) {
                units.withUnsafeBufferPointer { buffer in
                    for event in [keyDown, keyUp] {
                        event.keyboardSetUnicodeString(stringLength: buffer.count, unicodeString: buffer.baseAddress)
                        event.postToPid(composer.pid)
                    }
                }
            }
            return true
        }

        let oldDraft = AX.string(composer.field, kAXValueAttribute)
        if AXUIElementSetAttributeValue(composer.field, kAXSelectedTextAttribute as CFString, value as CFString) == .success,
           let updatedDraft = AX.string(composer.field, kAXValueAttribute), updatedDraft != oldDraft {
            return true
        }
        if range.length > 0 {
            _ = AX.select(composer.field, CFRange(location: prefix.range.location + prefix.range.length, length: 0))
        }
        return false
    }
}

private func localAPIURL(_ raw: String) -> URL? {
    guard let parts = URLComponents(string: raw), parts.scheme == "http",
          let host = parts.host?.lowercased(), ["localhost", "127.0.0.1", "[::1]", "::1"].contains(host),
          parts.user == nil, parts.password == nil, parts.query == nil, parts.fragment == nil else { return nil }
    return parts.url
}

private func webURL(_ raw: String) -> URL? {
    guard let parts = URLComponents(string: raw), ["http", "https"].contains(parts.scheme?.lowercased() ?? ""),
          let host = parts.host?.lowercased(), !host.isEmpty, parts.user == nil, parts.password == nil,
          !["wechat.com", "weixin.qq.com"].contains(where: { host == $0 || host.hasSuffix("." + $0) }) else { return nil }
    return parts.url
}

private func newProjectSlug(_ name: String) -> String {
    let normalized = name.folding(options: [.diacriticInsensitive, .caseInsensitive], locale: Locale(identifier: "en_US_POSIX"))
        .lowercased()
        .replacingOccurrences(of: "[^a-z0-9]+", with: "-", options: .regularExpression)
        .trimmingCharacters(in: CharacterSet(charactersIn: "-"))
    let stem = normalized.isEmpty ? "project" : String(normalized.prefix(45))
    return stem + "-" + UUID().uuidString.prefix(8).lowercased()
}

private func canCreateKeyboardTap() -> Bool {
    let mask = CGEventMask(1) << CGEventType.keyDown.rawValue
    guard let port = CGEvent.tapCreate(tap: .cgSessionEventTap, place: .headInsertEventTap,
                                       options: .defaultTap, eventsOfInterest: mask,
                                       callback: { _, _, event, _ in Unmanaged.passUnretained(event) },
                                       userInfo: nil) else { return false }
    CFMachPortInvalidate(port)
    return true
}

private func selfTest() {
    BeeperReplyActions.selfTest()
    func projectLabel(icon: String) -> String {
        ProjectPanelProject(slug: "studio", name: "Studio", icon: icon, chatID: "").label
    }
    precondition(projectLabel(icon: "") == "Studio")
    precondition(projectLabel(icon: "\u{1F916}\u{FE0F}") == "Studio")
    precondition(projectLabel(icon: "🌲") == "🌲 Studio")
    precondition(AX.isSelectedThread(["ThreadListItem-module__root", "ThreadListItem-module__isSelected"]))
    precondition(!AX.isSelectedThread(["isSelected", "isNextSelected", "ThreadListItem-module__isNextSelected"]))
    precondition(ComposerPolling(beeperForeground: false, accessibilityTrusted: true).interval == nil)
    precondition(ComposerPolling(beeperForeground: false, accessibilityTrusted: false).interval == nil)
    precondition(ComposerPolling(beeperForeground: true, accessibilityTrusted: false).interval == 2)
    precondition(ComposerPolling(beeperForeground: true, accessibilityTrusted: true).interval == 0.085)
    precondition(ComposerShortcut(keyCode: 48, flags: []) == .tab)
    precondition(ComposerShortcut(keyCode: 48, flags: .maskShift) == .previous)
    precondition(ComposerShortcut(keyCode: 48, flags: .maskCommand) == nil)
    precondition(ComposerShortcut(keyCode: 53, flags: []) == .dismiss)
    precondition(ComposerShortcut(keyCode: 76, flags: []) == .enter)
    precondition(ComposerShortcut(keyCode: 126, flags: .maskControl) == nil)
    let longCompletion = "project open " + String(repeating: "a", count: 34) + "🔧 "
    let chunks = keyboardTextChunks(longCompletion)
    precondition(chunks.allSatisfy { $0.count <= 16 })
    precondition(chunks.map { String(decoding: $0, as: UTF16.self) }.joined() == longCompletion)
    let sample = Prefix(draft: "/re continued text", selection: CFRange(location: 3, length: 0))
    precondition(sample?.text == "/re" && sample?.needsSpace == false)
    precondition(Prefix(draft: "/", selection: CFRange(location: 1, length: 0))?.text == "/")
    precondition(Prefix(draft: "\\", selection: CFRange(location: 1, length: 0)) == nil)
    precondition(Prefix(draft: "\\clear", selection: CFRange(location: 6, length: 0)) == nil)
    precondition(Prefix(draft: "/repos", selection: CFRange(location: 3, length: 0)) == nil)
    precondition(Prefix(draft: "/watch git", selection: CFRange(location: 10, length: 0))?.needsSpace == true)
    func prefix(_ text: String) -> Prefix {
        Prefix(draft: text, selection: CFRange(location: (text as NSString).length, length: 0))!
    }
    precondition(!CompletionList.permitsLookup(prefix("/ask why"), catalogue: []))
    precondition(!CompletionList.permitsLookup(prefix("/matrix bind token"), catalogue: []))
    precondition(!CompletionList.permitsLookup(prefix("/draft 12 "), catalogue: []))
    precondition(CompletionList.permitsLookup(prefix("/open 1"), catalogue: []))
    precondition(CompletionList.permitsLookup(prefix("/updates d"), catalogue: []))
    precondition(newProjectSlug("Studio Élan").hasPrefix("studio-elan-"))
    precondition(newProjectSlug("新项目").hasPrefix("project-"))
    precondition(Prefix(draft: "/unsafe\nnew", selection: CFRange(location: 12, length: 0)) == nil)
    precondition(Prefix(draft: "/repos\n", selection: CFRange(location: 7, length: 0)) == nil)
    precondition(Completion(insert: "/watch github <owner/repo>", display: "", desc: "").insertion == "/watch github")
    precondition(Completion(insert: "/project create <slug> [name]", display: "", desc: "").insertion == "/project create")
    func item(_ value: String) -> Completion { Completion(insert: value, display: value, desc: "") }
    let catalogue = [item("/clear"), item("/topics"), item("/inbox"), item("/status"), item("/sync"), item("/snooze")]
    let suggestions = CompletionList.commands(catalogue, prefix: prefix("/"), recent: ["/clear", "/status"])
    let quickCommands = ["/inbox", "/updates", "/brief", "/ask", "/search", "/draft", "/help"]
    precondition(suggestions.map(\.insertion) == quickCommands)
    for draft in ["/ ", "／", " ／  "] {
        let slash = prefix(draft)
        precondition(!slash.hasArguments && slash.query == "/")
        precondition(CompletionList.commands(catalogue, prefix: slash, recent: []).map(\.insertion) == quickCommands)
    }
    let mixed = prefix("  ／up").insertion(of: item("/updates"))
    precondition(mixed.range.location == 2 && mixed.range.length == 3 && mixed.text == "/updates")
    let indented = prefix("  /cl").insertion(of: item("/clear"))
    precondition(indented.range.location == 5 && indented.range.length == 0 && indented.text == "ear")
    let fallback = ComposerApp.accessMenu(for: .accessibility, target: nil)
    let copyItems = fallback.items.last?.submenu?.items ?? []
    precondition(copyItems.map { ($0.representedObject as? String)?.trimmingCharacters(in: .whitespaces) } == quickCommands)
    precondition(CompletionList.commands([], prefix: prefix("/"), recent: []).map(\.insertion) == quickCommands)
    let brief = CompletionList.commands([], prefix: prefix("/br"), recent: [])
    precondition(brief.map(\.insertion) == ["/brief"] && brief.first?.draftText == "/brief")
    precondition(CompletionList.commands([], prefix: prefix("/cl"), recent: []).first?.insertion == "/clear")
    precondition(CompletionList.commands(catalogue, prefix: prefix("/c"), recent: ["/sync"]).map(\.insertion) == ["/clear"])
    precondition(CompletionList.commands([item("/topics"), item("/topic <id>")], prefix: prefix("/topic"), recent: [])
                 .map(\.insertion) == ["/topic", "/topics"])
    precondition(CompletionList.commands(catalogue, prefix: prefix("/s"), recent: []).map(\.insertion).prefix(4)
                 == ["/search", "/status", "/sync", "/snooze"])
    precondition(CompletionList.commands(catalogue, prefix: prefix("/zz"), recent: []).isEmpty)
    precondition(CompletionList.arguments([item("/project"), item("/project open hypit"), item("/project open demo")],
                                           prefix: prefix("/project open h")).map(\.insertion) == ["/project open hypit"])
    let child = try! JSONDecoder().decode(Completion.self, from: Data(#"{"insert":"/open signal","display":"/open signal","desc":"原文","submenu":true,"latency":"beeper"}"#.utf8))
    precondition(child.opensSubmenu && child.latency == "beeper")
    precondition(item("/project").opensSubmenu && item("/project open <slug>").opensSubmenu)
    precondition(!item("/project open hypit").opensSubmenu && !item("/project list").opensSubmenu)
    precondition(CompletionList.arguments([item("/updates discord"), item("/updates github")],
                                          prefix: prefix("/updates d")).map(\.insertion) == ["/updates discord"])
    precondition(CompletionList.arguments([item("/topic 10"), item("/topic 1")],
                                          prefix: prefix("/topic 1")).map(\.insertion) == ["/topic 1", "/topic 10"])
    let append = sample!.insertion(of: item("/repos"))
    precondition(append.range.location == 3 && append.range.length == 0 && append.text == "pos")
    let replace = sample!.insertion(of: item("/sources"))
    precondition(replace.range.location == 0 && replace.range.length == 3 && replace.text == "/sources")
    let plain = prefix("/in").insertion(of: item("/inbox"))
    precondition(plain.text == "box" && plain.replacement == "/inbox")
    let inbox = item("/inbox")
    for draft in ["/", "/in", "／inbox"] {
        precondition(TabCompletionAction(prefix: prefix(draft), choice: inbox, canLookup: false, dismissed: false) == .insert(inbox))
    }
    precondition(TabCompletionAction(prefix: prefix("/inbox"), choice: inbox, canLookup: false, dismissed: false) == .passThrough)
    precondition(TabCompletionAction(prefix: prefix("/"), choice: inbox, canLookup: false, dismissed: true) == .passThrough)
    let platformPrefix = prefix("/updates d")
    let discord = item("/updates discord")
    precondition(TabCompletionAction(prefix: platformPrefix, choice: nil, canLookup: true, dismissed: false) == .lookup)
    precondition(TabCompletionAction(prefix: platformPrefix, choice: discord, canLookup: false, dismissed: false) == .insert(discord))
    precondition(TabCompletionAction(prefix: platformPrefix, choice: nil, canLookup: true, dismissed: true) == .passThrough)
    let nested = prefix("/open").insertion(of: child)
    precondition(nested.text == " signal " && nested.replacement == "/open signal ")
    let required = prefix("/as").insertion(of: Completion(insert: "/ask", display: "/ask <问题>", desc: ""))
    precondition(required.text == "k " && required.replacement == "/ask ")
    var cache = CompletionCache()
    let key = CompletionCache.Key(roomID: "room-one", query: "/updates ")
    cache.put(catalogue, for: key, now: 0)
    precondition(cache.items(for: key, now: 9)?.count == catalogue.count)
    precondition(cache.items(for: key, now: 10) == nil)
    precondition(cache.items(for: .init(roomID: "room-two", query: "/updates "), now: 1) == nil)
    cache.put([], for: key, now: 10, lifetime: 1)
    precondition(cache.items(for: key, now: 10.5)?.isEmpty == true)
    precondition(cache.items(for: key, now: 11) == nil)
    let visible = CGRect(x: 100, y: 100, width: 500, height: 440)
    let screen = CGRect(x: 0, y: 0, width: 1200, height: 800)
    precondition(screen.contains(ProjectToolbar.placement(window: screen, visible: screen)!))
    precondition(ProjectToolbar.placement(window: visible, visible: screen) == nil)
    precondition(ProjectToolbar.placement(window: screen.offsetBy(dx: 250, dy: 0), visible: screen) == nil)
    precondition(ProjectToolbar.placement(window: screen.offsetBy(dx: -120, dy: 0), visible: screen)?.maxX == 988)
    let lowComposer = CGRect(x: 190, y: 145, width: 300, height: 34)
    let above = SuggestionPlacement(anchor: lowComposer, visible: visible, itemCount: 33)!
    precondition(above.rows == 7 && above.frame.minY == lowComposer.maxY + 4 && visible.contains(above.frame))
    precondition(above.frame.height == 7 * SuggestionPlacement.rowHeight + 2 * SuggestionPlacement.padding)
    let highComposer = CGRect(x: 460, y: 475, width: 100, height: 40)
    let below = SuggestionPlacement(anchor: highComposer, visible: visible, itemCount: 33)!
    precondition(below.rows == 7 && below.frame.maxY == highComposer.minY - 4 && visible.contains(below.frame))
    let tallComposer = CGRect(x: 180, y: 126, width: 300, height: 400)
    precondition(SuggestionPlacement(anchor: tallComposer, visible: visible, itemCount: 33) == nil)
    let row = SuggestionRow(frame: CGRect(x: 0, y: 0, width: 390, height: SuggestionPlacement.rowHeight),
                            entry: inbox, commandWidth: 110) {}
    let keycap = row.subviews.compactMap { $0 as? NSTextField }.first { $0.stringValue == "Tab" }!
    precondition(keycap.isHidden)
    row.highlight(true, showsTab: true)
    precondition(!keycap.isHidden)
    row.highlight(false, showsTab: false)
    precondition(keycap.isHidden)
    precondition(localAPIURL("http://127.0.0.1:8765") != nil && localAPIURL("http://example.com") == nil)
    let api = LocalAPI(base: localAPIURL("http://127.0.0.1:9876")!)
    precondition(api.botCreatorURL(project: "agent-reach")?.absoluteString == "http://127.0.0.1:9876/bot-creator?embedded=1&project=agent-reach")
    precondition(api.botCreatorURL(project: nil)?.absoluteString == "http://127.0.0.1:9876/bot-creator?embedded=1")
    precondition(BotCreatorView.canCopy(URL(string: "https://github.com/owner/project")!))
    precondition(BotCreatorView.canCopy(URL(string: "http://127.0.0.1:23373/oauth/authorize?state=abc")!))
    precondition(!BotCreatorView.canCopy(URL(string: "http://127.0.0.1:8765/api/projects")!))
    precondition(!BotCreatorView.canCopy(URL(string: "https://u:p@github.com/owner/project")!))
    print("Composer polling, command catalogue, argument cache, draft insertion, submenus, and panel placement tests passed.")
}

var rawURL = "http://127.0.0.1:8765"
var requestAccess = false
var checkAccess = false
var arguments = Array(CommandLine.arguments.dropFirst())
while !arguments.isEmpty {
    switch arguments.removeFirst() {
    case "--api-url":
        guard !arguments.isEmpty else { fputs("--api-url requires a loopback HTTP URL.\n", stderr); exit(2) }
        rawURL = arguments.removeFirst()
    case "--request-access":
        requestAccess = true
    case "--check":
        checkAccess = true
    case "--self-test":
        selfTest()
        exit(0)
    default:
        fputs("Usage: CRMbot Composer [--api-url URL] [--request-access] [--check] [--self-test]\n", stderr)
        exit(2)
    }
}
guard let apiURL = localAPIURL(rawURL) else {
    fputs("CRMbot Composer requires a loopback HTTP API URL.\n", stderr)
    exit(2)
}
if checkAccess {
    print("accessibility=\(AXIsProcessTrusted())")
    print("keyboard_listen=\(CGPreflightListenEventAccess())")
    print("keyboard_post=\(CGPreflightPostEventAccess())")
    print("keyboard_tap=\(canCreateKeyboardTap())")
    exit(0)
}
let application = NSApplication.shared
application.setActivationPolicy(.accessory)
private let delegate = ComposerApp(apiURL: apiURL, requestAccess: requestAccess)
application.delegate = delegate
application.run()
