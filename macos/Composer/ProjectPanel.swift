import AppKit
import Foundation
import QuartzCore

struct ProjectPanelProject: Decodable, Equatable {
    let slug: String
    let name: String
    let icon: String
    let chatID: String

    enum CodingKeys: String, CodingKey {
        case slug, name, icon
        case chatID = "demo_chat_id"
    }

    var label: String {
        let displayIcon = icon.filter { $0.unicodeScalars.first?.value != 0x1F916 }
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return displayIcon.isEmpty ? name : "\(displayIcon) \(name)"
    }
}

struct ProjectPanelActivity: Decodable, Equatable {
    let id: Int
    let platform: String
    let title: String
    let subtitle: String?
    let state: String?
    let canOpen: Bool?

    enum CodingKeys: String, CodingKey {
        case id, platform, title, subtitle, state
        case canOpen = "can_open"
    }
}

struct ProjectPanelSource: Decodable, Equatable {
    let id: Int
    let displayName: String
    let platform: String
    let url: String?
    let enabled: Bool

    enum CodingKeys: String, CodingKey {
        case id, platform, url, enabled
        case displayName = "display_name"
    }
}

struct ProjectPanelLink: Decodable, Equatable {
    let id: Int
    let label: String
    let platform: String
    let url: String
    let monitoring: Bool
}

struct ProjectPanelPlatformAccess: Decodable, Equatable {
    struct Channel: Decodable, Equatable {
        let name: String
        let server: String?
        let status: String
    }

    let platform: String
    let status: String
    let channels: [Channel]
}

struct ProjectPanelDetail: Decodable, Equatable {
    let slug: String
    let name: String
    let platforms: [String]
    let sources: [ProjectPanelSource]
    let links: [ProjectPanelLink]
    let activity: [ProjectPanelActivity]
    let platformAccess: [ProjectPanelPlatformAccess]?
    let modelRouting: String?
    let notificationsEnabled: Bool?
    let redditOAuthConfigured: Bool?

    enum CodingKeys: String, CodingKey {
        case slug, name, platforms, sources, links, activity
        case platformAccess = "platform_access"
        case modelRouting = "model_routing"
        case notificationsEnabled = "notifications_enabled"
        case redditOAuthConfigured = "reddit_oauth_configured"
    }
}

private final class ProjectCanvas: NSView {
    override var isFlipped: Bool { true }
}

private final class ProjectAction: NSButton {
    enum Style { case quiet, tint, primary }

    private let run: () -> Void
    private let style: Style
    private var hoverArea: NSTrackingArea?
    private var hovered = false

    init(_ title: String, at frame: NSRect, style: Style = .quiet, symbol: String? = nil, run: @escaping () -> Void) {
        self.run = run
        self.style = style
        super.init(frame: frame)
        self.title = title
        bezelStyle = .rounded
        isBordered = style == .primary
        controlSize = .small
        font = .systemFont(ofSize: 12, weight: style == .tint ? .semibold : .medium)
        if style == .primary { bezelColor = .controlAccentColor }
        if style == .tint { contentTintColor = .controlAccentColor }
        if let symbol {
            image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?
                .withSymbolConfiguration(.init(pointSize: 12, weight: .medium))
            imagePosition = title.isEmpty ? .imageOnly : .imageLeading
        }
        target = self
        action = #selector(invoke)
    }

    required init?(coder: NSCoder) { nil }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override func resetCursorRects() {
        if isEnabled { addCursorRect(bounds, cursor: .pointingHand) }
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let hoverArea { removeTrackingArea(hoverArea) }
        let area = NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect], owner: self)
        hoverArea = area
        addTrackingArea(area)
    }

    override func mouseEntered(with event: NSEvent) {
        hovered = true
        needsDisplay = true
    }

    override func mouseExited(with event: NSEvent) {
        hovered = false
        needsDisplay = true
    }

    override func draw(_ dirtyRect: NSRect) {
        if isEnabled && (hovered || style == .tint) && style != .primary {
            let tone: NSColor = style == .tint ? .controlAccentColor : .labelColor
            tone.withAlphaComponent(style == .tint ? (hovered ? 0.20 : 0.14) : 0.065).setFill()
            NSBezierPath(roundedRect: bounds.insetBy(dx: 1, dy: 1), xRadius: 6, yRadius: 6).fill()
        }
        super.draw(dirtyRect)
    }

    @objc private func invoke() { run() }
}

private final class ProjectPicker: NSPopUpButton {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

final class ProjectPanel: NSPanel {
    var onSelectProject: ((String) -> Void)?
    var onFocusProject: ((String) -> Void)?
    var onCreateProject: ((String, String?) -> Void)?
    var onAddLink: ((String, String, Bool) -> Void)?
    var onDiscoverSources: ((String?) -> Void)?
    var onOpenSignal: ((String, Int) -> Void)?
    var onSync: ((String) -> Void)?
    var onToggleNotifications: ((String, Bool) -> Void)?

    private enum Page: Equatable { case activity, create, link }
    private enum Motion { case none, filter, page }
    private enum FormField { case name, url }

    private struct FormFocus {
        let field: FormField
        let selection: NSRange
    }

    private struct FormState: Equatable {
        let page: Page
        let size: CGSize
        let saving: Bool
        let error: String?
    }

    private struct ActivityState: Equatable {
        let size: CGSize
        let projects: [ProjectPanelProject]
        let slug: String?
        let platforms: [String]
        let filter: String?
        let detail: ProjectPanelDetail?
        let expanded: Bool
        let syncing: Bool
        let error: String?
    }

