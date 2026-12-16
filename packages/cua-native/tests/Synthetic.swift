import Foundation

@main struct Synthetic {
  static func blocked(_ expected: String, _ body: () throws -> Void) {
    do {
      try body()
      fatalError("accepted \(expected)")
    } catch let e as Denied { precondition(e.code == expected) } catch {
      fatalError("unexpected failure")
    }
  }
  static func main() throws {
    let chosen = try uniqueTextEditPID([42])
    precondition(chosen == 42)
    blocked("NO_APP") { _ = try uniqueTextEditPID([]) }
    blocked("MULTIPLE_APPS") { _ = try uniqueTextEditPID([42, 43]) }
    let tree = [
      ["AXWindow", "Example"], ["AXButton", "OK"], ["AXTextField", "AXSecureTextField"],
      ["AXTextField", "Pass_word"], ["AXGroup", "验证码"], ["AXTextField", "AXSearchField"],
    ]
    precondition(tree.filter { !sensitive($0) }.count == 3)
    let fill = Action(op: "fill", ref: "a", text: "Example")
    try fill.check(role: "AXTextField", focused: false, empty: true, idle: 1)
    for focused: Bool? in [true, nil] {
      blocked("FIELD_BLOCKED") {
        try fill.check(role: "AXTextField", focused: focused, empty: true, idle: 2)
      }
    }
    blocked("FIELD_BLOCKED") {
      try fill.check(role: "AXTextField", focused: false, empty: false, idle: 3)
    }
    blocked("USER_ACTIVE") {
      try fill.check(role: "AXTextField", focused: false, empty: true, idle: 0.1)
    }
    blocked("UNSUPPORTED") {
      try Action(op: "invoke", ref: "b", text: nil).check(
        role: "AXTextField", focused: false, empty: true, idle: 2)
    }
    let ticket = Ticket(action: fill, expires: 2)
    let original = try ticket.consume(ticket.id, now: 1)
    precondition(original == fill)
    blocked("STALE_PREPARE") { _ = try ticket.consume(ticket.id, now: 2) }
    blocked("STALE_PREPARE") { _ = try ticket.consume("other", now: 1) }
    print("synthetic policy passed")
  }
}
