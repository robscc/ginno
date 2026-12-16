import Cocoa
import ScreenCaptureKit

extension AXUIElement {
  func read(_ key: String) -> CFTypeRef? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(self, key as CFString, &value) == .success else {
      return nil
    }
    return value
  }
  func label(_ key: String) throws -> String {
    var value: CFTypeRef?
    switch AXUIElementCopyAttributeValue(self, key as CFString, &value) {
    case .attributeUnsupported, .noValue: return ""
    case .success:
      guard let text = value as? String else { throw Denied("AX_READ") }
      return text
    default: throw Denied("AX_READ")
    }
  }
  func list(_ key: String, limit: Int) throws -> [AXUIElement] {
    var count = 0
    let status = AXUIElementGetAttributeValueCount(self, key as CFString, &count)
    if status == .attributeUnsupported || status == .noValue { return [] }
    guard status == .success, count <= limit else { throw Denied("TREE_LIMIT") }
    if count == 0 { return [] }
    var values: CFArray?
    guard AXUIElementCopyAttributeValues(self, key as CFString, 0, count, &values) == .success,
      let children = values as? [AXUIElement], children.count == count
    else { throw Denied("AX_READ") }
    return children
  }
  func belongs(_ pid: pid_t) -> Bool {
    var owner: pid_t = 0
    return AXUIElementGetPid(self, &owner) == .success && owner == pid
  }
  var frame: CGRect? {
    var point = CGPoint.zero
    var size = CGSize.zero
    guard let p = read("AXPosition"), let s = read("AXSize"),
      CFGetTypeID(p) == AXValueGetTypeID(), CFGetTypeID(s) == AXValueGetTypeID(),
      AXValueGetValue(p as! AXValue, .cgPoint, &point),
      AXValueGetValue(s as! AXValue, .cgSize, &size), point.x.isFinite, point.y.isFinite,
      (1...32000).contains(size.width), (1...32000).contains(size.height)
    else { return nil }
    return CGRect(origin: point, size: size)
  }
}

struct Node {
  let element: AXUIElement
  let labels: [String]
  let rect: CGRect?
  var role: String { labels[0] }
  func matches(_ other: Node) -> Bool {
    CFEqual(element, other.element) && labels == other.labels && rect == other.rect
  }
}

struct Selection {
  let pid: pid_t
  let app: [String: String]
  let window: AXUIElement
  let rect: CGRect
  var title: String?
  let generation = UUID().uuidString
  var descriptor: Object {
    [
      "app": app, "generation": generation,
      "bounds": [rect.minX, rect.minY, rect.width, rect.height],
    ]
  }
  static func windows(_ pid: pid_t) throws -> [AXUIElement] {
    guard AXIsProcessTrusted() else { throw Denied("AX_DENIED") }
    let root = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(root, 0.35)
    return try root.list("AXWindows", limit: 64)
  }
  static func choose(_ pid: pid_t) throws -> [Selection] {
    let app = try identity(pid)
    return try windows(pid).compactMap { w in
      guard w.belongs(pid), w.read("AXSubrole") as? String == "AXStandardWindow",
        w.read("AXMinimized") as? Bool == false, let rect = w.frame
      else { return nil }
      return Selection(pid: pid, app: app, window: w, rect: rect, title: try w.label("AXTitle"))
    }
  }
  func validate() throws {
    guard try identity(pid) == app, try Self.windows(pid).contains(where: { CFEqual($0, window) }),
      window.belongs(pid), window.frame == rect, window.read("AXMinimized") as? Bool == false,
      window.read("AXSubrole") as? String == "AXStandardWindow",
      try title == nil || window.label("AXTitle") == title
    else { throw Denied("WINDOW_CHANGED") }
  }
  func walk(_ visit: (Node, Int) -> Void) throws -> Bool {
    var count = 0
    var clean = true
    func scan(_ e: AXUIElement, depth: Int) throws {
      count += 1
      guard depth <= 16, count <= 256 else { throw Denied("TREE_LIMIT") }
      guard e.belongs(pid), depth == 0 || e.read("AXWindow").map({ CFEqual($0, window) }) == true,
        let role = e.read("AXRole") as? String
      else { throw Denied("AX_READ") }
      let kind = [role, try e.label("AXSubrole")]
      guard !sensitive(kind) else {
        clean = false
        return
      }
      let labels =
        kind
        + (try ["AXTitle", "AXDescription", "AXIdentifier", "AXPlaceholderValue"].map {
          try e.label($0)
        })
      guard labels.allSatisfy({ $0.utf8.count <= 2048 }), !sensitive(labels) else {
        clean = false
        return
      }
      visit(Node(element: e, labels: labels, rect: e.frame), depth)
      for child in try e.list("AXChildren", limit: 256 - count) {
        try scan(child, depth: depth + 1)
      }
    }
    try scan(window, depth: 0)
    return clean
  }
  func captureTarget() async throws -> SCWindow {
    guard CGPreflightScreenCaptureAccess(), let title, !title.isEmpty else {
      throw Denied("CAPTURE_DENIED")
    }
    let content = try await SCShareableContent.excludingDesktopWindows(
      true, onScreenWindowsOnly: true)
    let matches = content.windows.filter {
      $0.owningApplication?.processID == pid && $0.windowLayer == 0 && $0.frame == rect
    }
    guard matches.count == 1, let target = matches.first, target.title == title,
      try Self.windows(pid).filter({ $0.frame == rect }).count == 1
    else { throw Denied("AMBIGUOUS_WINDOW") }
    return target
  }
  func screenshot(_ id: CGWindowID) async throws -> Object {
    let target = try await captureTarget()
    guard target.windowID == id, try walk({ _, _ in }), CGPreflightScreenCaptureAccess() else {
      throw Denied("CAPTURE_BLOCKED")
    }
    let config = SCStreamConfiguration()
    let scale = min(1, 1280 / max(rect.width, rect.height))
    config.width = max(1, Int(rect.width * scale))
    config.height = max(1, Int(rect.height * scale))
    config.showsCursor = false
    config.ignoreShadowsSingleWindow = true
    let image = try await SCScreenshotManager.captureImage(
      contentFilter: SCContentFilter(desktopIndependentWindow: target), configuration: config)
    guard try await captureTarget().windowID == id, try walk({ _, _ in }),
      CGPreflightScreenCaptureAccess(),
      let data = NSBitmapImageRep(cgImage: image).representation(using: .png, properties: [:]),
      data.count <= 1_500_000
    else { throw Denied("CAPTURE_BLOCKED") }
    try validate()
    return ["png": data.base64EncodedString(), "width": image.width, "height": image.height]
  }
}
