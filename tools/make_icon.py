"""Генерира assets/icon.png и assets/icon.ico (касова бележка върху син кръг)."""
from pathlib import Path

from PIL import Image, ImageDraw

out = Path(__file__).resolve().parents[1] / "assets"
out.mkdir(exist_ok=True)
S = 512
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((16, 16, S - 16, S - 16), radius=110, fill=(24, 73, 169))
# касова бележка с назъбен долен край
l, t, r, b = 150, 90, 362, 410
d.rectangle((l, t, r, b - 24), fill="white")
teeth = 7
w = (r - l) / teeth
pts = [(l, b - 24)]
for i in range(teeth):
    pts += [(l + w * i + w / 2, b), (l + w * (i + 1), b - 24)]
pts += [(r, b - 24)]
d.polygon(pts, fill="white")
for i, y in enumerate(range(140, 300, 36)):
    d.rounded_rectangle((l + 28, y, r - (28 if i % 2 == 0 else 80), y + 14), radius=7, fill=(152, 162, 179))
d.rounded_rectangle((l + 28, 320, r - 28, 344), radius=8, fill=(24, 73, 169))
img.save(out / "icon.png")
img.save(out / "icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("ok", out)
