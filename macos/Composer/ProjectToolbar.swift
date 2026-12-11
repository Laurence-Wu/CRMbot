import AppKit
import QuartzCore

enum MacMotion {
    static var enabled: Bool { !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion }

    static func fade(_ window: NSWindow, to alpha: CGFloat, duration: TimeInterval, completion: (() -> Void)? = nil) {
        guard enabled else {
            window.alphaValue = alpha
            completion?()
            return
        }
        NSAnimationContext.runAnimationGroup { context in
            context.duration = duration
            context.timingFunction = CAMediaTimingFunction(name: .easeOut)
            window.animator().alphaValue = alpha
        } completionHandler: {
            completion?()
        }
    }

    static func tint(_ layer: CALayer, with color: CGColor) {
        let previous = layer.presentation()?.backgroundColor ?? layer.backgroundColor ?? NSColor.clear.cgColor
        layer.removeAnimation(forKey: "backgroundColor")
        layer.backgroundColor = color
        guard enabled, previous != color else { return }
        let transition = CABasicAnimation(keyPath: "backgroundColor")
        transition.fromValue = previous
        transition.toValue = color
        transition.duration = 0.10
        transition.timingFunction = CAMediaTimingFunction(name: .easeOut)
        layer.add(transition, forKey: "backgroundColor")
    }
}

final class ProjectToolbar: NSPanel, NSPopoverDelegate {
    static let size = CGSize(width: 152, height: 28)

    var onProjects: (() -> Void)?
    var onCreator: (() -> Void)?
    var onCreatorClosed: (() -> Void)?
    private let projectsButton = ToolbarButton(title: "项目", target: nil, action: nil)
    private let creatorButton = ToolbarButton(title: "Bot Creator", target: nil, action: nil)
    private let creatorPopover = NSPopover()

    var creatorIsVisible: Bool { creatorPopover.isShown }

    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }

    init() {
        super.init(contentRect: CGRect(origin: .zero, size: Self.size),
                   styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        title = "CRMbot 项目工具"
        level = .floating
        collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary, .ignoresCycle]
        backgroundColor = .clear
        isOpaque = false
        hasShadow = false
        hidesOnDeactivate = false
        isReleasedWhenClosed = false

        let controls = NSView(frame: CGRect(origin: .zero, size: Self.size))
        projectsButton.target = self
        projectsButton.action = #selector(showProjects)
        projectsButton.image = NSImage(systemSymbolName: "chevron.down", accessibilityDescription: nil)?
            .withSymbolConfiguration(.init(pointSize: 8, weight: .medium))
        projectsButton.imagePosition = .imageTrailing
        projectsButton.imageHugsTitle = true
        projectsButton.toolTip = "项目动态和来源"
        projectsButton.frame = NSRect(x: 99, y: 1, width: 53, height: 26)
        controls.addSubview(projectsButton)

        creatorButton.target = self
        creatorButton.action = #selector(showCreator)
        creatorButton.image = NSImage(systemSymbolName: "plus", accessibilityDescription: nil)?
            .withSymbolConfiguration(.init(pointSize: 11, weight: .medium))
        creatorButton.imagePosition = .imageLeading
        creatorButton.imageHugsTitle = true
        creatorButton.toolTip = "创建项目并选择来源"
        creatorButton.setAccessibilityLabel("Bot Creator")
        creatorButton.frame = NSRect(x: 0, y: 1, width: 95, height: 26)
        controls.addSubview(creatorButton)
        contentView = controls

        creatorPopover.behavior = .transient
        creatorPopover.delegate = self
    }

    func markExpanded(_ expanded: Bool) { projectsButton.expanded = expanded }

    func presentCreator(_ controller: NSViewController) {
        guard isVisible else { return }
        let visible = screen?.visibleFrame ?? CGRect(x: 0, y: 0, width: 1280, height: 800)
        creatorPopover.contentViewController = controller
        creatorPopover.contentSize = CGSize(width: min(640, visible.width - 24),
                                            height: min(680, visible.height - 64))
        creatorPopover.animates = MacMotion.enabled
        creatorPopover.show(relativeTo: creatorButton.bounds, of: creatorButton, preferredEdge: .minY)
        creatorButton.expanded = creatorPopover.isShown
    }

    func dismissCreator() { creatorPopover.performClose(nil) }

    func popoverDidClose(_ notification: Notification) {
        creatorButton.expanded = false
        onCreatorClosed?()
    }

    func show(over window: CGRect) {
        guard let primary = NSScreen.screens.first else { orderOut(nil); return }
        let anchor = CGRect(x: window.minX, y: primary.frame.maxY - window.maxY,
                            width: window.width, height: window.height)
        let screen = NSScreen.screens.first { $0.frame.contains(CGPoint(x: anchor.midX, y: anchor.midY)) } ?? primary
        guard let position = Self.placement(window: anchor, visible: screen.visibleFrame) else {
            orderOut(nil)
            return
        }
        if frame != position { setFrame(position, display: true) }
        if !isVisible || !occlusionState.contains(.visible) { orderFrontRegardless() }
        let pointer = convertPoint(fromScreen: NSEvent.mouseLocation)
        projectsButton.updatePointer(at: pointer)
        creatorButton.updatePointer(at: pointer)
    }

    override func orderOut(_ sender: Any?) {
        projectsButton.updatePointer(at: nil)
        creatorButton.updatePointer(at: nil)
        super.orderOut(sender)
    }

    static func placement(window: CGRect, visible: CGRect) -> CGRect? {
        let inside = window.intersection(visible)
        guard !inside.isNull, inside.width >= 540, inside.height >= 240 else { return nil }
        let rightMargin: CGFloat = window.width >= 850 ? 92 : 76
        let frame = CGRect(x: window.maxX - rightMargin - size.width, y: window.maxY - 8 - size.height,
                           width: size.width, height: size.height)
        return visible.contains(frame) ? frame : nil
    }

    @objc private func showProjects() { onProjects?() }
    @objc private func showCreator() {
        if creatorIsVisible { dismissCreator() }
        else { onCreator?() }
    }
}

