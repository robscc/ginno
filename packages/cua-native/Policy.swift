import Foundation

typealias Object = [String: Any]
struct Denied: Error {
  let code: String
  init(_ code: String) { self.code = code }
}

struct Action: Codable, Equatable {
  let op: String
  let ref: String
  let text: String?

  func check(role: String, focused: Bool?, empty: Bool, idle: Double) throws {
    guard idle >= 1 else { throw Denied("USER_ACTIVE") }
    switch op {
    case "fill":
      guard role == "AXTextField", focused == false, empty, let text,
        (1...512).contains(text.utf8.count),
        text.rangeOfCharacter(from: .controlCharacters) == nil
      else {
        throw Denied("FIELD_BLOCKED")
      }
    case "click", "invoke":
      guard text == nil, ["AXButton", "AXCheckBox", "AXRadioButton"].contains(role)
      else { throw Denied("UNSUPPORTED") }
    case "up", "down":
      guard text == nil, role == "AXScrollArea" else { throw Denied("UNSUPPORTED") }
    default: throw Denied("UNSUPPORTED")
    }
  }
}

func sensitive(_ labels: [String]) -> Bool {
  labels.contains { label in
    let normalized = label.lowercased().filter { !$0.isWhitespace && $0 != "_" && $0 != "-" }
    return [
      "secure", "password", "passwd", "passcode", "secret", "token", "credential",
      "otp", "verificationcode", "onetime", "pin", "cvv", "creditcard", "密码", "验证码", "口令",
    ]
    .contains { normalized.contains($0) }
  }
}

func uniqueTextEditPID(_ candidates: [Int32]) throws -> Int32 {
  guard let pid = candidates.first, pid > 1 else { throw Denied("NO_APP") }
  guard candidates.count == 1 else { throw Denied("MULTIPLE_APPS") }
  return pid
}

struct Ticket {
  let id = UUID().uuidString
  let action: Action
  let expires: TimeInterval
  func consume(_ token: String?, now: TimeInterval) throws -> Action {
    guard token == id, now < expires else { throw Denied("STALE_PREPARE") }
    return action
  }
}