    private struct ActivityViews {
        let page: ProjectCanvas
        let header: ProjectCanvas
        let filters: ProjectCanvas
        let scroll: NSScrollView
    }

    private struct ScrollBookmark {
        let slug: String?
        let filter: String?
        let origin: CGPoint
    }

    private static let platformOrder = ["github", "discord", "x", "reddit", "slack", "telegram", "matrix", "web"]

    private var projects: [ProjectPanelProject] = []
    private var selectedSlug: String?
    private var detail: ProjectPanelDetail?
    private var page: Page = .activity
    private var platform: String?
    private var expandedActivity: (slug: String, platform: String?)?
    private var saving = false
    private var syncing = false
    private var errorText: String?
    private var nameField: NSTextField?
    private var urlField: NSTextField?
    private var monitorField: NSButton?
    private var formFocus: FormFocus?
    private var formState: FormState?
    private var formContent: ProjectCanvas?
    private var activityState: ActivityState?
    private var activityViews: ActivityViews?
    private var scrollBookmark: ScrollBookmark?
    private var innerCanvas: ProjectCanvas?
    private weak var notificationControl: NSButton?
    private var toolbarAnchor: CGRect?
    private var outsideClick: Any?
    private var dismissal: UUID?

    var editingProjectForm: Bool { page != .activity }

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    init() {
        super.init(contentRect: NSRect(x: 0, y: 0, width: 396, height: 420),
                   styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        title = "CRMbot 项目"
        isFloatingPanel = true
        level = .floating
        collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary, .ignoresCycle]
        isReleasedWhenClosed = false
        hidesOnDeactivate = false
        becomesKeyOnlyIfNeeded = true
        backgroundColor = .clear
        isOpaque = false
        hasShadow = true
        animationBehavior = .none
    }

    func prepareActivity(projects: [ProjectPanelProject], detail: ProjectPanelDetail) {
        guard innerCanvas == nil, !isVisible, projects.contains(where: { $0.slug == detail.slug }) else { return }
        self.projects = projects
        selectedSlug = detail.slug
        self.detail = detail
        render()
        contentView?.layoutSubtreeIfNeeded()
    }

    func present(anchor: CGRect, projects: [ProjectPanelProject], slug: String?, newProject: Bool = false,
                 awaitingProjects: Bool = false, initialDetail: ProjectPanelDetail? = nil) {
        self.projects = projects
        platform = nil
        saving = false
        syncing = false
        errorText = nil
        selectedSlug = projects.first(where: { $0.slug == slug })?.slug ?? projects.first?.slug
        page = newProject || (projects.isEmpty && !awaitingProjects) ? .create : .activity
        detail = page == .activity && initialDetail?.slug == selectedSlug ? initialDetail : nil
        nameField = nil
        urlField = nil
        monitorField = nil

        toolbarAnchor = anchor
        fitWindow(reposition: true)
        render()
        resume(at: anchor)
        if page == .activity, let selectedSlug {
            onSelectProject?(selectedSlug)
        }
    }

    func align(to anchor: CGRect) {
        guard toolbarAnchor != anchor else { return }
        toolbarAnchor = anchor
        fitWindow(reposition: true)
    }

    func resume(at anchor: CGRect) {
        let opening = !isVisible || dismissal != nil
        dismissal = nil
        align(to: anchor)
        if opening { alphaValue = MacMotion.enabled ? 0.84 : 1 }
        orderFrontRegardless()
        if editingProjectForm { focusForm() }
        else { makeKey() }
        if opening { MacMotion.fade(self, to: 1, duration: 0.12) }
        if outsideClick == nil {
            outsideClick = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) { [weak self] _ in
                guard let self, self.isVisible, !self.editingProjectForm else { return }
                let point = NSEvent.mouseLocation
                if !self.frame.contains(point), self.toolbarAnchor?.contains(point) != true { self.dismiss() }
            }
        }
    }

    func dismiss() {
        guard isVisible, dismissal == nil else { return }
        let closing = UUID()
        dismissal = closing
        MacMotion.fade(self, to: 0.35, duration: 0.09) { [weak self] in
            guard let self, self.dismissal == closing else { return }
            self.orderOut(nil)
        }
    }

    override func orderOut(_ sender: Any?) {
        dismissal = nil
        if let outsideClick {
            NSEvent.removeMonitor(outsideClick)
            self.outsideClick = nil
        }
        super.orderOut(sender)
        alphaValue = 1
    }

    func setProjects(_ projects: [ProjectPanelProject], preferred: String? = nil) {
        let changed = self.projects != projects
        self.projects = projects
        guard isVisible, page == .activity else { return }
        if selectedSlug == nil || !projects.contains(where: { $0.slug == selectedSlug }) {
            selectedSlug = projects.first(where: { $0.slug == preferred })?.slug ?? projects.first?.slug
            detail = nil
            if let selectedSlug { onSelectProject?(selectedSlug) }
        }
        if changed { render() }
    }

    func showProject(_ detail: ProjectPanelDetail) {
        guard (selectedSlug == detail.slug && page != .create) || (page == .create && saving) else { return }
        self.detail = detail
        selectedSlug = detail.slug
        if !platforms.contains(platform ?? "") { platform = nil }
        syncing = false
        notificationControl?.isEnabled = true
        if let enabled = detail.notificationsEnabled { notificationControl?.state = enabled ? .on : .off }
        if page == .link && !saving { return }
        page = .activity
        saving = false
        errorText = nil
        clearFields()
        render()
    }