final class ToolbarButton: NSButton {
    private var pointerArea: NSTrackingArea?
    private var pointerInside = false
    private var pressed = false
    var expanded = false { didSet { if oldValue != expanded { updateTint() } } }

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        isBordered = false
        font = .systemFont(ofSize: 12)
        contentTintColor = .labelColor
        wantsLayer = true
        layer?.cornerRadius = 6
    }

    required init?(coder: NSCoder) { nil }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let pointerArea { removeTrackingArea(pointerArea) }
        let area = NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
                                  owner: self, userInfo: nil)
        addTrackingArea(area)
        pointerArea = area
    }

    override func mouseEntered(with event: NSEvent) { setPointerInside(true) }
    override func mouseExited(with event: NSEvent) { setPointerInside(false) }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override func highlight(_ flag: Bool) {
        super.highlight(flag)
        pressed = flag
        updateTint()
    }

    override func viewDidChangeEffectiveAppearance() {
        super.viewDidChangeEffectiveAppearance()
        updateTint(animated: false)
    }

    func updatePointer(at locationInWindow: CGPoint?) {
        setPointerInside(locationInWindow.map { bounds.contains(convert($0, from: nil)) } ?? false)
    }

    private func setPointerInside(_ inside: Bool) {
        guard pointerInside != inside else { return }
        pointerInside = inside
        updateTint()
    }

    private func updateTint(animated: Bool = true) {
        guard let layer else { return }
        let opacity: CGFloat = pressed ? 0.13 : (expanded ? 0.09 : (pointerInside ? 0.06 : 0))
        effectiveAppearance.performAsCurrentDrawingAppearance {
            let color = NSColor.labelColor.withAlphaComponent(opacity).cgColor
            if animated {
                MacMotion.tint(layer, with: color)
            } else {
                layer.removeAnimation(forKey: "backgroundColor")
                layer.backgroundColor = color
            }
        }
    }
}
