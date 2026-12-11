import AppKit
import WebKit

final class BotCreatorView: NSViewController, WKNavigationDelegate {
    private let entry: URL
    private let status = NSTextField(labelWithString: "")
    private let retry = NSButton(title: "Try again", target: nil, action: nil)
    private let feedback = NSVisualEffectView()
    private lazy var web: WKWebView = {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.defaultWebpagePreferences.allowsContentJavaScript = true
        let web = WKWebView(frame: .zero, configuration: config)
        web.navigationDelegate = self
        web.allowsLinkPreview = false
        return web
    }()
    private var feedbackID = UUID()

    init(url: URL) {
        entry = url
        super.init(nibName: nil, bundle: nil)
        title = "Bot Creator"
    }

    required init?(coder: NSCoder) { nil }

    override func loadView() {
        let container = NSView()
        web.translatesAutoresizingMaskIntoConstraints = false
        container.addSubview(web)
        feedback.material = .popover
        feedback.blendingMode = .withinWindow
        feedback.wantsLayer = true
        feedback.layer?.cornerRadius = 8
        feedback.translatesAutoresizingMaskIntoConstraints = false
        feedback.isHidden = true
        status.font = .systemFont(ofSize: 12, weight: .medium)
        status.alignment = .center
        retry.target = self
        retry.action = #selector(load)
        retry.bezelStyle = .rounded
        let controls = NSStackView(views: [status, retry])
        controls.orientation = .vertical
        controls.alignment = .centerX
        controls.spacing = 6
        controls.translatesAutoresizingMaskIntoConstraints = false
        feedback.addSubview(controls)
        container.addSubview(feedback)
        NSLayoutConstraint.activate([
            web.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            web.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            web.topAnchor.constraint(equalTo: container.topAnchor),
            web.bottomAnchor.constraint(equalTo: container.bottomAnchor),
            feedback.centerXAnchor.constraint(equalTo: container.centerXAnchor),
            feedback.bottomAnchor.constraint(equalTo: container.bottomAnchor, constant: -14),
            controls.topAnchor.constraint(equalTo: feedback.topAnchor, constant: 8),
            controls.bottomAnchor.constraint(equalTo: feedback.bottomAnchor, constant: -8),
            controls.leadingAnchor.constraint(equalTo: feedback.leadingAnchor, constant: 14),
            controls.trailingAnchor.constraint(equalTo: feedback.trailingAnchor, constant: -14)
        ])
        view = container
        load()
    }

    @objc private func load() {
        feedbackID = UUID()
        feedback.isHidden = true
        web.load(URLRequest(url: entry, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 8))
    }

    private func showFeedback(_ message: String, allowRetry: Bool = false) {
        status.stringValue = message
        retry.isHidden = !allowRetry
        feedback.isHidden = false
        let id = UUID()
        feedbackID = id
        guard !allowRetry else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in
            guard let self, self.feedbackID == id else { return }
            self.feedback.isHidden = true
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { decisionHandler(.cancel); return }
        if url == entry, action.targetFrame?.isMainFrame == true, action.request.httpMethod == "GET" {
            decisionHandler(.allow)
            return
        }
        decisionHandler(.cancel)
        guard action.navigationType == .linkActivated, action.sourceFrame.isMainFrame,
              action.sourceFrame.request.url == entry, Self.canCopy(url) else { return }
        let clipboard = NSPasteboard.general
        clipboard.clearContents()
        if clipboard.setString(url.absoluteString, forType: .string) { showFeedback("Link copied") }
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        guard response.isForMainFrame, let result = response.response as? HTTPURLResponse,
              result.url == entry, result.statusCode == 200, result.mimeType == "text/html" else {
            decisionHandler(.cancel)
            showFeedback("Cannot load Bot Creator.", allowRetry: true)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        showLoadError(error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        showLoadError(error)
    }

    private func showLoadError(_ error: Error) {
        guard (error as? URLError)?.code != .cancelled else { return }
        showFeedback("Cannot load Bot Creator.", allowRetry: true)
    }

    static func canCopy(_ url: URL) -> Bool {
        guard let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              let host = parts.host?.lowercased(), !host.isEmpty,
              let scheme = parts.scheme?.lowercased(), ["http", "https"].contains(scheme),
              parts.user == nil, parts.password == nil,
              !["wechat.com", "weixin.qq.com"].contains(where: { host == $0 || host.hasSuffix("." + $0) }) else { return false }
        if ["localhost", "127.0.0.1", "::1", "[::1]"].contains(host) {
            return parts.path == "/oauth/authorize" && parts.query != nil
        }
        return host.contains(".") && !host.hasPrefix("127.") && !host.hasPrefix("0.")
    }
}
