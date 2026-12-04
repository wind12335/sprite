from pathlib import Path

from PIL import Image, ImageDraw


def prepare(root):
    target = root / "tools/desktop/assets"
    target.mkdir(parents=True, exist_ok=True)
    images = {}
    for state in ("idle", "blink", "working", "error"):
        image = Image.open(root / "assets" / f"pet_{state}.png").convert("RGBA")
        background = Image.new("L", image.size)
        background.putdata([255 if max(abs(r - 225), abs(g - 206), abs(b - 244)) <= 18 else 0
                            for r, g, b, _ in image.getdata()])
        ImageDraw.floodfill(background, (0, 0), 128)
        alpha = Image.new("L", image.size)
        alpha.putdata([0 if pixel == 128 else 255 for pixel in background.getdata()])
        image.putalpha(alpha)
        images[state] = image
    boxes = [image.getbbox() for image in images.values()]
    box = (min(b[0] for b in boxes), min(b[1] for b in boxes),
           max(b[2] for b in boxes), max(b[3] for b in boxes))
    for state, image in images.items():
        image = image.crop(box)
        image.thumbnail((560, 560), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (600, 600))
        canvas.alpha_composite(image, ((600 - image.width) // 2, (600 - image.height) // 2))
        canvas.save(target / f"pet_{state}.png", optimize=True)
    images["idle"].crop(box).save(target / "sprite.ico", sizes=[(32, 32), (48, 48), (128, 128), (256, 256)])


if __name__ == "__main__":
    prepare(Path(__file__).resolve().parents[1])
