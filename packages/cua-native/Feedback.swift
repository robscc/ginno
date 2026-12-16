import Cocoa

@MainActor final class Feedback {
  private var panel: NSPanel?
  func hide() {
    panel?.orderOut(nil)
    panel = nil
  }
  func show(_ window: CGRect, _ target: CGRect) throws {
    hide()
    guard let screen = NSScreen.screens.first else { throw Denied("NO_DISPLAY") }
    let bounds = CGRect(
      x: window.minX, y: screen.frame.maxY - window.maxY, width: window.width, height: window.height
    )
    guard NSScreen.screens.contains(where: { $0.frame.intersects(bounds) }) else {
      throw Denied("OFFSCREEN")
    }
    let p = NSPanel(
      contentRect: bounds, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered,
      defer: false)
    p.isOpaque = false
    p.backgroundColor = .clear
    p.hasShadow = false
    p.ignoresMouseEvents = true
    p.level = .floating
    p.animationBehavior = .none
    p.sharingType = .none
    let root = NSView(frame: CGRect(origin: .zero, size: bounds.size))
    root.wantsLayer = true
    root.layer?.borderColor = NSColor.systemTeal.cgColor
    root.layer?.borderWidth = 3
    let marker = NSView(
      frame: CGRect(
        x: target.midX - window.minX - 12, y: window.maxY - target.midY - 12, width: 24, height: 24)
    )
    marker.wantsLayer = true
    marker.layer?.borderColor = NSColor.systemOrange.cgColor
    marker.layer?.borderWidth = 4
    marker.layer?.cornerRadius = 12
    root.addSubview(marker)
    p.contentView = root
    panel = p
    p.orderFrontRegardless()
    if !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion {
      NSAnimationContext.runAnimationGroup { context in
        context.duration = 0.75
        marker.animator().alphaValue = 0.45
      }
    }
    DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) { [weak self, weak p] in
      if self?.panel === p { self?.hide() }
    }
  }
}