    func showError(_ message: String) {
        saving = false
        syncing = false
        errorText = message
        render()
        if page != .activity, isVisible { focusForm() }
    }

    override func cancelOperation(_ sender: Any?) {
        if page == .activity { dismiss() }
        else if !saving { dismissForm() }
    }

    private var platforms: [String] {
        guard let detail else { return [] }
        let visible = Set(detail.platforms + detail.activity.map(\.platform)).subtracting(["", "beeper"])
        return Self.platformOrder.filter(visible.contains) + visible.subtracting(Self.platformOrder).sorted()
    }

    private func fitWindow(reposition: Bool = false) {
        guard let anchor = toolbarAnchor else { return }
        let screen = NSScreen.screens.first { $0.frame.contains(CGPoint(x: anchor.midX, y: anchor.midY)) } ?? NSScreen.main
        let visible = screen?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1280, height: 800)
        let size = NSSize(width: min(page == .activity ? 396 : 370, visible.width - 24),
                          height: min(page == .activity ? 420 : 256, visible.height - 48))
        guard reposition || contentRect(forFrameRect: frame).size != size else { return }
        let frameSize = frameRect(forContentRect: CGRect(origin: .zero, size: size)).size
        let x = max(visible.minX + 8, min(anchor.maxX - frameSize.width, visible.maxX - frameSize.width - 8))
        let y = max(visible.minY + 8, min(anchor.minY - frameSize.height - 5, visible.maxY - frameSize.height - 8))
        let next = CGRect(origin: CGPoint(x: x, y: y), size: frameSize)
        if frame != next { setFrame(next, display: false) }
    }

    private func setPanelContent(_ canvas: NSView) {
        let backing = NSVisualEffectView(frame: canvas.frame)
        backing.material = .popover
        backing.blendingMode = .behindWindow
        backing.state = .active
        backing.wantsLayer = true
        backing.layer?.cornerRadius = 13
        backing.layer?.masksToBounds = true
        backing.layer?.borderWidth = 1
        backing.layer?.borderColor = NSColor.separatorColor.withAlphaComponent(0.48).cgColor
        backing.addSubview(canvas)
        contentView = backing
    }

    private func render(motion: Motion = .none) {
        fitWindow()
        let size = contentRect(forFrameRect: frame).size
        let canvas: ProjectCanvas
        if let innerCanvas {
            canvas = innerCanvas
            if canvas.bounds.size != size { canvas.setFrameSize(size) }
        } else {
            canvas = ProjectCanvas(frame: CGRect(origin: .zero, size: size))
            canvas.autoresizingMask = [.width, .height]
            setPanelContent(canvas)
            innerCanvas = canvas
        }
        if page == .activity {
            updateActivity(in: canvas, size: size, motion: motion)
        } else {
            updateForm(in: canvas, size: size, motion: motion)
        }
    }

    private func updateActivity(in canvas: ProjectCanvas, size: CGSize, motion: Motion) {
        let expanded = expandedActivity?.slug == selectedSlug && expandedActivity?.platform == platform && expandedActivity != nil
        let state = ActivityState(size: size, projects: projects, slug: selectedSlug, platforms: platforms,
                                  filter: platform, detail: detail, expanded: expanded, syncing: syncing, error: errorText)
        guard activityState != state || activityViews == nil else { return }

        let views: ActivityViews
        let previous = activityState
        if let activityViews {
            views = activityViews
        } else {
            formContent?.removeFromSuperview()
            formContent = nil
            formState = nil
            let content = ProjectCanvas(frame: canvas.bounds)
            let header = ProjectCanvas()
            let filters = ProjectCanvas()
            let scroll = NSScrollView()
            scroll.drawsBackground = false
            scroll.hasVerticalScroller = true
            scroll.autohidesScrollers = true
            scroll.scrollerStyle = .overlay
            content.addSubview(header)
            content.addSubview(filters)
            content.addSubview(scroll)
            canvas.addSubview(content)
            views = ActivityViews(page: content, header: header, filters: filters, scroll: scroll)
            activityViews = views
        }

        if previous?.size != size {
            views.page.frame = canvas.bounds
            views.header.frame = NSRect(x: 0, y: 0, width: size.width, height: 42)
            views.filters.frame = NSRect(x: 0, y: 42, width: size.width, height: 43)
            views.scroll.frame = NSRect(x: 0, y: 85, width: size.width, height: max(0, size.height - 85))
        }
        if previous?.size != size || previous?.projects != state.projects || previous?.slug != state.slug {
            views.header.subviews.removeAll()
            renderHeading(on: views.header, width: size.width, padding: 16)
        }
        if previous?.size != size || previous?.platforms != state.platforms || previous?.filter != state.filter || previous?.slug != state.slug {
            views.filters.subviews.removeAll()
            renderFilters(on: views.filters, width: size.width, padding: 16)
        }
        if previous?.size != size || previous?.slug != state.slug || previous?.filter != state.filter || previous?.detail != state.detail
            || previous?.syncing != state.syncing || previous?.error != state.error || previous?.expanded != state.expanded {
            let scrollOffset: CGPoint
            if let previous, previous.slug == state.slug, previous.filter == state.filter {
                scrollOffset = views.scroll.contentView.bounds.origin
            } else if let scrollBookmark, scrollBookmark.slug == state.slug, scrollBookmark.filter == state.filter {
                scrollOffset = scrollBookmark.origin
            } else {
                scrollOffset = .zero
            }
            scrollBookmark = nil
            let body = makeActivityBody(width: size.width, minHeight: views.scroll.contentSize.height, padding: 16)
            views.scroll.documentView = body
            let clip = views.scroll.contentView
            clip.scroll(to: clip.constrainBoundsRect(CGRect(origin: scrollOffset, size: clip.bounds.size)).origin)
            views.scroll.reflectScrolledClipView(clip)
            if motion == .filter { animateContent(body, motion: motion) }
        }
        activityState = state
        if motion == .page && previous == nil { animateContent(views.page, motion: motion) }
    }

    private func updateForm(in canvas: ProjectCanvas, size: CGSize, motion: Motion) {
        let state = FormState(page: page, size: size, saving: saving, error: errorText)
        guard formState != state || formContent == nil || urlField == nil else { return }
        let beforeName = nameField?.currentEditor()?.string ?? nameField?.stringValue ?? ""
        let beforeURL = urlField?.currentEditor()?.string ?? urlField?.stringValue ?? ""
        let beforeMonitor = monitorField?.state != .off
        if urlField == nil { formFocus = nil }
        else { formFocus = captureFormFocus() ?? formFocus }

        if let activityViews {
            scrollBookmark = ScrollBookmark(slug: activityState?.slug, filter: activityState?.filter,
                                            origin: activityViews.scroll.contentView.bounds.origin)
            activityViews.page.removeFromSuperview()
            self.activityViews = nil
            activityState = nil
        }
        formContent?.removeFromSuperview()
        let form = ProjectCanvas(frame: canvas.bounds)
        canvas.addSubview(form)
        formContent = form
        formState = state
        renderForm(on: form, width: size.width, padding: 16, name: beforeName, url: beforeURL, monitor: beforeMonitor)
        if let formFocus, !saving, isVisible { focusForm(restoring: formFocus) }
        animateContent(form, motion: motion)
    }

    private func animateContent(_ view: NSView, motion: Motion) {
        guard motion != .none, isVisible, MacMotion.enabled else {
            return
        }
        let destination = view.frame
        view.alphaValue = motion == .filter ? 0.74 : 0.55
        if motion == .page { view.frame.origin.y += 3 }
        NSAnimationContext.runAnimationGroup { context in
            context.duration = motion == .filter ? 0.12 : 0.16
            context.timingFunction = CAMediaTimingFunction(name: .easeOut)
            view.animator().alphaValue = 1
            if motion == .page { view.animator().frame = destination }
        }
    }

    private func renderHeading(on canvas: ProjectCanvas, width: CGFloat, padding: CGFloat) {
        let headerFont = NSFont.systemFont(ofSize: 16, weight: .semibold)
        let labels = Dictionary(grouping: projects, by: \.label)
        let menuTitle = { (project: ProjectPanelProject) in
            labels[project.label]?.count == 1 ? project.label : "\(project.label) · \(project.slug)"
        }
        let currentTitle = projects.first(where: { $0.slug == selectedSlug }).map(menuTitle) ?? "项目"
        let titleWidth = (currentTitle as NSString).size(withAttributes: [.font: headerFont]).width
        let pickerWidth = min(width - (onDiscoverSources == nil ? 74 : 106), max(92, ceil(titleWidth) + 35))
        let header = ProjectPicker(frame: NSRect(x: padding - 3, y: 10, width: pickerWidth, height: 30), pullsDown: false)
        header.setAccessibilityLabel("切换项目")
        header.font = headerFont
        header.bezelStyle = .inline
        header.isBordered = false
        for project in projects {
            header.addItem(withTitle: menuTitle(project))
            header.lastItem?.representedObject = project.slug
        }
        if projects.isEmpty {
            header.addItem(withTitle: "项目")
        } else {
            header.menu?.addItem(.separator())
        }
        header.addItem(withTitle: "新建项目…")
        header.lastItem?.tag = -1
        if let index = projects.firstIndex(where: { $0.slug == selectedSlug }) { header.selectItem(at: index) }
        header.isEnabled = !saving
        header.target = self
        header.action = #selector(changeProject(_:))
        canvas.addSubview(header)

        let focus = ProjectAction("", at: NSRect(x: width - padding - 32, y: 12, width: 30, height: 27), symbol: "bubble.left") { [weak self] in
            guard let self, let slug = self.selectedSlug else { return }
            self.onFocusProject?(slug)
        }
        focus.setAccessibilityLabel("打开项目会话")
        focus.toolTip = "在 Beeper 中打开项目会话"
        focus.isEnabled = selectedSlug != nil && !saving
        canvas.addSubview(focus)
        if onDiscoverSources != nil {
            let discover = ProjectAction("", at: NSRect(x: width - padding - 62, y: 12, width: 27, height: 27), symbol: "magnifyingglass") { [weak self] in
                self?.onDiscoverSources?(self?.selectedSlug)
            }
            discover.setAccessibilityLabel("查找来源")
            discover.toolTip = "查找此项目的来源"
            discover.isEnabled = !saving
            canvas.addSubview(discover)
        }
    }

    private func renderFilters(on canvas: ProjectCanvas, width: CGFloat, padding: CGFloat) {
        let tabs = ["概览"] + platforms.map(Self.platformLabel)
        let selected = (platform.flatMap { platforms.firstIndex(of: $0) }.map { $0 + 1 }) ?? 0
        let chipFont = NSFont.systemFont(ofSize: 12, weight: .medium)
        let chipWidths = tabs.map { max(43, ceil(($0 as NSString).size(withAttributes: [.font: chipFont]).width) + 19) }
        let add = ProjectAction("添加来源", at: NSRect(x: width - padding - 93, y: 6, width: 94, height: 25),
                                symbol: "plus") { [weak self] in
            self?.displayForm(.link)
        }
        add.setAccessibilityLabel("添加来源")
        add.toolTip = "添加仓库、社区或文档链接"
        add.isEnabled = selectedSlug != nil
        canvas.addSubview(add)
        if chipWidths.reduce(0, +) + CGFloat(tabs.count - 1) * 5 <= width - padding * 2 - 104 {
            var x = padding
            for (index, label) in tabs.enumerated() {
                let chip = ProjectAction(label, at: NSRect(x: x, y: 6, width: chipWidths[index], height: 25),
                                         style: index == selected ? .tint : .quiet) { [weak self] in
                    self?.selectPlatform(index: index)
                }
                chip.setAccessibilityLabel("\(label)\(index == selected ? "，当前筛选" : "")")
                canvas.addSubview(chip)
                x += chipWidths[index] + 5
            }
        } else {
            let picker = ProjectPicker(frame: NSRect(x: padding, y: 5, width: 150, height: 26), pullsDown: false)
            picker.setAccessibilityLabel("按平台筛选")
            picker.isBordered = false
            picker.addItems(withTitles: tabs)
            picker.selectItem(at: selected)
            picker.target = self
            picker.action = #selector(changePlatformMenu(_:))
            canvas.addSubview(picker)
        }
        separator(on: canvas, y: 38, width: width - padding * 2, x: padding)
    }

    private func makeActivityBody(width: CGFloat, minHeight: CGFloat, padding: CGFloat) -> ProjectCanvas {
        let body = ProjectCanvas(frame: NSRect(x: 0, y: 0, width: width, height: 0))
        notificationControl = nil
        let contentWidth = width - padding * 2
        var y: CGFloat = 8
        if let access = detail?.platformAccess, !access.isEmpty {
            y = renderPlatformAccess(access, on: body, x: padding, y: y, width: contentWidth)
        }
        if let errorText {
            addText(errorText, to: body, at: NSRect(x: padding, y: y, width: contentWidth, height: 32), size: 12, color: .systemRed, lines: 2)
            y += 38
        }

        addText("最近动态", to: body, at: NSRect(x: padding + 2, y: y + 4, width: 84, height: 18),
                size: 12, weight: .semibold, color: .secondaryLabelColor)
        if let route = detail?.modelRouting, !route.isEmpty, platform == nil {
            addText("模型 · \(route)", to: body, at: NSRect(x: padding + 87, y: y + 4, width: contentWidth - 151, height: 18),
                    size: 10.5, color: .tertiaryLabelColor)
        }
        if onSync != nil, let slug = selectedSlug {
            let sync = ProjectAction(syncing ? "同步中…" : "", at: NSRect(x: width - padding - 66, y: y, width: 66, height: 24),
                                     symbol: syncing ? nil : "arrow.clockwise") { [weak self] in
                guard let self, let run = self.onSync, !self.syncing else { return }
                self.syncing = true
                self.errorText = nil
                self.render()
                run(slug)
            }
            if !syncing { sync.frame = NSRect(x: width - padding - 30, y: y, width: 30, height: 24) }
            sync.setAccessibilityLabel(syncing ? "同步中" : "同步项目")
            sync.toolTip = "同步项目动态"
            sync.isEnabled = !syncing
            body.addSubview(sync)
        }
        y += 27
        if let detail {
            let activity = detail.activity.filter { platform == nil || $0.platform == platform }
            let expanded = expandedActivity?.slug == detail.slug && expandedActivity?.platform == platform
            if activity.isEmpty {
                addText("当前没有动态。", to: body, at: NSRect(x: padding, y: y + 3, width: contentWidth, height: 20), size: 12, color: .secondaryLabelColor)
                y += 33
            }
            for item in activity.prefix(expanded ? activity.count : 5) {
                let title = item.title.isEmpty ? "动态" : item.title
                let metadata = [Self.platformLabel(item.platform), item.subtitle, item.state.flatMap(Self.activityState)]
                    .compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")
                let open: (() -> Void)? = item.canOpen == true ? { [weak self] in self?.onOpenSignal?(detail.slug, item.id) } : nil
                addRow(title, metadata: metadata, symbol: Self.platformSymbol(item.platform), to: body,
                       x: padding, y: y, width: contentWidth, open: open)
                y += 39
            }
            if activity.count > 5 {
                let more = ProjectAction(expanded ? "收起动态" : "更多动态",
                                         at: NSRect(x: padding + 22, y: y + 1, width: 86, height: 23),
                                         symbol: expanded ? "chevron.up" : "chevron.down") { [weak self] in
                    guard let self else { return }
                    self.expandedActivity = expanded ? nil : (detail.slug, self.platform)
                    self.render(motion: .filter)
                }
                body.addSubview(more)
                y += 25
            }
        } else {
            addText(errorText == nil ? "正在读取项目…" : "切换项目可重试。", to: body,
                    at: NSRect(x: padding, y: y + 2, width: contentWidth, height: 20), size: 12, color: .secondaryLabelColor)
            y += 32
        }

        y += 10
        separator(on: body, y: y, width: contentWidth, x: padding)
        y += 10
        addText("来源与资料", to: body, at: NSRect(x: padding + 2, y: y + 3, width: contentWidth - 95, height: 18),
                size: 12, weight: .semibold, color: .secondaryLabelColor)
        if let enabled = detail?.notificationsEnabled, platform == nil, onToggleNotifications != nil {
            let toggle = NSButton(checkboxWithTitle: "推送摘要", target: self, action: #selector(toggleNotifications(_:)))
            toggle.frame = NSRect(x: width - padding - 86, y: y, width: 88, height: 21)
            toggle.controlSize = .small
            toggle.state = enabled ? .on : .off
            toggle.toolTip = "在此项目的 Beeper 会话中推送新动态摘要"
            notificationControl = toggle
            body.addSubview(toggle)
        }
        y += 25
        if let detail {
            let sources = detail.sources.filter { platform == nil || $0.platform == platform }
            let monitoredURLs = Set(sources.compactMap(\.url).filter { !$0.isEmpty })
            let links = detail.links.filter { (platform == nil || $0.platform == platform) && !monitoredURLs.contains($0.url) }
            if sources.isEmpty && links.isEmpty {
                addText("粘贴仓库、社区或文档链接即可添加。", to: body,
                        at: NSRect(x: padding, y: y + 2, width: contentWidth, height: 20), size: 12, color: .secondaryLabelColor)
                y += 26
            }
            for source in sources {
                let status: String
                if !source.enabled {
                    status = "已暂停"
                } else if source.platform == "reddit" && detail.redditOAuthConfigured == false {
                    status = "等待 OAuth 授权"
                } else {
                    status = "已监控"
                }
                let secondary = "\(Self.platformLabel(source.platform)) · \(status)"
                addRow(source.displayName, metadata: secondary, symbol: Self.platformSymbol(source.platform), to: body,
                       x: padding, y: y, width: contentWidth, open: linkAction(source.url))
                y += 39
            }
            for link in links {
                let secondary = "\(Self.platformLabel(link.platform)) · \(link.monitoring ? "已监控" : "参考资料")"
                addRow(link.label.isEmpty ? link.url : link.label, metadata: secondary, symbol: "link", to: body,
                       x: padding, y: y, width: contentWidth, open: linkAction(link.url))
                y += 39
            }
        }
        body.frame.size.height = max(y + 12, minHeight)
        return body
    }

    private func renderPlatformAccess(_ access: [ProjectPanelPlatformAccess], on body: ProjectCanvas,
                                      x: CGFloat, y: CGFloat, width: CGFloat) -> CGFloat {
        addText("平台接入", to: body, at: NSRect(x: x + 2, y: y + 4, width: width - 2, height: 18),
                size: 12, weight: .semibold, color: .secondaryLabelColor)

        let font = NSFont.systemFont(ofSize: 11.5, weight: .medium)
        let platforms = access.sorted { first, second in
            let firstOrder = Self.platformOrder.firstIndex(of: first.platform) ?? Self.platformOrder.count
            let secondOrder = Self.platformOrder.firstIndex(of: second.platform) ?? Self.platformOrder.count
            return firstOrder == secondOrder ? first.platform < second.platform : firstOrder < secondOrder
        }
        var left = x + 2
        var top = y + 24
        for item in platforms {
            let state = Self.accessState(item.status)
            let title = "\(Self.platformLabel(item.platform)) · \(state.label)"
            let labelWidth = min(width - 2, ceil((title as NSString).size(withAttributes: [.font: font]).width) + 20)
            if left > x + 2, left + labelWidth > x + width {
                left = x + 2
                top += 21
            }
            addSymbol(state.symbol, to: body, at: NSRect(x: left, y: top + 1, width: 12, height: 12))
            addText(title, to: body, at: NSRect(x: left + 16, y: top, width: labelWidth - 16, height: 16),
                    size: 11.5, weight: .medium)
            left += labelWidth + 12
        }
        top += 21

        let discord = platforms.filter { $0.platform == "discord" }.flatMap(\.channels)
        let servers = Dictionary(grouping: discord) { $0.server ?? "" }
        for server in servers.keys.sorted() {
            guard let channels = servers[server] else { continue }
            if server.isEmpty {
                for channel in channels {
                    let label = "Discord · \(channel.name) · \(Self.accessState(channel.status).label)"
                    top += addAccessText(label, on: body, x: x + 2, y: top, width: width - 2, weight: .medium)
                }
                continue
            }
            top += addAccessText("Discord · \(server)", on: body, x: x + 2, y: top, width: width - 2, weight: .medium)
            let groups = Dictionary(grouping: channels, by: \.status)
            for status in groups.keys.sorted() {
                guard let entries = groups[status] else { continue }
                let names = entries.map { $0.name.hasPrefix("#") ? $0.name : "#\($0.name)" }
                let label = "\(Self.accessState(status).label) · \(names.joined(separator: " · "))"
                top += addAccessText(label, on: body, x: x + 13, y: top, width: width - 13)
            }
            top += 3
        }
        separator(on: body, y: top + 2, width: width, x: x)
        return top + 10
    }

    private func addAccessText(_ text: String, on body: ProjectCanvas, x: CGFloat, y: CGFloat, width: CGFloat,
                               weight: NSFont.Weight = .regular) -> CGFloat {
        let font = NSFont.systemFont(ofSize: 11, weight: weight)
        let size = (text as NSString).boundingRect(with: NSSize(width: width, height: .greatestFiniteMagnitude),
                                                   options: [.usesLineFragmentOrigin], attributes: [.font: font])
        let height = ceil(size.height) + 3
        addText(text, to: body, at: NSRect(x: x, y: y, width: width, height: height),
                size: 11, weight: weight, color: .secondaryLabelColor, lines: 0)
        return height + 2
    }

    private func renderForm(on canvas: ProjectCanvas, width: CGFloat, padding: CGFloat, name: String, url: String, monitor: Bool) {
        let fieldWidth = width - padding * 2
        let creating = page == .create
        let back = ProjectAction("", at: NSRect(x: padding - 4, y: 11, width: 27, height: 27), symbol: "chevron.left") { [weak self] in
            self?.dismissForm()
        }
        back.isEnabled = !saving
        back.setAccessibilityLabel("返回项目")
        back.toolTip = "返回项目"
        canvas.addSubview(back)
        addText(creating ? "新建项目" : "添加来源", to: canvas,
                at: NSRect(x: padding + 30, y: 14, width: fieldWidth - 30, height: 24), size: 16, weight: .semibold)
        var y: CGFloat = 46
        if creating {
            addText("项目名称", to: canvas, at: NSRect(x: padding, y: y, width: fieldWidth, height: 17),
                    size: 11.5, color: .secondaryLabelColor)
            y += 19
            nameField = addField("项目名称", value: name, to: canvas, x: padding, y: y, width: fieldWidth)
            nameField?.placeholderString = "例如，设计团队"
            y += 40
        }

        let linkLabel = creating ? "第一个来源（可选）" : "来源链接"
        addText(linkLabel, to: canvas, at: NSRect(x: padding, y: y, width: fieldWidth, height: 17),
                size: 11.5, color: .secondaryLabelColor)
        y += 19
        urlField = addField(linkLabel, value: url, to: canvas, x: padding, y: y, width: fieldWidth)
        urlField?.placeholderString = "https://"
        y += 37
        if !creating {
            let checkbox = NSButton(checkboxWithTitle: "支持时自动监控", target: nil, action: nil)
            checkbox.frame = NSRect(x: padding, y: y, width: fieldWidth, height: 22)
            checkbox.controlSize = .small
            checkbox.font = .systemFont(ofSize: 12)
            checkbox.state = monitor ? .on : .off
            checkbox.isEnabled = !saving
            canvas.addSubview(checkbox)
            monitorField = checkbox
            y += 30
        }
        if let errorText {
            addText(errorText, to: canvas, at: NSRect(x: padding, y: y + 2, width: fieldWidth, height: 32), size: 12, color: .systemRed, lines: 2)
            y += 39
        }

        let submit = ProjectAction(saving ? "保存中…" : (creating ? "创建项目" : "添加来源"),
                                   at: NSRect(x: width - padding - 94, y: y, width: 96, height: 28),
                                   style: .primary) { [weak self] in self?.saveForm() }
        submit.keyEquivalent = "\r"
        submit.isEnabled = !saving
        canvas.addSubview(submit)
        if onDiscoverSources != nil {
            let discover = ProjectAction("查找来源",
                                         at: NSRect(x: padding, y: y, width: 110, height: 28),
                                         symbol: "magnifyingglass") { [weak self] in
                self?.onDiscoverSources?(creating ? nil : self?.selectedSlug)
            }
            discover.toolTip = "搜索并选择项目来源"
            discover.isEnabled = !saving
            canvas.addSubview(discover)
        }
    }

    private func addField(_ label: String, value: String, to view: NSView, x: CGFloat, y: CGFloat, width: CGFloat) -> NSTextField {
        let field = NSTextField(string: value)
        field.setAccessibilityLabel(label)
        field.frame = NSRect(x: x, y: y, width: width, height: 27)
        field.font = .systemFont(ofSize: 13)
        field.isEnabled = !saving
        view.addSubview(field)
        return field
    }

    private func addText(_ text: String, to view: NSView, at frame: NSRect, size: CGFloat,
                         weight: NSFont.Weight = .regular, color: NSColor = .labelColor, lines: Int = 1,
                         accessible: Bool = true) {
        let label = NSTextField(labelWithString: text)
        label.frame = frame
        label.font = .systemFont(ofSize: size, weight: weight)
        label.textColor = color
        label.maximumNumberOfLines = lines
        label.lineBreakMode = lines == 1 ? .byTruncatingTail : .byWordWrapping
        label.setAccessibilityElement(accessible)
        view.addSubview(label)
    }

    private func addRow(_ title: String, metadata: String, symbol: String, to view: NSView, x: CGFloat, y: CGFloat,
                        width: CGFloat, open: (() -> Void)?) {
        addSymbol(symbol, to: view, at: NSRect(x: x + 5, y: y + 11, width: 15, height: 15))
        let textWidth = width - (open == nil ? 29 : 51)
        addText(title, to: view, at: NSRect(x: x + 28, y: y + 4, width: textWidth, height: 17),
                size: 12.5, weight: .medium, accessible: open == nil)
        addText(metadata, to: view, at: NSRect(x: x + 28, y: y + 21, width: textWidth, height: 14),
                size: 10.5, color: .secondaryLabelColor, accessible: open == nil)
        if let open {
            addSymbol("arrow.up.right", to: view, at: NSRect(x: x + width - 18, y: y + 13, width: 12, height: 12))
            let button = ProjectAction("", at: NSRect(x: x, y: y, width: width, height: 38), run: open)
            button.setAccessibilityLabel("打开 \(title)，\(metadata)")
            view.addSubview(button)
        }
    }

    private func addSymbol(_ name: String, to view: NSView, at frame: NSRect) {
        let symbol = NSImageView(frame: frame)
        symbol.image = NSImage(systemSymbolName: name, accessibilityDescription: nil)?
            .withSymbolConfiguration(.init(pointSize: max(10, frame.width - 2), weight: .medium))
        symbol.imageScaling = .scaleProportionallyDown
        symbol.contentTintColor = .secondaryLabelColor
        symbol.setAccessibilityElement(false)
        view.addSubview(symbol)
    }

    private func separator(on view: NSView, y: CGFloat, width: CGFloat, x: CGFloat = 0) {
        let line = NSBox(frame: NSRect(x: x, y: y, width: width, height: 1))
        line.boxType = .separator
        view.addSubview(line)
    }

    private func linkAction(_ address: String?) -> (() -> Void)? {
        guard let address, let url = URL(string: address), let scheme = url.scheme?.lowercased(),
              ["http", "https"].contains(scheme), let host = url.host?.lowercased(),
              url.user == nil, url.password == nil,
              !["wechat.com", "weixin.qq.com"].contains(where: { host == $0 || host.hasSuffix(".\($0)") }) else { return nil }
        return { NSWorkspace.shared.open(url) }
    }

    @objc private func changeProject(_ sender: NSPopUpButton) {
        if sender.selectedItem?.tag == -1 {
            displayForm(.create)
            return
        }
        guard let slug = sender.selectedItem?.representedObject as? String else { return }
        let keepDetail = selectedSlug == slug
        selectedSlug = slug
        if !keepDetail { detail = nil }
        platform = nil
        expandedActivity = nil
        page = .activity
        syncing = false
        errorText = nil
        clearFields()
        render()
        onSelectProject?(slug)
    }

    @objc private func changePlatformMenu(_ sender: NSPopUpButton) {
        selectPlatform(index: sender.indexOfSelectedItem)
    }

    @objc private func toggleNotifications(_ sender: NSButton) {
        guard let slug = selectedSlug, let onToggleNotifications else { return }
        sender.isEnabled = false
        onToggleNotifications(slug, sender.state == .on)
    }

    private func selectPlatform(index: Int) {
        let next = platforms.indices.contains(index - 1) ? platforms[index - 1] : nil
        guard platform != next else { return }
        platform = next
        expandedActivity = nil
        render(motion: .filter)
    }

    private func displayForm(_ form: Page) {
        guard !saving else { return }
        page = form
        errorText = nil
        clearFields()
        render(motion: .page)
        focusForm()
    }

    private func captureFormFocus() -> FormFocus? {
        guard let editor = firstResponder as? NSTextView else { return nil }
        if nameField?.currentEditor() === editor { return FormFocus(field: .name, selection: editor.selectedRange()) }
        if urlField?.currentEditor() === editor { return FormFocus(field: .url, selection: editor.selectedRange()) }
        return nil
    }

    private func focusForm(restoring: FormFocus? = nil) {
        guard !saving else { return }
        makeKey()
        if restoring == nil, captureFormFocus() != nil { return }
        let state = restoring ?? formFocus
        let target = state?.field == .url ? urlField : (nameField ?? urlField)
        guard let target, makeFirstResponder(target) else { return }
        if let range = state?.selection, let editor = target.currentEditor() as? NSTextView {
            let length = (editor.string as NSString).length
            let location = min(range.location, length)
            editor.setSelectedRange(NSRange(location: location, length: min(range.length, length - location)))
        }
        formFocus = nil
    }

    private func clearFields() {
        nameField = nil
        urlField = nil
        monitorField = nil
        formFocus = nil
    }

    private func dismissForm() {
        guard !saving else { return }
        page = .activity
        errorText = nil
        clearFields()
        render(motion: .page)
        if detail == nil, let selectedSlug { onSelectProject?(selectedSlug) }
    }

    @objc private func saveForm() {
        guard !saving, page != .activity else { return }
        let name = nameField?.stringValue.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let url = urlField?.stringValue.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if page == .create {
            guard !name.isEmpty else { showError("请输入项目名称。"); return }
            guard let onCreateProject else { return }
            saving = true
            errorText = nil
            render()
            onCreateProject(name, url.isEmpty ? nil : url)
        } else {
            guard !url.isEmpty else { showError("请粘贴来源链接。"); return }
            guard let slug = selectedSlug, let onAddLink else { return }
            let monitor = monitorField?.state == .on
            saving = true
            errorText = nil
            render()
            onAddLink(slug, url, monitor)
        }
    }

    private static func platformLabel(_ key: String) -> String {
        ["github": "GitHub", "discord": "Discord", "x": "X", "reddit": "Reddit", "slack": "Slack",
         "telegram": "Telegram", "matrix": "Matrix", "web": "网页", "beeper": "Beeper"][key] ?? key
    }

    private static func accessState(_ key: String) -> (label: String, symbol: String) {
        switch key {
        case "readable": return ("可读取", "checkmark.circle")
        case "pending": return ("待接入", "clock")
        case "reference": return ("参考链接", "link")
        default: return ("状态未知", "questionmark.circle")
        }
    }

    private static func platformSymbol(_ key: String) -> String {
        ["github": "chevron.left.forwardslash.chevron.right", "discord": "bubble.left.and.bubble.right", "x": "at",
         "reddit": "text.bubble", "slack": "number", "telegram": "paperplane"][key] ?? "link"
    }

    private static func activityState(_ key: String) -> String? {
        ["open": "待处理", "closed": "已关闭", "merged": "已合并", "faq": "常见问题", "draft": "草稿"][key]
    }
}
