import AppKit
let S: CGFloat = 640
let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(S), pixelsHigh: Int(S), bitsPerSample: 8,
    samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
let rect = NSRect(x: 0, y: 0, width: S, height: S)
// pozadí: tmavě červený přechod
let grad = NSGradient(colors: [NSColor(red: 0.89, green: 0.13, blue: 0.20, alpha: 1),
                               NSColor(red: 0.45, green: 0.02, blue: 0.07, alpha: 1)])!
grad.draw(in: rect, angle: -60)
// čára grafu (nahoru)
let line = NSBezierPath()
let pts: [(CGFloat, CGFloat)] = [(130, 190), (220, 250), (290, 215), (380, 300), (450, 270), (520, 360)]
line.move(to: NSPoint(x: pts[0].0, y: pts[0].1))
for p in pts.dropFirst() { line.line(to: NSPoint(x: p.0, y: p.1)) }
line.lineWidth = 22; line.lineCapStyle = .round; line.lineJoinStyle = .round
NSColor(white: 1, alpha: 0.35).setStroke(); line.stroke()
// šipka na konci
let arrow = NSBezierPath()
arrow.move(to: NSPoint(x: 545, y: 395)); arrow.line(to: NSPoint(x: 548, y: 330)); arrow.line(to: NSPoint(x: 492, y: 352)); arrow.close()
NSColor(white: 1, alpha: 0.35).setFill(); arrow.fill()
// text RN
let font = NSFont.systemFont(ofSize: 250, weight: .black)
let attrs: [NSAttributedString.Key: Any] = [.font: font, .foregroundColor: NSColor.white, .kern: -8]
let text = NSAttributedString(string: "RN", attributes: attrs)
let sz = text.size()
text.draw(at: NSPoint(x: (S - sz.width) / 2 - 4, y: (S - sz.height) / 2 + 40))
// podtitul
let sub = NSAttributedString(string: "NEWS", attributes: [.font: NSFont.systemFont(ofSize: 64, weight: .heavy),
    .foregroundColor: NSColor(white: 1, alpha: 0.9), .kern: 14])
let ss = sub.size()
sub.draw(at: NSPoint(x: (S - ss.width) / 2 + 7, y: 120))
NSGraphicsContext.restoreGraphicsState()
let jpg = rep.representation(using: .jpeg, properties: [.compressionFactor: 0.92])!
try! jpg.write(to: URL(fileURLWithPath: "avatar.jpg"))
print("ok")
