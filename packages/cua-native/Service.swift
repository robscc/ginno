import Cocoa

struct Request: Decodable {
  let id: String
  let method: String
  let pid: Int32?
  let generation: String?
  let scopes: Set<String>?
  let action: Action?
  let ticket: String?
}

@MainActor final class Service {
  let feedback = Feedback()
  var choices = [Selection]()
  var selected: Selection?
  var scopes = Set<String>()
  var captureID: CGWindowID?
  var refs = [String: Node]()
  var pending: Ticket?
  var dispatchedArea: Node?

  func clear() {
    feedback.hide()
    choices = []
    selected = nil
    dispatchedArea = nil
    scopes = []
    captureID = nil
    refs = [:]
    pending = nil
  }
  func check(_ window: Selection, _ action: Action) throws -> (Node, String) {
    guard scopes.contains(action.op == "fill" ? "fill" : "act"), let saved = refs[action.ref] else {
      throw Denied("STALE_REFERENCE")
    }
    var found = [Node]()
    _ = try window.walk { node, _ in if node.matches(saved) { found.append(node) } }
    guard found.count == 1, let node = found.first, let rect = node.rect,
      window.rect.contains(rect),
      node.element.read("AXEnabled") as? Bool == true
    else { throw Denied("STALE_REFERENCE") }
    let e = node.element
    let command: String
    var empty = false
    if action.op == "fill" {
      var writable = DarwinBoolean(false)
      guard node.role == "AXTextField",
        ["AXSearchField", "AXStandardTextField"].contains(node.labels[1]),
        AXUIElementIsAttributeSettable(e, "AXValue" as CFString, &writable) == .success,
        writable.boolValue
      else { throw Denied("FIELD_BLOCKED") }
      command = "AXValue"
    } else {
      command =
        action.op == "up"
        ? "AXScrollUpByPage" : action.op == "down" ? "AXScrollDownByPage" : "AXPress"
      var names: CFArray?
      guard AXUIElementCopyActionNames(e, &names) == .success,
        (names as? [String])?.contains(command) == true
      else { throw Denied("UNSUPPORTED") }
    }
    try window.validate()
    guard e.belongs(window.pid), e.frame == node.rect,
      e.read("AXWindow").map({ CFEqual($0, window.window) }) == true,
      try e.label("AXSubrole") == node.labels[1], AXIsProcessTrusted()
    else { throw Denied("STALE_REFERENCE") }
    if action.op == "fill" { empty = e.read("AXValue") as? String == "" }
    let focused = e.read("AXFocused") as? Bool
    guard AXIsProcessTrusted() else { throw Denied("AX_DENIED") }
    let idle =
      [
        CGEventType.keyDown, .keyUp, .flagsChanged, .mouseMoved, .leftMouseDown, .leftMouseDragged,
        .rightMouseDown, .scrollWheel,
      ].map {
        CGEventSource.secondsSinceLastEventType(.hidSystemState, eventType: $0)
      }.min() ?? 0
    try action.check(
      role: node.role, focused: focused, empty: empty, idle: idle)
    return (node, command)
  }
  func handle(_ r: Request) async throws -> Object {
    let previous = pending
    pending = nil
    switch r.method {
    case "preflight":
      return ["ax": AXIsProcessTrusted(), "screen": CGPreflightScreenCaptureAccess()]
    case "release":
      clear()
      return ["released": true]
    case "cancel":
      feedback.hide()
      return ["cancelled": previous != nil]
    case "select":
      clear()
      let pid: pid_t
      if let requested = r.pid {
        guard requested > 1 else { throw Denied("BAD_PID") }
        pid = requested
      } else {
        let visible = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.TextEdit")
          .filter { !$0.isTerminated && !$0.isHidden && $0.activationPolicy == .regular }
        pid = try uniqueTextEditPID(visible.map(\.processIdentifier))
      }
      // Selection.choose verifies executable path and signing identity before AX access.
      choices = try Selection.choose(pid)
      return ["windows": choices.map(\.descriptor)]
    case "authorize":
      guard let w = choices.first(where: { $0.generation == r.generation }), let allowed = r.scopes,
        allowed.contains("observe"), allowed.isSubset(of: ["observe", "act", "fill", "capture"])
      else { throw Denied("NO_GRANT") }
      clear()
      try w.validate()
      if allowed.contains("capture") { captureID = try await w.captureTarget().windowID }
      try w.validate()
      selected = w
      scopes = allowed
      return w.descriptor
    default: break
    }
    guard let w = selected, w.generation == r.generation else { throw Denied("NO_GRANT") }
    try w.validate()
    switch r.method {
    case "observe":
      refs = [:]
      var nodes = [Object]()
      _ = try w.walk { node, depth in
        let ref = UUID().uuidString
        refs[ref] = node
        var item: Object = ["ref": ref, "depth": depth, "role": node.role]
        if node.role == "AXScrollArea",
          let bar = node.element.read("AXVerticalScrollBar"),
          CFGetTypeID(bar) == AXUIElementGetTypeID() {
          let control = bar as! AXUIElement
          if control.belongs(w.pid), control.read("AXRole") as? String == "AXScrollBar",
            control.read("AXWindow").map({ CFEqual($0, w.window) }) == true,
            let value = control.read("AXValue") as? Double, (0...1).contains(value) {
            item["position"] = value
            item["sameArea"] = dispatchedArea.map { node.matches($0) } ?? false
          }
        }
        nodes.append(item)
      }
      try w.validate()
      dispatchedArea = nil
      return ["nodes": nodes]
    case "capture":
      guard let id = captureID else { throw Denied("CAPTURE_DENIED") }
      return try await w.screenshot(id)
    case "prepare":
      guard let action = r.action else { throw Denied("BAD_ACTION") }
      let (node, _) = try check(w, action)
      guard let rect = node.rect else { throw Denied("STALE_REFERENCE") }
      try feedback.show(w.rect, rect)
      let ticket = Ticket(action: action, expires: ProcessInfo.processInfo.systemUptime + 2)
      pending = ticket
      return ["ticket": ticket.id, "op": action.op, "ref": action.ref]
    case "dispatch":
      guard let ticket = previous else { throw Denied("STALE_PREPARE") }
      let action = try ticket.consume(r.ticket, now: ProcessInfo.processInfo.systemUptime)
      let (node, command) = try check(w, action)
      refs = [:]
      _ = try ticket.consume(r.ticket, now: ProcessInfo.processInfo.systemUptime)
      let status: AXError
      if let text = action.text {
        status = AXUIElementSetAttributeValue(node.element, command as CFString, text as CFString)
      } else {
        status = AXUIElementPerformAction(node.element, command as CFString)
      }
      dispatchedArea = node.role == "AXScrollArea" ? node : nil
      if status != .success { clear() }
      return ["ticket": ticket.id, "status": status == .success ? "dispatched" : "unknown"]
    default: throw Denied("BAD_METHOD")
    }
  }
}

func readFrame() -> Data? {
  var data = Data()
  while data.count < 8192 {
    let byte = getchar()
    if byte == EOF { return nil }
    if byte == 10 { return data }
    data.append(UInt8(byte))
  }
  return nil
}

@main struct Helper {
  @MainActor static func main() throws {
    let parent = getppid()
    do { try authenticate(parent) } catch { exit(77) }
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    let service = Service()
    Task { @MainActor in
      while let data = await Task.detached(operation: readFrame).value {
        guard getppid() == parent,
          let request = try? JSONDecoder().decode(Request.self, from: data),
          UUID(uuidString: request.id) != nil
        else { exit(64) }
        var reply: Object = ["id": request.id, "pid": getpid()]
        do { reply["result"] = try await service.handle(request) } catch {
          service.clear()
          reply["error"] = (error as? Denied)?.code ?? "NATIVE_ERROR"
        }
        guard var frame = try? JSONSerialization.data(withJSONObject: reply),
          frame.count < 2_097_152
        else { exit(65) }
        frame.append(10)
        FileHandle.standardOutput.write(frame)
      }
      exit(0)
    }
    app.run()
  }
}
