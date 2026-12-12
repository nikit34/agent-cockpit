import AppKit

let folder = CommandLine.arguments[1]
let sizes: [(String, Int)] = [
    ("icon_16x16", 16), ("icon_16x16@2x", 32),
    ("icon_32x32", 32), ("icon_32x32@2x", 64),
    ("icon_128x128", 128), ("icon_128x128@2x", 256),
    ("icon_256x256", 256), ("icon_256x256@2x", 512),
    ("icon_512x512", 512), ("icon_512x512@2x", 1024),
]

func render(_ px: Int) -> Data {
    let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil, pixelsWide: px, pixelsHigh: px, bitsPerSample: 8, samplesPerPixel: 4,
        hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0
    )!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    let s = CGFloat(px) / 1024
    func r(_ x: CGFloat, _ y: CGFloat, _ w: CGFloat, _ h: CGFloat) -> NSRect {
        return NSRect(x: x * s, y: y * s, width: w * s, height: h * s)
    }
    let tile = NSBezierPath(roundedRect: r(100, 100, 824, 824), xRadius: 185 * s, yRadius: 185 * s)
    NSGradient(
        starting: NSColor(srgbRed: 0.24, green: 0.47, blue: 0.90, alpha: 1),
        ending: NSColor(srgbRed: 0.09, green: 0.18, blue: 0.47, alpha: 1)
    )!.draw(in: tile, angle: -90)

    let wire = NSBezierPath()
    wire.move(to: NSPoint(x: 318 * s, y: 652 * s))
    wire.curve(to: NSPoint(x: 600 * s, y: 420 * s),
               controlPoint1: NSPoint(x: 470 * s, y: 652 * s),
               controlPoint2: NSPoint(x: 450 * s, y: 420 * s))
    wire.lineWidth = 30 * s
    wire.lineCapStyle = .round
    NSColor(srgbRed: 0.70, green: 0.83, blue: 1.0, alpha: 1).setStroke()
    wire.stroke()

    let faint = NSBezierPath()
    faint.move(to: NSPoint(x: 318 * s, y: 372 * s))
    faint.curve(to: NSPoint(x: 600 * s, y: 420 * s),
                controlPoint1: NSPoint(x: 460 * s, y: 372 * s),
                controlPoint2: NSPoint(x: 460 * s, y: 420 * s))
    faint.lineWidth = 22 * s
    faint.lineCapStyle = .round
    faint.setLineDash([34 * s, 30 * s], count: 2, phase: 0)
    NSColor(white: 1, alpha: 0.35).setStroke()
    faint.stroke()

    NSColor.white.setFill()
    NSBezierPath(ovalIn: r(318 - 74, 652 - 74, 148, 148)).fill()
    NSColor(white: 1, alpha: 0.55).setFill()
    NSBezierPath(ovalIn: r(318 - 60, 372 - 60, 120, 120)).fill()

    let browser = r(590, 300, 250, 240)
    NSColor.white.setFill()
    NSBezierPath(roundedRect: browser, xRadius: 40 * s, yRadius: 40 * s).fill()
    NSColor(srgbRed: 0.24, green: 0.47, blue: 0.90, alpha: 1).setFill()
    let bar = NSBezierPath(roundedRect: r(590, 470, 250, 70), xRadius: 40 * s, yRadius: 40 * s)
    bar.append(NSBezierPath(rect: r(590, 470, 250, 30)))
    bar.fill()
    NSColor.white.setFill()
    for i in 0..<3 {
        NSBezierPath(ovalIn: r(625 + CGFloat(i) * 38, 493, 22, 22)).fill()
    }
    NSColor(srgbRed: 0.80, green: 0.86, blue: 0.96, alpha: 1).setFill()
    NSBezierPath(roundedRect: r(625, 400, 180, 26), xRadius: 13 * s, yRadius: 13 * s).fill()
    NSBezierPath(roundedRect: r(625, 350, 120, 26), xRadius: 13 * s, yRadius: 13 * s).fill()

    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using: .png, properties: [:])!
}

for (name, px) in sizes {
    try! render(px).write(to: URL(fileURLWithPath: folder).appendingPathComponent(name + ".png"))
}
