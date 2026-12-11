import AppKit
import ApplicationServices
import WebKit

enum ReplyAction: String {
    case update, draft
}

struct ReplyActionState: Decodable {
    let can_update: Bool
    let chat_id: String?
    let ok: Bool?
    let status: String?
}

struct ReplyActionRoom {
    let chatID: String
    let isCurrent: () -> Bool
}

struct ReplyActionReference: Equatable {
    let token: String
    let view: String
    let url: URL

    init?(url: URL, base: URL) {
        guard let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              let origin = Self.origin(of: url), origin == Self.origin(of: base),
              parts.fragment == nil else { return nil }
        let path = parts.percentEncodedPath.split(separator: "/", omittingEmptySubsequences: false)
        guard path.count == 3, path[0].isEmpty, path[1] == "message-actions",
              path[2].range(of: #"^[A-Za-z0-9_-]{24}$"#, options: .regularExpression) != nil else { return nil }
        let query = parts.queryItems ?? []
        guard query.count <= 2, Set(query.map(\.name)).count == query.count,
              query.allSatisfy({ $0.name == "view" || $0.name == "embedded" && $0.value == "1" }) else { return nil }
        let view = query.first(where: { $0.name == "view" })?.value ?? "brief"
        guard view.range(of: #"^[a-z0-9][a-z0-9-]{0,31}$"#, options: .regularExpression) != nil else { return nil }
        self.token = String(path[2])
        self.view = view
        self.url = url
    }

    static func origin(of url: URL) -> String? {
        guard var parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              parts.scheme == "http", let host = parts.host?.lowercased(),
              ["localhost", "127.0.0.1", "[::1]", "::1"].contains(host),
              parts.user == nil, parts.password == nil else { return nil }
        parts.host = host
        parts.path = ""
        parts.query = nil
        parts.fragment = nil
        return parts.string
    }

    var embeddedURL: URL? {
        var components = URLComponents(url: url, resolvingAgainstBaseURL: false)
        components?.queryItems = [URLQueryItem(name: "view", value: view), URLQueryItem(name: "embedded", value: "1")]
        return components?.url
    }

    static func marker(_ text: String, base: URL) -> ReplyActionReference? {
        let label = "回复操作"
        guard let start = text.range(of: label, options: .literal) else { return nil }
        // Beeper's accessibility renderer groups selectors with the separator.
        // Read scalars directly so character boundaries do not affect the token.
        let encoding = text[start.lowerBound...].unicodeScalars.dropFirst(label.unicodeScalars.count)
        let marker = Array(encoding.prefix(50).map(\.value))
        guard marker.count == 50, marker.first == 0x2063, marker.last == 0x2063 else { return nil }
        let digits = marker.dropFirst().dropLast()
        guard digits.allSatisfy({ (0xFE00...0xFE0F).contains($0) }) else { return nil }
        var bytes: [UInt8] = []
        for index in stride(from: digits.startIndex, to: digits.endIndex, by: 2) {
            bytes.append(UInt8((digits[index] - 0xFE00) * 16 + digits[index + 1] - 0xFE00))
        }
        guard let token = String(bytes: bytes, encoding: .ascii) else { return nil }
        var parts = URLComponents(url: base.appendingPathComponent("message-actions").appendingPathComponent(token),
                                  resolvingAgainstBaseURL: false)
        parts?.queryItems = [URLQueryItem(name: "view", value: "original")]
        guard let candidate = parts?.url else { return nil }
        return ReplyActionReference(url: candidate, base: base)
    }
}

private struct ReplyActionAnchor {
    let reference: ReplyActionReference
    let link: AXUIElement
    let linkFrame: CGRect
    let bubble: CGRect
    let occupied: [CGRect]
    let viewport: CGRect

    static func reference(at link: AXUIElement, base: URL) -> ReplyActionReference? {
        if AX.string(link, kAXRoleAttribute) == kAXStaticTextRole {
            let text = AX.string(link, kAXValueAttribute) ?? AX.string(link, kAXTitleAttribute) ?? ""
            return ReplyActionReference.marker(text, base: base)
        }
        guard let raw = AX.get(link, kAXURLAttribute),
              let url = raw as? URL ?? (raw as? String).flatMap(URL.init(string:)) else { return nil }
        // An AppKit strip belongs to the designated footer link. A local link in a paragraph stays a regular link.
        if let label = AX.string(link, kAXDescriptionAttribute) ?? AX.string(link, kAXTitleAttribute),
           !label.isEmpty, !label.contains("打开消息操作") { return nil }
        return ReplyActionReference(url: url, base: base)
    }

    static func placement(link: CGRect, bubble: CGRect, occupied: [CGRect], visible: CGRect) -> CGRect? {
        let size = ReplyActionPanel.size
        let y = link.midY - size.height / 2
        let adjacent = [
            CGRect(origin: CGPoint(x: bubble.minX - size.width - 7, y: y), size: size),
            CGRect(origin: CGPoint(x: bubble.maxX + 7, y: y), size: size)
        ]
        if let position = adjacent.first(where: { visible.contains($0) }) { return position }
        let footer = CGRect(origin: CGPoint(x: bubble.maxX - size.width - 6, y: y), size: size)
        guard visible.contains(footer), bubble.contains(footer), footer.minX >= link.maxX + 6,
              !occupied.contains(where: { footer.intersects($0.insetBy(dx: -3, dy: 0)) }) else { return nil }
        return footer
    }
}

private final class ReplyActionScanner {
    private let base: URL
    private var cachedViewport: (window: AXUIElement, element: AXUIElement)?
    private var cachedRoom: (window: AXUIElement, room: ReplyActionRoom)?

    init(base: URL) { self.base = base }

    func room(window: AXUIElement, viewport: CGRect, resolve: (CGRect) -> ReplyActionRoom?) -> ReplyActionRoom? {
        if let cachedRoom, CFEqual(cachedRoom.window, window), cachedRoom.room.isCurrent() { return cachedRoom.room }
        let room = resolve(viewport)
        cachedRoom = room.map { (window, $0) }
        return room
    }

    func visibleAnchors(window: AXUIElement, windowFrame: CGRect) -> [ReplyActionAnchor] {
        guard let scrollArea = findViewport(window: window),
              let clipped = AX.frame(scrollArea)?.intersection(windowFrame),
              !clipped.isNull, clipped.height > 70 else { return [] }
        let viewport = clipped.insetBy(dx: 4, dy: 8)
        var rows = AX.children(scrollArea)
        var work = 0
        var anchors: [ReplyActionAnchor] = []
        while let row = rows.popLast(), work < 460, anchors.count < 8 {
            work += 1
            if let frame = AX.frame(row), !frame.intersects(viewport) { continue }
            if hasClass(row, "message-contents"), let bubble = AX.frame(row) {
                if let found = anchor(in: row, bubble: bubble, viewport: viewport, work: &work) {
                    anchors.append(found)
                }
            } else {
                rows.append(contentsOf: AX.children(row))
            }
        }
        return anchors.sorted { $0.linkFrame.midY > $1.linkFrame.midY }
    }

    private func findViewport(window: AXUIElement) -> AXUIElement? {
        if let cached = cachedViewport, CFEqual(cached.window, window),
           hasClass(cached.element, "messages-list-scrolling-container"), !AX.children(cached.element).isEmpty {
            return cached.element
        }
        var nodes = [window]
        var index = 0
        while index < nodes.count, index < 220 {
            let node = nodes[index]
            index += 1
            if hasClass(node, "messages-list-scrolling-container") {
                cachedViewport = (window, node)
                return node
            }
            nodes.append(contentsOf: AX.children(node))
        }
        cachedViewport = nil
        return nil
    }

    private func anchor(in root: AXUIElement, bubble: CGRect, viewport: CGRect, work: inout Int) -> ReplyActionAnchor? {
        var nodes = AX.children(root)
        var candidate: (ReplyActionReference, AXUIElement, CGRect)?
        var occupied: [CGRect] = []
        while let node = nodes.popLast(), work < 460 {
            work += 1
            let role = AX.string(node, kAXRoleAttribute)
            if role == "AXLink" || role == kAXStaticTextRole || role == kAXButtonRole {
                guard let frame = AX.frame(node), frame.intersects(viewport) else { continue }
                occupied.append(frame)
                if candidate == nil, viewport.contains(frame),
                   let reference = ReplyActionAnchor.reference(at: node, base: base) {
                    candidate = (reference, node, frame)
                }
            } else {
                nodes.append(contentsOf: AX.children(node))
            }
        }
        guard let (reference, link, bounds) = candidate else { return nil }
        return ReplyActionAnchor(reference: reference, link: link, linkFrame: bounds,
                                 bubble: bubble, occupied: occupied, viewport: viewport)
    }

    private func hasClass(_ element: AXUIElement, _ name: String) -> Bool {
        (AX.get(element, "AXDOMClassList") as? [String])?.contains(name) == true
    }
}

private final class ReplyContextView: NSViewController, WKNavigationDelegate {
    private let reference: ReplyActionReference
    private var approvedSource: URL?
    private let notice = NSTextField(labelWithString: "已复制原文链接")
    private let copyFeedback = NSVisualEffectView()
    private var noticeVersion = 0

    init(reference: ReplyActionReference) {
        self.reference = reference
        super.init(nibName: nil, bundle: nil)
        preferredContentSize = CGSize(width: 550, height: 395)
    }

    required init?(coder: NSCoder) { nil }

    override func loadView() {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.defaultWebpagePreferences.allowsContentJavaScript = false
        let web = WKWebView(frame: .zero, configuration: configuration)
        web.navigationDelegate = self
        web.allowsLinkPreview = false
        let container = NSView()
        web.translatesAutoresizingMaskIntoConstraints = false
        container.addSubview(web)
        copyFeedback.material = .popover
        copyFeedback.blendingMode = .withinWindow
        copyFeedback.wantsLayer = true
        copyFeedback.layer?.cornerRadius = 6
        copyFeedback.layer?.masksToBounds = true
        copyFeedback.translatesAutoresizingMaskIntoConstraints = false
        notice.translatesAutoresizingMaskIntoConstraints = false
        notice.font = .systemFont(ofSize: 12, weight: .medium)
        notice.textColor = .secondaryLabelColor
        notice.alignment = .center
        let copySymbol = NSImageView()
        copySymbol.image = replySymbol("checkmark")
        copySymbol.contentTintColor = .secondaryLabelColor
        let copyConfirmation = NSStackView(views: [copySymbol, notice])
        copyConfirmation.alignment = .centerY
        copyConfirmation.spacing = 5
        copyConfirmation.translatesAutoresizingMaskIntoConstraints = false
        copyFeedback.addSubview(copyConfirmation)
        container.addSubview(copyFeedback)
        NSLayoutConstraint.activate([
            web.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            web.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            web.topAnchor.constraint(equalTo: container.topAnchor),
            web.bottomAnchor.constraint(equalTo: container.bottomAnchor),
            copyFeedback.trailingAnchor.constraint(equalTo: container.trailingAnchor, constant: -11),
            copyFeedback.bottomAnchor.constraint(equalTo: container.bottomAnchor, constant: -11),
            copyFeedback.widthAnchor.constraint(equalToConstant: 132),
            copyFeedback.heightAnchor.constraint(equalToConstant: 26),
            copyConfirmation.centerXAnchor.constraint(equalTo: copyFeedback.centerXAnchor),
            copyConfirmation.centerYAnchor.constraint(equalTo: copyFeedback.centerYAnchor)
        ])
        copyFeedback.isHidden = true
        view = container
        if let url = reference.embeddedURL { web.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData)) }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { decisionHandler(.cancel); return }
        if ReplyActionReference(url: url, base: reference.url)?.token == reference.token,
           URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems?.contains(
            URLQueryItem(name: "embedded", value: "1")
           ) == true {
            decisionHandler(.allow)
            return
        }
        if approvedSource == url, action.request.httpMethod == "POST" {
            approvedSource = nil
            decisionHandler(.allow)
            return
        }
        decisionHandler(.cancel)
        guard action.navigationType == .linkActivated, action.sourceFrame.isMainFrame,
              let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              let scheme = parts.scheme?.lowercased() else { return }
        if let origin = ReplyActionReference.origin(of: url), origin == ReplyActionReference.origin(of: reference.url),
           parts.query == nil, parts.fragment == nil,
           parts.path.range(of: #"^/open/source/[a-z0-9][a-z0-9_-]{0,62}/[1-9][0-9]{0,18}$"#, options: .regularExpression) != nil {
            approvedSource = url
            var request = URLRequest(url: url)
            request.httpMethod = "POST"
            request.setValue(origin, forHTTPHeaderField: "Origin")
            webView.load(request)
        } else if scheme == "beeper" {
            NSWorkspace.shared.open(url)
        } else if ["http", "https"].contains(scheme), let host = parts.host?.lowercased(),
                  host.contains("."), parts.user == nil, parts.password == nil,
                  ReplyActionReference.origin(of: url) == nil,
                  !["127.", "0."].contains(where: { host.hasPrefix($0) }),
                  !["wechat.com", "weixin.qq.com"].contains(where: { host == $0 || host.hasSuffix("." + $0) }) {
            copySource(url)
        }
    }

