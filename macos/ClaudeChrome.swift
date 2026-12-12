import AppKit
import WebKit

let loadingPage = """
<!doctype html><html><head><meta charset="utf-8"><style>
body { margin: 0; height: 100vh; display: grid; place-items: center; font: 14px system-ui; color: #6d6c66; background: #f5f5f2; }
@media (prefers-color-scheme: dark) { body { background: #151514; color: #a2a19a; } }
</style></head><body>Запускаю</body></html>
"""

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKScriptMessageHandler {
    var window: NSWindow!
    var webView: WKWebView!
    var server: Process?
    var output = ""
    var errors = ""
    var serverURL: URL?
    var quitting = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMenu()
        buildWindow()
        startServer()
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        quitting = true
        if let server = server, server.isRunning {
            server.terminate()
        }
    }

    func buildWindow() {
        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "copy")
        webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self
        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1340, height: 900),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "Claude Chrome"
        window.minSize = NSSize(width: 720, height: 480)
        window.contentView = webView
        window.delegate = self
        if !window.setFrameUsingName("ClaudeChromeMain") {
            window.center()
        }
        window.setFrameAutosaveName("ClaudeChromeMain")
        window.makeKeyAndOrderFront(nil)
        webView.loadHTMLString(loadingPage, baseURL: nil)
    }

    func buildMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        main.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Обновить", action: #selector(reload), keyEquivalent: "r")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Скрыть Claude Chrome", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(withTitle: "Завершить Claude Chrome", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        let editItem = NSMenuItem()
        main.addItem(editItem)
        let editMenu = NSMenu(title: "Правка")
        editMenu.addItem(withTitle: "Копировать", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Вставить", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Выделить все", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        let windowItem = NSMenuItem()
        main.addItem(windowItem)
        let windowMenu = NSMenu(title: "Окно")
        windowMenu.addItem(withTitle: "Свернуть", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windowMenu.addItem(withTitle: "Закрыть", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        windowItem.submenu = windowMenu
        NSApp.mainMenu = main
        NSApp.windowsMenu = windowMenu
    }

    @objc func reload() {
        if serverURL != nil {
            webView.reload()
        }
    }

    func scriptPath() -> String? {
        return Bundle.main.path(forResource: "claude-chrome", ofType: nil)
    }

    func startServer() {
        guard let script = scriptPath() else {
            showError("В приложении нет скрипта claude-chrome, пересобери его через macos/build.sh")
            return
        }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        process.arguments = ["python3", "-I", script, "ui", "--no-open", "--port", "0"]
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        env.removeValue(forKey: "CLAUDE_CONFIG_DIR")
        process.environment = env
        let out = Pipe()
        let err = Pipe()
        process.standardOutput = out
        process.standardError = err
        process.standardInput = FileHandle.nullDevice
        out.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty, let text = String(data: data, encoding: .utf8) else { return }
            DispatchQueue.main.async { self?.consume(text) }
        }
        err.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty, let text = String(data: data, encoding: .utf8) else { return }
            DispatchQueue.main.async { self?.errors += text }
        }
        process.terminationHandler = { [weak self] proc in
            let status = proc.terminationStatus
            DispatchQueue.main.async { self?.serverExited(status) }
        }
        do {
            try process.run()
            server = process
        } catch {
            showError("Не получилось запустить python3: \(error.localizedDescription)")
        }
    }

    func consume(_ text: String) {
        output += text
        guard serverURL == nil,
              let range = output.range(of: "http://127\\.0\\.0\\.1:[0-9]+/", options: .regularExpression),
              let url = URL(string: String(output[range])) else { return }
        serverURL = url
        webView.load(URLRequest(url: url))
    }

    func serverExited(_ status: Int32) {
        if quitting { return }
        let details = errors.trimmingCharacters(in: .whitespacesAndNewlines)
        showError("Сервер claude-chrome остановился с кодом \(status)" + (details.isEmpty ? "" : "\n\n" + details))
    }

    func showError(_ message: String) {
        let alert = NSAlert()
        alert.messageText = "Claude Chrome не запустился"
        alert.informativeText = message
        alert.alertStyle = .critical
        alert.addButton(withTitle: "Закрыть")
        alert.runModal()
        NSApp.terminate(nil)
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let url = navigationAction.request.url
        if url?.scheme == "about" || (url?.host == "127.0.0.1" && url?.port == serverURL?.port) {
            decisionHandler(.allow)
        } else {
            decisionHandler(.cancel)
        }
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "copy", let text = message.body as? String else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
