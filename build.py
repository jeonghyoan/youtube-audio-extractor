"""Build a standalone Windows exe.  Usage: python build.py
Output: dist\\YouTubeAudioExtractor.exe (bundles yt-dlp, ffmpeg, ffprobe, deno)
Requires: pip install pyinstaller pillow, and the four tools on PATH.
"""
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

NAME = "YouTubeAudioExtractor"
HERE = Path(__file__).parent
BUILD = HERE / "build"
BUILD.mkdir(exist_ok=True)

# 1) zip the bundled tools and their licenses
tools = {}
for name in ("yt-dlp", "ffmpeg", "ffprobe", "deno"):
    p = shutil.which(name)
    if not p:
        sys.exit(f"{name} not found on PATH")
    tools[name] = Path(p)
zpath = BUILD / "tools.zip"
print("Packing tools...")
with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
    for name, p in tools.items():
        z.write(p, f"{name}.exe")
    for f in [HERE / "THIRD_PARTY_NOTICES.md", *(HERE / "licenses").glob("*")]:
        z.write(f, f"licenses/{f.name}")
print(f"  tools.zip {zpath.stat().st_size / 1e6:.0f} MB")

# 2) icon
ico = BUILD / "icon.ico"
try:
    from PIL import Image, ImageDraw
    S = 256
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    grad = Image.new("RGBA", (S, S))
    for y in range(S):
        t = y / S
        c = (255, int(59 + (122 - 59) * t), int(78 + (69 - 78) * t), 255)
        ImageDraw.Draw(grad).line([(0, y), (S, y)], fill=c)
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle([8, 8, S - 8, S - 8], radius=64, fill=255)
    img.paste(grad, (0, 0), mask)
    d = ImageDraw.Draw(img)
    d.ellipse([70, 150, 130, 200], fill="white")
    d.rectangle([118, 60, 132, 178], fill="white")
    d.polygon([(132, 60), (190, 78), (190, 108), (132, 90)], fill="white")
    img.save(ico, sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
except ImportError:
    ico = None

# 3) PyInstaller
cmd = [
    sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed",
    "--name", NAME,
    "--add-data", f"{zpath};.",
    "--workpath", str(BUILD / "pyi"), "--specpath", str(BUILD), "--distpath", str(HERE / "dist"),
]
if ico:
    cmd += ["--icon", str(ico)]
cmd.append(str(HERE / "app.py"))
print("Building exe...")
subprocess.run(cmd, check=True)
exe = HERE / "dist" / f"{NAME}.exe"
print(f"Done: {exe} ({exe.stat().st_size / 1e6:.0f} MB)")