    private func copySource(_ url: URL) {
        let clipboard = NSPasteboard.general
        clipboard.clearContents()
        guard clipboard.setString(url.absoluteString, forType: .string) else { return }
        copyFeedback.isHidden = false
        noticeVersion += 1
        let version = noticeVersion
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.3) { [weak self] in
            if self?.noticeVersion == version { self?.copyFeedback.isHidden = true }
        }
    }
}

private func replySymbol(_ name: String) -> NSImage? {
    var configuration = NSImage.SymbolConfiguration(pointSize: 11, weight: .medium)
    if #available(macOS 13.0, *) {
        configuration = configuration.applying(.preferringMonochrome())
    }
    let image = NSImage(systemSymbolName: name, accessibilityDescription: nil)?
        .withSymbolConfiguration(configuration)
    image?.isTemplate = true
    return image
}

private final class ReplyActionPanel: NSPanel {
    static let size = CGSize(width: 164, height: 29)

    var onDetails: ((NSButton) -> Void)?
    var onAction: ((ReplyAction) -> Void)?
    private let detailsButton = ToolbarButton(frame: .zero)
    private let updateButton = ToolbarButton(frame: .zero)
    private let draftButton = ToolbarButton(frame: .zero)
    private let notice = NSTextField(labelWithString: "")
    private let noticeSymbol = NSImageView()
    private let activity = NSProgressIndicator()

    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }

    init() {
        let frame = CGRect(origin: .zero, size: Self.size)
        super.init(contentRect: frame, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        title = "CRMbot 回复操作"
        level = .floating
        collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary, .ignoresCycle]
        backgroundColor = .clear
        isOpaque = false
        hasShadow = true
        hidesOnDeactivate = false
        isReleasedWhenClosed = false

        let background = NSVisualEffectView(frame: frame)
        background.material = .popover
        background.blendingMode = .withinWindow
        background.state = .active
        background.wantsLayer = true
        background.layer?.cornerRadius = 10
        background.layer?.masksToBounds = true
        background.layer?.borderWidth = 0.5
        background.layer?.borderColor = NSColor.separatorColor.cgColor
        contentView = background

        let controls: [(ToolbarButton, String, String, String, Selector)] = [
            (detailsButton, "详情", "text.magnifyingglass", "查看相关报告和来源", #selector(openDetails)),
            (updateButton, "更新", "arrow.clockwise", "更新这条回复", #selector(updateReply)),
            (draftButton, "追问", "bubble.left", "将追问写入输入框", #selector(draftReply))
        ]
        for (index, (button, label, icon, help, action)) in controls.enumerated() {
            button.title = label
            button.toolTip = help
            button.setAccessibilityLabel(help)
            button.font = .systemFont(ofSize: 11, weight: .medium)
            button.image = replySymbol(icon)
            button.imagePosition = .imageLeading
            button.imageHugsTitle = true
            button.frame = CGRect(x: 3 + 53 * index, y: 2, width: 52, height: 25)
            button.target = self
            button.action = action
            background.addSubview(button)
        }
        let statusIconFrame = CGRect(x: 7, y: 7, width: 15, height: 15)
        noticeSymbol.frame = statusIconFrame
        noticeSymbol.imageScaling = .scaleProportionallyDown
        background.addSubview(noticeSymbol)
        activity.frame = statusIconFrame
        activity.style = .spinning
        activity.controlSize = .small
        activity.isHidden = true
        background.addSubview(activity)
        notice.frame = CGRect(x: 28, y: 6, width: Self.size.width - 35, height: 17)
        notice.font = .systemFont(ofSize: 11)
        notice.lineBreakMode = .byTruncatingTail
        notice.isHidden = true
        background.addSubview(notice)
        setControls(ready: false)
    }

    func setControls(ready: Bool, canUpdate: Bool = false, detailsOpen: Bool = false,
                     notice message: String? = nil, failure: Bool = false, busy: Bool = false) {
        detailsButton.isHidden = message != nil
        updateButton.isHidden = message != nil
        draftButton.isHidden = message != nil
        detailsButton.expanded = detailsOpen
        updateButton.isEnabled = ready && canUpdate
        draftButton.isEnabled = ready
        updateButton.toolTip = canUpdate ? "更新这条回复" : nil
        notice.isHidden = message == nil
        notice.stringValue = message ?? ""
        notice.toolTip = message
        notice.textColor = failure ? .systemRed : .secondaryLabelColor
        let showActivity = message != nil && busy && MacMotion.enabled
        if showActivity == activity.isHidden {
            activity.isHidden = !showActivity
            if showActivity { activity.startAnimation(nil) } else { activity.stopAnimation(nil) }
        }
        noticeSymbol.isHidden = message == nil || showActivity
        if !noticeSymbol.isHidden {
            noticeSymbol.image = replySymbol(busy ? "ellipsis" : (failure ? "exclamationmark" : "checkmark"))
            noticeSymbol.contentTintColor = notice.textColor
        }
    }

    func show(at position: CGRect) {
        if frame != position { setFrame(position, display: true) }
        if !isVisible { orderFrontRegardless() }
        let point = convertPoint(fromScreen: NSEvent.mouseLocation)
        detailsButton.updatePointer(at: point)
        updateButton.updatePointer(at: point)
        draftButton.updatePointer(at: point)
    }

    @objc private func openDetails() { onDetails?(detailsButton) }
    @objc private func updateReply() { onAction?(.update) }
    @objc private func draftReply() { onAction?(.draft) }
}

final class BeeperReplyActions {
    var read: ((ReplyActionReference, @escaping (ReplyActionState?) -> Void) -> Void)?
    var perform: ((ReplyActionReference, ReplyAction, @escaping (Bool, String, Bool?) -> Void) -> Void)?

    private let base: URL
    private let queue = DispatchQueue(label: "com.crm.bot.reply-actions", qos: .userInitiated)
    private let scanner: ReplyActionScanner
    private let panel = ReplyActionPanel()
    private let context = NSPopover()
    private var window: AXUIElement?
    private var generation = 0
    private var scanning = false
    private var scanAfter: TimeInterval = 0
    private var active: ReplyActionAnchor?
    private var activeRoom: ReplyActionRoom?
    private var state: ReplyActionState?
    private var metadataAfter: TimeInterval = 0
    private var verified: Bool?
    private var operation: UUID?
    private var notice: (text: String, failure: Bool, expiry: TimeInterval)?
    var contextIsVisible: Bool { context.isShown }

    init(base: URL) {
        self.base = base
        self.scanner = ReplyActionScanner(base: base)
        context.behavior = .transient
        context.animates = MacMotion.enabled
        panel.onDetails = { [weak self] in self?.openDetails($0) }
        panel.onAction = { [weak self] in self?.run($0) }
    }

    func track(window: AXUIElement, frame: CGRect, avoiding obstruction: CGRect?, now: TimeInterval,
               resolveRoom: @escaping (CGRect) -> ReplyActionRoom?) {
        if self.window.map({ CFEqual($0, window) }) != true {
            hide()
            self.window = window
        }
        if let obstruction, panel.frame.intersects(obstruction) {
            panel.orderOut(nil)
        }
        guard !scanning, now >= scanAfter else { return }
        scanAfter = now + 0.35
        scanning = true
        let expected = generation
        queue.async { [weak self] in
            guard let self else { return }
            let anchors = self.scanner.visibleAnchors(window: window, windowFrame: frame)
            let room = anchors.first.flatMap { self.scanner.room(window: window, viewport: $0.viewport, resolve: resolveRoom) }
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.scanning = false
                guard self.generation == expected else { return }
                guard let room else { self.stopPresenting(); return }
                self.present(anchors, room: room, avoiding: obstruction)
            }
        }
    }

    func hide() {
        guard window != nil else { return }
        window = nil
        generation += 1
        scanAfter = 0
        stopPresenting()
    }

    private func stopPresenting() {
        context.close()
        panel.orderOut(nil)
        active = nil
        activeRoom = nil
        state = nil
        metadataAfter = 0
        verified = nil
        operation = nil
        notice = nil
    }

    private func present(_ anchors: [ReplyActionAnchor], room: ReplyActionRoom, avoiding obstruction: CGRect?) {
        guard let primary = NSScreen.screens.first else { stopPresenting(); return }
        let top = primary.frame.maxY
        func appKitFrame(_ rect: CGRect) -> CGRect {
            CGRect(x: rect.minX, y: top - rect.maxY, width: rect.width, height: rect.height)
        }
        let pointer = NSEvent.mouseLocation
        let axPointer = CGPoint(x: pointer.x, y: top - pointer.y)
        let positions: [(ReplyActionAnchor, CGRect)] = anchors.compactMap { anchor in
            let linkCenter = CGPoint(x: anchor.linkFrame.midX, y: top - anchor.linkFrame.midY)
            guard let screen = NSScreen.screens.first(where: { $0.frame.contains(linkCenter) }),
                  let position = ReplyActionAnchor.placement(
                    link: anchor.linkFrame, bubble: anchor.bubble, occupied: anchor.occupied,
                    visible: anchor.viewport.intersection(appKitFrame(screen.visibleFrame))
                  ) else { return nil }
            let frame = appKitFrame(position)
            if let obstruction, obstruction.intersects(frame) { return nil }
            return (anchor, frame)
        }
        let retained = positions.first {
            $0.0.reference == active?.reference && (context.isShown || $0.1.insetBy(dx: -9, dy: -4).contains(pointer))
        }
        let hovered = positions.first { $0.0.bubble.contains(axPointer) }
        guard let (anchor, position) = retained ?? hovered ?? positions.first else { stopPresenting(); return }
        let changed = active?.reference != anchor.reference || activeRoom?.chatID != room.chatID
        active = anchor
        activeRoom = room
        if changed {
            context.close()
            verified = nil
            state = nil
            metadataAfter = 0
            operation = nil
            notice = nil
        }
        let now = ProcessInfo.processInfo.systemUptime
        if state == nil, now >= metadataAfter {
            metadataAfter = now + 3
            read?(anchor.reference) { [weak self] result in
                guard let self, self.active?.reference == anchor.reference, self.activeRoom?.chatID == room.chatID,
                      result?.chat_id == room.chatID else { return }
                self.state = result
                self.verified = result?.can_update
                self.renderControls()
                if self.currentReference() != nil { self.panel.show(at: position) }
            }
        }
        guard state != nil else { panel.orderOut(nil); return }
        renderControls()
        panel.show(at: position)
    }

    private func renderControls() {
        if let notice, ProcessInfo.processInfo.systemUptime >= notice.expiry { self.notice = nil }
        panel.setControls(ready: verified != nil && operation == nil, canUpdate: verified == true,
                          detailsOpen: context.isShown, notice: notice?.text, failure: notice?.failure == true,
                          busy: operation != nil)
    }

    private func currentReference() -> ReplyActionReference? {
        guard let window, let active, let activeRoom, state?.chat_id == activeRoom.chatID,
              let running = NSWorkspace.shared.frontmostApplication,
              running.bundleIdentifier == "com.automattic.beeper.desktop",
              let focused = focusedWindow(pid: running.processIdentifier),
              CFEqual(focused, window), let currentFrame = AX.frame(active.link),
              active.viewport.contains(currentFrame),
              abs(currentFrame.midX - active.linkFrame.midX) <= 4,
              abs(currentFrame.midY - active.linkFrame.midY) <= 4,
              let reference = ReplyActionAnchor.reference(at: active.link, base: base),
              reference == active.reference, activeRoom.isCurrent() else { return nil }
        return reference
    }

    private func focusedWindow(pid: pid_t) -> AXUIElement? {
        let app = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(app, 0.12)
        return AX.element(app, kAXFocusedWindowAttribute)
    }

    private func openDetails(_ button: NSButton) {
        if context.isShown {
            context.performClose(nil)
            renderControls()
            return
        }
        guard let reference = currentReference() else { stopPresenting(); return }
        let controller = ReplyContextView(reference: reference)
        context.contentViewController = controller
        context.contentSize = controller.preferredContentSize
        context.show(relativeTo: button.bounds, of: button, preferredEdge: .maxY)
        renderControls()
    }

    private func run(_ action: ReplyAction) {
        guard let reference = currentReference() else { stopPresenting(); return }
        guard verified != nil, action != .update || verified == true, operation == nil, let perform else { return }
        let operation = UUID()
        self.operation = operation
        notice = (action == .update ? "正在更新回复…" : "正在填写追问…", false, .infinity)
        renderControls()
        perform(reference, action) { [weak self] ok, status, canUpdate in
            guard let self, self.active?.reference == reference, self.operation == operation else { return }
            self.operation = nil
            if let canUpdate { self.verified = canUpdate }
            self.notice = (status, !ok, ProcessInfo.processInfo.systemUptime + (ok ? 2 : 4))
            self.renderControls()
        }
    }

    static func selfTest() {
        let base = URL(string: "http://127.0.0.1:8765")!
        let token = "ABCDEFGHIJKLMNOPQRSTUV-1"
        let link = "\(base)/message-actions/\(token)"
        precondition(ReplyActionReference(url: URL(string: link)!, base: base)?.token == token)
        precondition(ReplyActionReference(url: URL(string: link + "?view=topic-1")!, base: base)?.view == "topic-1")
        precondition(ReplyActionReference(url: URL(string: link + "?view=x&view=github")!, base: base) == nil)
        precondition(ReplyActionReference(url: URL(string: "https://127.0.0.1:8765/message-actions/\(token)")!, base: base) == nil)
        precondition(ReplyActionReference(url: URL(string: "http://127.0.0.1:9999/message-actions/\(token)")!, base: base) == nil)
        precondition(ReplyActionReference(url: URL(string: link + "/update")!, base: base) == nil)
        let emoji = token.utf8.flatMap { byte in [UInt32(byte >> 4), UInt32(byte & 0x0F)] }
            .compactMap { Unicode.Scalar(0xFE00 + $0) }
        let encoded = "回复操作\u{2063}" + String(String.UnicodeScalarView(emoji)) + "\u{2063}"
        precondition(ReplyActionReference.marker(encoded, base: base)?.token == token)
        precondition(ReplyActionReference.marker(encoded + "content", base: base)?.view == "original")
        precondition(ReplyActionReference.marker("回复操作", base: base) == nil)
        let bubble = CGRect(x: 315, y: 100, width: 535, height: 300)
        let actionLink = CGRect(x: 330, y: 371, width: 86, height: 16)
        let wide = CGRect(x: 0, y: 0, width: 870, height: 600)
        let narrow = CGRect(x: 310, y: 0, width: 560, height: 600)
        let left = ReplyActionAnchor.placement(link: actionLink, bubble: bubble, occupied: [actionLink], visible: wide)
        precondition(left != nil && left!.maxX < bubble.minX && left!.midY == actionLink.midY)
        let footer = ReplyActionAnchor.placement(link: actionLink, bubble: bubble, occupied: [actionLink], visible: narrow)
        precondition(footer != nil && bubble.contains(footer!))
        precondition(ReplyActionAnchor.placement(link: actionLink, bubble: bubble, occupied: [footer!], visible: narrow) == nil)
    }
}
