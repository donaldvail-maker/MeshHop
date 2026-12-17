"""Draw the MeshTerm app icon and the GitHub banner.

The icon is a dark rounded square holding a terminal window: three window dots,
a "$ meshterm" prompt, a big green M and blue T, and signal arcs over the T.
The M, T and arcs are drawn as shapes, so only the prompt needs a font.

    python3 make-icons.py [OUT_DIR]

writes apple-touch-icon.png, icon-192.png, icon-512.png and favicon.png to OUT_DIR
(default: here), plus docs/icon.png (1024 px) and docs/banner.png (1280x640, also
the size GitHub wants for a social preview image).
"""
import sys, os, math
from PIL import Image, ImageDraw, ImageFont

BG = (17, 19, 22)
WIN = (24, 28, 31)
FRAME = (60, 104, 88)
GREEN = (126, 224, 146)
BLUE = (124, 206, 240)
PROMPT = (196, 214, 204)
DOTS = ((255, 95, 87), (254, 188, 46), (40, 200, 64))
MONO = ("DejaVuSansMono.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf", "Menlo.ttc", "consola.ttf")
SANS_BOLD = ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
             "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf", "Arial Bold.ttf", "arialbd.ttf")
SANS = ("DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf", "Arial.ttf", "arial.ttf")


def font(names, size):
    for n in names:
        try:
            return ImageFont.truetype(n, size)
        except OSError:
            pass
    return ImageFont.load_default(size)


def round_line(d, pts, w, fill):
    d.line(pts, fill=fill, width=w, joint="curve")
    for x, y in (pts[0], pts[-1]):
        d.ellipse([x - w / 2, y - w / 2, x + w / 2, y + w / 2], fill=fill)


def draw_icon(N, rounded=True):
    """The icon at N x N. With rounded=False the corners are filled, for places that round it themselves."""
    S = 4  # draw 4x bigger, then scale down for smooth edges
    M = N * S
    u = M / 512  # design units: the icon is laid out on a 512 grid
    img = Image.new("RGBA", (M, M), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if rounded:
        d.rounded_rectangle([0, 0, M - 1, M - 1], radius=112 * u, fill=BG)
    else:
        d.rectangle([0, 0, M, M], fill=BG)
    # terminal window
    d.rounded_rectangle([40 * u, 84 * u, 472 * u, 428 * u], radius=30 * u, fill=WIN, outline=FRAME, width=round(7 * u))
    for i, c in enumerate(DOTS):
        x, y, r = (72 + i * 26) * u, 114 * u, 8 * u
        d.ellipse([x - r, y - r, x + r, y + r], fill=c)
    f = font(MONO, round(31 * u))
    d.text((72 * u, 182 * u), "$ meshterm", font=f, fill=PROMPT, anchor="lm")
    w = round(30 * u)
    # M
    round_line(d, [(86 * u, 362 * u), (86 * u, 238 * u), (148 * u, 306 * u), (210 * u, 238 * u), (210 * u, 362 * u)], w, GREEN)
    # T
    round_line(d, [(250 * u, 238 * u), (396 * u, 238 * u)], w, BLUE)
    round_line(d, [(323 * u, 238 * u), (323 * u, 362 * u)], w, BLUE)
    # signal arcs over the T
    cx, cy = 330 * u, 206 * u
    aw = round(10 * u)
    for r in (22, 44):
        R = r * u
        d.arc([cx - R, cy - R, cx + R, cy + R], 225, 315, fill=BLUE, width=aw)
        for deg in (225, 315):
            a = math.radians(deg)
            ex, ey = cx + (R - aw / 2) * math.cos(a), cy + (R - aw / 2) * math.sin(a)
            d.ellipse([ex - aw / 2, ey - aw / 2, ex + aw / 2, ey + aw / 2], fill=BLUE)
    return img.resize((N, N), Image.LANCZOS)


def draw_banner(W=1280, H=640):
    S = 2
    img = Image.new("RGB", (W * S, H * S), (10, 12, 14))
    d = ImageDraw.Draw(img)
    # faint grid, like a terminal background
    for x in range(0, W * S, 40 * S):
        d.line([(x, 0), (x, H * S)], fill=(16, 19, 22), width=S)
    for y in range(0, H * S, 40 * S):
        d.line([(0, y), (W * S, y)], fill=(16, 19, 22), width=S)
    icon = draw_icon(400 * S)
    img.paste(icon, (90 * S, 120 * S), icon)
    x = 550 * S
    title = font(SANS_BOLD, 108 * S)
    d.text((x, 280 * S), "Mesh", font=title, fill=GREEN, anchor="ls")
    tx = x + d.textlength("Mesh", font=title)
    d.text((tx, 280 * S), "Term", font=title, fill=BLUE, anchor="ls")
    sub = font(SANS, 34 * S)
    d.text((x + 4 * S, 345 * S), "A MeshCore terminal for Raspberry Pi", font=sub, fill=(220, 226, 222), anchor="ls")
    d.text((x + 4 * S, 395 * S), "with an ESP32 or nRF node over USB", font=sub, fill=(150, 162, 156), anchor="ls")
    mono = font(MONO, 28 * S)
    d.text((x + 4 * S, 470 * S), "$ meshterm", font=mono, fill=PROMPT, anchor="ls")
    cw = d.textlength("$ meshterm ", font=mono)
    d.rectangle([x + 4 * S + cw, 446 * S, x + 4 * S + cw + 16 * S, 476 * S], fill=GREEN)
    return img.resize((W, H), Image.LANCZOS)


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "."
    docs = os.path.join(out, "docs")
    os.makedirs(docs, exist_ok=True)
    # Home-screen icons get square corners: iOS and Android round them themselves.
    big = draw_icon(1024, rounded=False).convert("RGB")
    for s, n in ((180, "apple-touch-icon.png"), (192, "icon-192.png"), (512, "icon-512.png")):
        big.resize((s, s), Image.LANCZOS).save(os.path.join(out, n), optimize=True)
    draw_icon(48).save(os.path.join(out, "favicon.png"), optimize=True)
    draw_icon(1024).save(os.path.join(docs, "icon.png"), optimize=True)
    draw_banner().save(os.path.join(docs, "banner.png"), optimize=True)
    print("icons ok")
