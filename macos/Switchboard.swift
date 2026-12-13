import AppKit
import ServiceManagement
import WebKit

let loadingPage = """
<!doctype html><html><head><meta charset="utf-8"><style>
body { margin: 0; height: 100vh; display: grid; place-items: center; font: 14px system-ui; color: #6d6c66; background: #f5f5f2; }
@media (prefers-color-scheme: dark) { body { background: #151514; color: #a2a19a; } }
</style></head><body>Запускаю</body></html>
"""

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, NSMenuDelegate, WKNavigationDelegate, WKScriptMessageHandler {
    var window: NSWindow!
    var webView: WKWebView!
    var server: Process?
    var output = ""
    var errors = ""
    var serverURL: URL?
    var pendingTab: String?
    var quitting = false
    var loginLaunch = false
    var statusItem: NSStatusItem!
    let healthItem = NSMenuItem(title: "Запускаю", action: nil, keyEquivalent: "")
    let detailItem = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    var restartItem: NSMenuItem!
    var logItem: NSMenuItem!
    var loginItem: NSMenuItem!
    var bridgeFound = false
    var bridgeLog = false
    var checking = false
    var restarting = false
    let accountsMenu = NSMenu()
    var accountsItem: NSMenuItem!

    func applicationWillFinishLaunching(_ notification: Notification) {
        if let event = NSAppleEventManager.shared().currentAppleEvent,
           event.eventID == AEEventID(kAEOpenApplication),
           event.paramDescriptor(forKeyword: AEKeyword(keyAEPropData))?.enumCodeValue == OSType(keyAELaunchedAsLogInItem) {
            loginLaunch = true
            NSApp.setActivationPolicy(.accessory)
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMenu()
        buildStatusItem()
        buildWindow()
        startServer()
        if !loginLaunch {
            showWindow(tab: nil)
        }
        let timer = Timer(timeInterval: 15, target: self, selector: #selector(refreshHealth), userInfo: nil, repeats: true)
        RunLoop.main.add(timer, forMode: .common)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return false
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showWindow(tab: nil)
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        quitting = true
        if let server = server, server.isRunning {
            server.terminate()
        }
    }

    func windowWillClose(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
    }

    func buildWindow() {
        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "copy")
        config.userContentController.add(self, name: "pickFolder")
        webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self
        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1340, height: 900),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "Claude Switchboard"
        window.minSize = NSSize(width: 720, height: 480)
        window.contentView = webView
        window.delegate = self
        window.isReleasedWhenClosed = false
        if !window.setFrameUsingName("SwitchboardMain") {
            window.center()
        }
        window.setFrameAutosaveName("SwitchboardMain")
        webView.loadHTMLString(loadingPage, baseURL: nil)
    }

    func showWindow(tab: String?) {
        NSApp.setActivationPolicy(.regular)
        window.makeKeyAndOrderFront(nil)
        window.orderFrontRegardless()
        DispatchQueue.main.async { [weak self] in
            if #available(macOS 14.0, *) {
                NSApp.activate()
            } else {
                NSApp.activate(ignoringOtherApps: true)
            }
            self?.window.makeKeyAndOrderFront(nil)
        }
        guard let tab = tab else { return }
        if serverURL == nil {
            pendingTab = tab
        } else {
            webView.evaluateJavaScript("location.hash = '\(tab)'", completionHandler: nil)
        }
    }

    func buildMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        main.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Обновить", action: #selector(reload), keyEquivalent: "r")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Скрыть Claude Switchboard", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(withTitle: "Завершить Claude Switchboard", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        let editItem = NSMenuItem()
        main.addItem(editItem)
        let editMenu = NSMenu(title: "Правка")
        editMenu.addItem(withTitle: "Копировать", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Вставить", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Выделить все", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        let viewItem = NSMenuItem()
        main.addItem(viewItem)
        let viewMenu = NSMenu(title: "Вид")
        viewMenu.addItem(withTitle: "Браузеры Chrome", action: #selector(openBrowsers), keyEquivalent: "1")
        viewMenu.addItem(withTitle: "Аккаунты Claude", action: #selector(openAccounts), keyEquivalent: "2")
        viewMenu.addItem(withTitle: "Мост с Codex", action: #selector(openBridge), keyEquivalent: "3")
        viewItem.submenu = viewMenu
        let windowItem = NSMenuItem()
        main.addItem(windowItem)
        let windowMenu = NSMenu(title: "Окно")
        windowMenu.addItem(withTitle: "Свернуть", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windowMenu.addItem(withTitle: "Закрыть", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        windowItem.submenu = windowMenu
        NSApp.mainMenu = main
        NSApp.windowsMenu = windowMenu
    }

    func buildStatusItem() {
        UserDefaults.standard.register(defaults: ["NSStatusItem Preferred Position SwitchboardBridge": 520])
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        statusItem.autosaveName = "SwitchboardBridge"
        let menu = NSMenu()
        menu.delegate = self
        menu.autoenablesItems = false
        healthItem.isEnabled = false
        detailItem.isEnabled = false
        detailItem.isHidden = true
        menu.addItem(healthItem)
        menu.addItem(detailItem)
        menu.addItem(.separator())
        let browsers = NSMenuItem(title: "Браузеры Chrome", action: #selector(openBrowsers), keyEquivalent: "")
        browsers.target = self
        menu.addItem(browsers)
        let bridge = NSMenuItem(title: "Переписка через мост", action: #selector(openBridge), keyEquivalent: "")
        bridge.target = self
        menu.addItem(bridge)
        menu.addItem(.separator())
        accountsItem = NSMenuItem(title: "Аккаунт в терминале", action: nil, keyEquivalent: "")
        accountsMenu.autoenablesItems = false
        accountsItem.submenu = accountsMenu
        menu.addItem(accountsItem)
        fillAccounts(nil)
        menu.addItem(.separator())
        restartItem = NSMenuItem(title: "Перезапустить мост", action: #selector(restartBridge), keyEquivalent: "")
        restartItem.target = self
        menu.addItem(restartItem)
        logItem = NSMenuItem(title: "Открыть журнал ошибок моста", action: #selector(openLog), keyEquivalent: "")
        logItem.target = self
        menu.addItem(logItem)
        menu.addItem(.separator())
        loginItem = NSMenuItem(title: "Запускать при входе в систему", action: #selector(toggleLogin), keyEquivalent: "")
        loginItem.target = self
        menu.addItem(loginItem)
        let quit = NSMenuItem(title: "Завершить Claude Switchboard", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        menu.addItem(quit)
        statusItem.menu = menu
        show("Запускаю", detail: "", symbol: "link")
        updateItems()
    }

    func menuWillOpen(_ menu: NSMenu) {
        updateLoginItem()
        refreshHealth()
        refreshAccounts()
    }

    func refreshAccounts() {
        guard serverURL != nil else { return }
        call("/api/accounts", post: false) { [weak self] result, _ in
            self?.fillAccounts(result)
        }
    }

    func fillAccounts(_ state: [String: Any]?) {
        accountsMenu.removeAllItems()
        let accounts = state?["accounts"] as? [[String: Any]] ?? []
        for account in accounts {
            let name = account["name"] as? String ?? ""
            let email = account["email"] as? String ?? ""
            let item = NSMenuItem(title: email.isEmpty ? name : "\(name)   \(email)", action: #selector(useAccount(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = name
            item.state = account["active"] as? Bool == true ? .on : .off
            item.isEnabled = account["logged_in"] as? Bool == true
            accountsMenu.addItem(item)
        }
        if accounts.isEmpty {
            let empty = NSMenuItem(title: state == nil ? "Загружаю" : "Аккаунтов нет", action: nil, keyEquivalent: "")
            empty.isEnabled = false
            accountsMenu.addItem(empty)
        }
        accountsMenu.addItem(.separator())
        let open = NSMenuItem(title: "Все аккаунты", action: #selector(openAccounts), keyEquivalent: "")
        open.target = self
        accountsMenu.addItem(open)
        if let active = accounts.first(where: { $0["active"] as? Bool == true })?["name"] as? String {
            accountsItem.title = "Аккаунт в терминале → \(active)"
        } else {
            accountsItem.title = "Аккаунт в терминале"
        }
    }

    @objc func useAccount(_ sender: NSMenuItem) {
        guard let name = sender.representedObject as? String else { return }
        call("/api/accounts/use", post: true, body: ["name": name]) { [weak self] _, error in
            guard let self = self else { return }
            if let error = error {
                self.alert("Аккаунт не переключился", error)
            }
            self.refreshAccounts()
            self.webView.evaluateJavaScript("window.refreshAccounts && window.refreshAccounts()", completionHandler: nil)
        }
    }

    @objc func openAccounts() {
        showWindow(tab: "accounts")
    }

    func updateItems() {
        restartItem.isEnabled = bridgeFound && !restarting && serverURL != nil
        logItem.isEnabled = bridgeLog && serverURL != nil
    }

    func updateLoginItem() {
        loginItem.state = SMAppService.mainApp.status == .enabled ? .on : .off
    }

    func show(_ title: String, detail: String, symbol: String) {
        healthItem.title = title
        detailItem.title = detail
        detailItem.isHidden = detail.isEmpty
        let image = NSImage(systemSymbolName: symbol, accessibilityDescription: title)
        image?.isTemplate = true
        statusItem.button?.image = image
        statusItem.button?.toolTip = detail.isEmpty ? title : title + "\n" + detail
        statusItem.button?.setAccessibilityLabel(title)
    }

    func call(_ path: String, post: Bool, body: [String: Any] = [:], done: @escaping ([String: Any]?, String?) -> Void) {
        guard let base = serverURL, let url = URL(string: path, relativeTo: base) else {
            done(nil, "Claude Switchboard еще запускается")
            return
        }
        var request = URLRequest(url: url)
        request.timeoutInterval = post ? 45 : 20
        request.setValue("1", forHTTPHeaderField: "X-Switchboard")
        if post {
            request.httpMethod = "POST"
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = (try? JSONSerialization.data(withJSONObject: body)) ?? Data("{}".utf8)
        }
        URLSession.shared.dataTask(with: request) { data, response, error in
            var object: [String: Any]?
            if let data = data {
                object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            }
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            var message: String?
            if let error = error {
                message = error.localizedDescription
            } else if status != 200 {
                message = (object?["error"] as? String) ?? "Ошибка \(status)"
            }
            DispatchQueue.main.async { done(object, message) }
        }.resume()
    }

    @objc func refreshHealth() {
        guard serverURL != nil, !checking, !restarting else { return }
        checking = true
        call("/api/bridge/health", post: false) { [weak self] health, error in
            guard let self = self else { return }
            self.checking = false
            if self.restarting { return }
            guard let health = health, error == nil else {
                self.show("Claude Switchboard не отвечает", detail: error ?? "", symbol: "exclamationmark.circle")
                return
            }
            self.applyHealth(health)
        }
    }

    func applyHealth(_ health: [String: Any]) {
        let found = health["found"] as? Bool ?? false
        let running = health["running"] as? Bool ?? false
        let paused = health["paused"] as? Int ?? 0
        bridgeFound = found
        bridgeLog = health["log"] as? Bool ?? false
        let title = health["title"] as? String ?? ""
        let detail = health["detail"] as? String ?? ""
        let symbol = !found ? "link" : !running ? "exclamationmark.circle" : paused > 0 ? "exclamationmark.bubble" : "link"
        show(title, detail: detail, symbol: symbol)
        updateItems()
    }

    @objc func openBrowsers() {
        showWindow(tab: "browsers")
    }

    @objc func openBridge() {
        showWindow(tab: "bridge")
    }

    @objc func restartBridge() {
        guard !restarting else { return }
        restarting = true
        updateItems()
        show("Мост перезапускается", detail: "", symbol: "arrow.clockwise")
        call("/api/bridge/restart", post: true) { [weak self] result, error in
            guard let self = self else { return }
            self.restarting = false
            self.updateItems()
            if let error = error {
                self.alert("Мост не перезапустился", error)
            } else if result?["warn"] as? Bool == true {
                self.alert("Перезапуск моста", result?["message"] as? String ?? "")
            }
            self.webView.evaluateJavaScript("window.refreshBridge && window.refreshBridge()", completionHandler: nil)
            self.refreshHealth()
        }
    }

    @objc func openLog() {
        call("/api/bridge/log", post: true) { [weak self] _, error in
            if let error = error {
                self?.alert("Журнал ошибок моста", error)
            }
        }
    }

    @objc func toggleLogin() {
        let service = SMAppService.mainApp
        do {
            if service.status == .enabled {
                try service.unregister()
            } else {
                try service.register()
            }
        } catch {
            alert("Не получилось изменить запуск при входе", error.localizedDescription)
        }
        if service.status == .requiresApproval {
            SMAppService.openSystemSettingsLoginItems()
        }
        updateLoginItem()
    }

    func alert(_ title: String, _ text: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = text
        alert.alertStyle = .warning
        alert.addButton(withTitle: "Понятно")
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }

    @objc func reload() {
        if serverURL != nil {
            webView.reload()
        }
    }

    func scriptPath() -> String? {
        return Bundle.main.path(forResource: "switchboard", ofType: nil)
    }

    func runQuiet(_ path: String, _ args: [String]) -> Int32? {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: path)
        process.arguments = args
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        process.standardInput = FileHandle.nullDevice
        do {
            try process.run()
        } catch {
            return nil
        }
        let deadline = Date().addingTimeInterval(10)
        while process.isRunning && Date() < deadline {
            usleep(20000)
        }
        if process.isRunning {
            process.terminate()
            return nil
        }
        return process.terminationStatus
    }

    func pythonWorks(_ path: String) -> Bool {
        guard FileManager.default.isExecutableFile(atPath: path) else { return false }
        return runQuiet(path, ["-I", "-c", "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)"]) == 0
    }

    func findPython() -> String? {
        if let forced = ProcessInfo.processInfo.environment["SWITCHBOARD_PYTHON"], !forced.isEmpty {
            return pythonWorks(forced) ? forced : nil
        }
        var candidates = [
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
        ]
        if runQuiet("/usr/bin/xcode-select", ["-p"]) == 0 {
            candidates.append("/usr/bin/python3")
        }
        return candidates.first { pythonWorks($0) }
    }

    func askForPython() {
        let alert = NSAlert()
        alert.messageText = "Нужен Python 3.9 или новее"
        alert.informativeText = "Claude Switchboard работает на Python, а на этом Mac его нет. Проще всего поставить инструменты командной строки Apple, это займет несколько минут. Потом открой Claude Switchboard снова"
        alert.addButton(withTitle: "Поставить")
        alert.addButton(withTitle: "Закрыть")
        NSApp.activate(ignoringOtherApps: true)
        if alert.runModal() == .alertFirstButtonReturn {
            let install = Process()
            install.executableURL = URL(fileURLWithPath: "/usr/bin/xcode-select")
            install.arguments = ["--install"]
            try? install.run()
        }
        NSApp.terminate(nil)
    }

    func startServer() {
        guard let script = scriptPath() else {
            fatal("В приложении нет скрипта switchboard, пересобери его через macos/build.sh")
            return
        }
        guard let python = findPython() else {
            askForPython()
            return
        }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = ["-I", script, "ui", "--no-open", "--port", "0"]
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
            fatal("Не получилось запустить \(python): \(error.localizedDescription)")
        }
    }

    func consume(_ text: String) {
        output += text
        guard serverURL == nil,
              let range = output.range(of: "http://127\\.0\\.0\\.1:[0-9]+/", options: .regularExpression),
              let url = URL(string: String(output[range])) else { return }
        serverURL = url
        var page = url.absoluteString
        if let tab = pendingTab {
            page += "#" + tab
            pendingTab = nil
        }
        if let target = URL(string: page) {
            webView.load(URLRequest(url: target))
        }
        updateItems()
        refreshHealth()
        refreshAccounts()
    }

    func serverExited(_ status: Int32) {
        if quitting { return }
        let details = errors.trimmingCharacters(in: .whitespacesAndNewlines)
        fatal("Сервер switchboard остановился с кодом \(status)" + (details.isEmpty ? "" : "\n\n" + details))
    }

    func fatal(_ message: String) {
        let alert = NSAlert()
        alert.messageText = "Claude Switchboard не запустился"
        alert.informativeText = message
        alert.alertStyle = .critical
        alert.addButton(withTitle: "Закрыть")
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
        NSApp.terminate(nil)
    }

    func pickFolder(for name: String) {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.canCreateDirectories = false
        panel.prompt = "Привязать"
        panel.message = "В этой папке и глубже claude будет открываться в аккаунте \(name)"
        panel.directoryURL = FileManager.default.homeDirectoryForCurrentUser
        panel.beginSheetModal(for: window) { [weak self] response in
            guard response == .OK, let url = panel.url,
                  let data = try? JSONSerialization.data(withJSONObject: [name, url.path]),
                  let args = String(data: data, encoding: .utf8) else { return }
            self?.webView.evaluateJavaScript("window.folderPicked(...\(args))", completionHandler: nil)
        }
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
        if message.name == "pickFolder", let name = message.body as? String {
            pickFolder(for: name)
            return
        }
        guard message.name == "copy", let text = message.body as? String else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
