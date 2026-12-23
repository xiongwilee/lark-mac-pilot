import AppKit
import ScreenCaptureKit
import ImageIO

struct Window: Codable, Equatable {
    let id: UInt32
    let pid: Int32
    let app: String
    let title: String

    init?(_ w: SCWindow) {
        guard let owner = w.owningApplication, w.windowLayer == 0,
              w.isOnScreen, w.frame.width >= 160, w.frame.height >= 120,
              owner.bundleIdentifier != "com.apple.WindowManager",
              owner.bundleIdentifier != "com.apple.dock" else { return nil }
        id = w.windowID
        pid = owner.processID
        app = owner.applicationName
        title = w.title ?? ""
    }
}

@main struct Capture {
    @MainActor static func main() async {
        _ = NSApplication.shared
        let args = CommandLine.arguments
        guard args.count == 2, let uuid = UUID(uuidString: args[1]) else {
            if !CGPreflightScreenCaptureAccess() { _ = CGRequestScreenCaptureAccess() }
            return
        }
        let dir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".mac-pilot/" + uuid.uuidString)
        func report(_ value: String) {
            try? value.write(to: dir.appendingPathComponent("status"), atomically: true, encoding: .utf8)
        }
        guard CGPreflightScreenCaptureAccess() else { report("permission"); return }
        do {
            let list = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
            let request = dir.appendingPathComponent("target.json")
            if !FileManager.default.fileExists(atPath: request.path) {
                let windows = list.windows.compactMap(Window.init)
                try JSONEncoder().encode(windows).write(to: dir.appendingPathComponent("list.json"))
            } else {
                let data = try Data(contentsOf: request)
                let filter: SCContentFilter
                let target: Window?
                let size: CGSize
                if (try? JSONDecoder().decode(String.self, from: data)) == "main-display" {
                    guard let display = list.displays.first(where: { $0.displayID == CGMainDisplayID() }) else {
                        report("changed"); return
                    }
                    target = nil
                    filter = SCContentFilter(display: display, excludingWindows: [])
                    size = display.frame.size
                } else {
                    let selected = try JSONDecoder().decode(Window.self, from: data)
                    guard let w = list.windows.first(where: { Window($0) == selected }) else {
                        report("changed"); return
                    }
                    target = selected
                    filter = SCContentFilter(desktopIndependentWindow: w)
                    size = w.frame.size
                }
                let config = SCStreamConfiguration()
                let scale = min(Double(filter.pointPixelScale), 4096 / max(size.width,size.height))
                config.width = Int(size.width * scale)
                config.height = Int(size.height * scale)
                config.showsCursor = false
                config.ignoreShadowsSingleWindow = true
                config.includeChildWindows = target == nil
                let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
                if let target {
                    let after = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
                    guard after.windows.contains(where: { Window($0) == target }) else {
                        report("changed"); return
                    }
                }
                let url = dir.appendingPathComponent("shot.png")
                guard let dest = CGImageDestinationCreateWithURL(url as CFURL,"public.png" as CFString,1,nil) else {report("error");return}
                CGImageDestinationAddImage(dest,image,nil)
                guard CGImageDestinationFinalize(dest) else { report("error");return }
            }
            report("ok")
        } catch { report("error") }
    }
}
