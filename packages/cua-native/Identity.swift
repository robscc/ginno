import Cocoa
import CryptoKit
import Security

let flags = SecCSFlags(rawValue: 0)
func runningCode(_ pid: pid_t) throws -> SecStaticCode {
  var code: SecStaticCode?
  var guest: SecCode?
  guard
    SecCodeCopyGuestWithAttributes(
      nil, [kSecGuestAttributePid: pid] as CFDictionary,
      flags, &guest) == 0, let guest,
    SecCodeCheckValidity(guest, flags, nil) == 0,
    SecCodeCopyStaticCode(guest, flags, &code) == 0, let code
  else { throw Denied("STALE_APP") }
  return code
}

func info(_ code: SecStaticCode) throws -> NSDictionary {
  var result: CFDictionary?
  guard
    SecCodeCopySigningInformation(code, SecCSFlags(rawValue: kSecCSSigningInformation), &result)
      == 0,
    let result
  else { throw Denied("UNSIGNED") }
  return result as NSDictionary
}

func identity(_ pid: pid_t) throws -> [String: String] {
  guard let session = CGSessionCopyCurrentDictionary() as? [String: Any],
    session["kCGSSessionOnConsoleKey"] as? Bool == true,
    session["kCGSessionLoginDoneKey"] as? Bool == true,
    session["CGSSessionScreenIsLocked"] as? Bool != true else { throw Denied("LOCKED") }
  let details = try info(runningCode(pid))
  guard let app = NSRunningApplication(processIdentifier: pid), !app.isHidden,
    app.bundleURL?.resolvingSymlinksInPath().path == "/System/Applications/TextEdit.app",
    app.executableURL?.resolvingSymlinksInPath().path == "/System/Applications/TextEdit.app/Contents/MacOS/TextEdit",
    app.bundleIdentifier == "com.apple.TextEdit",
    app.activationPolicy == .regular, let birth = app.launchDate,
    let bundle = app.bundleIdentifier, details[kSecCodeInfoIdentifier] as? String == bundle,
    let hash = details[kSecCodeInfoUnique] as? Data,
    let certs = details[kSecCodeInfoCertificates] as? [SecCertificate], let leaf = certs.first
  else { throw Denied("STALE_APP") }
  return [
    "bundle": bundle, "pid": String(pid), "birth": String(birth.timeIntervalSince1970),
    "cdhash": hash.base64EncodedString(), "signer": digest(leaf),
  ]
}

func digest(_ leaf: SecCertificate) -> String {
  Data(SHA256.hash(data: SecCertificateCopyData(leaf) as Data)).base64EncodedString()
}

// Reject standalone launches, substituted parents and ad-hoc production hosts.
func authenticate(_ parent: pid_t) throws {
  let app = Bundle.main.bundleURL.resolvingSymlinksInPath()
  let runtime = app.deletingLastPathComponent()
  let host = (0..<4).reduce(runtime) { url, _ in url.deletingLastPathComponent() }
  var parentDisk: SecStaticCode?
  var outer: SecStaticCode?
  var path: CFURL?
  let process = try runningCode(parent)
  guard app.path == host.path + "/Contents/Resources/resources/runtime/GinnoAX.app",
    SecCodeCopyPath(process, flags, &path) == 0, let path,
    (path as URL).resolvingSymlinksInPath().path == runtime.path + "/ginno-runtime",
    SecStaticCodeCreateWithPath(path, flags, &parentDisk) == 0, let parentDisk,
    let cdhash = try info(process)[kSecCodeInfoUnique] as? Data,
    try info(parentDisk)[kSecCodeInfoUnique] as? Data == cdhash,
    SecStaticCodeCreateWithPath(host as CFURL, flags, &outer) == 0, let outer,
    SecStaticCodeCheckValidity(outer, flags, nil) == 0,
    try info(outer)[kSecCodeInfoIdentifier] as? String == "io.ginno.desktop",
    let chain = try info(outer)[kSecCodeInfoCertificates] as? [SecCertificate],
    let leaf = chain.first,
    let own = try info(runningCode(getpid()))[kSecCodeInfoCertificates] as? [SecCertificate],
    let ownLeaf = own.first, digest(ownLeaf) == digest(leaf), getppid() == parent
  else { throw Denied("UNTRUSTED_HOST") }
}
