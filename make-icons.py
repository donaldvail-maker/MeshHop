import sys, math, os
from PIL import Image, ImageDraw, ImageFilter
out = sys.argv[1] if len(sys.argv) > 1 else "."
N = 1024
img = Image.new("RGB", (N, N)); d = ImageDraw.Draw(img)
top, bot = (30, 22, 80), (10, 7, 30)
for y in range(N):
    t = y / N; d.line([(0, y), (N, y)], fill=tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
cx, cy = N // 2, int(N * 0.53)
lay = Image.new("RGBA", (N, N), (0, 0, 0, 0)); L = ImageDraw.Draw(lay)
for k in range(60):
    a0 = -150 + k * 1.0; al = int(110 * (k / 60) ** 2)
    L.pieslice([cx - 400, cy - 400, cx + 400, cy + 400], a0, a0 + 1.2, fill=(70, 240, 160, al))
for r, al in ((400, 150), (300, 110), (200, 90), (100, 80)):
    L.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(79, 227, 240, al), width=10)
L.line([cx - 400, cy, cx + 400, cy], fill=(79, 227, 240, 60), width=6); L.line([cx, cy - 400, cx, cy + 400], fill=(79, 227, 240, 60), width=6)
img = Image.alpha_composite(img.convert("RGBA"), lay)
lay2 = Image.new("RGBA", (N, N), (0, 0, 0, 0)); L2 = ImageDraw.Draw(lay2)
a = math.radians(-90)
L2.line([cx, cy, cx + 400 * math.cos(a), cy + 400 * math.sin(a)], fill=(140, 255, 200, 255), width=14)
nodes = [(cx - 250, cy - 170, (79, 227, 240)), (cx + 190, cy - 250, (255, 192, 77)), (cx + 280, cy + 120, (79, 227, 240)),
         (cx - 150, cy + 230, (169, 139, 255)), (cx + 60, cy - 80, (255, 192, 77))]
for x, y, c in nodes:
    L2.line([cx, cy, x, y], fill=(236, 233, 255, 90), width=8)
L2.line([nodes[0][0], nodes[0][1], nodes[4][0], nodes[4][1]], fill=(236, 233, 255, 70), width=6)
L2.line([nodes[1][0], nodes[1][1], nodes[2][0], nodes[2][1]], fill=(236, 233, 255, 70), width=6)
glow = Image.new("RGBA", (N, N), (0, 0, 0, 0)); G = ImageDraw.Draw(glow)
for x, y, c in nodes:
    G.ellipse([x - 60, y - 60, x + 60, y + 60], fill=c + (120,))
G.ellipse([cx - 90, cy - 90, cx + 90, cy + 90], fill=(255, 79, 216, 160))
glow = glow.filter(ImageFilter.GaussianBlur(28))
img = Image.alpha_composite(img, glow); img = Image.alpha_composite(img, lay2)
D = ImageDraw.Draw(img)
for x, y, c in nodes:
    D.ellipse([x - 34, y - 34, x + 34, y + 34], fill=c)
D.ellipse([cx - 52, cy - 52, cx + 52, cy + 52], fill=(255, 79, 216)); D.ellipse([cx - 22, cy - 22, cx + 22, cy + 22], fill=(255, 210, 245))
img = img.convert("RGB")
for s, n in ((180, "apple-touch-icon.png"), (192, "icon-192.png"), (512, "icon-512.png"), (48, "favicon.png")):
    img.resize((s, s), Image.LANCZOS).quantize(128, method=Image.Quantize.MEDIANCUT).save(os.path.join(out, n), optimize=True)
print("icons ok")
