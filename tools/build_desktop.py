import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description="Build the standalone Windows desktop executable")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Build on Windows with tools/requirements-desktop.txt installed")
    root = Path(__file__).resolve().parents[1]
    source = root / "tools/desktop"
    output = args.output.resolve()
    if (output / "SpriteDesktop.exe").exists():
        parser.error("Output executable already exists; choose a new output directory")
    required = ["app.py", "bridge.py", "client.py", "Main.qml", "Pet.qml"]
    for name in required:
        if not (source / name).is_file():
            parser.error(f"Missing desktop resource: {name}")
    if not (source / "assets/sprite.ico").is_file():
        parser.error("Run tools/prepare_pet_assets.py first")
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sprite-build-") as temporary:
        stage = Path(temporary) / "desktop"
        stage.mkdir()
        for name in required:
            shutil.copy2(source / name, stage / name)
        shutil.copytree(source / "assets", stage / "assets")
        command = [sys.executable, "-m", "PyInstaller", "--clean", "--windowed", "--onefile",
                   "--name", "SpriteDesktop", "--distpath", str(output),
                   "--workpath", str(Path(temporary) / "build"), "--specpath", temporary,
                   "--paths", str(stage), "--icon", str(stage / "assets/sprite.ico"),
                   "--add-data", f"{stage / 'Main.qml'};.",
                   "--add-data", f"{stage / 'Pet.qml'};.",
                   "--add-data", f"{stage / 'assets'};assets", str(stage / "app.py")]
        subprocess.run(command, check=True, cwd=temporary)
    print(output / "SpriteDesktop.exe")


if __name__ == "__main__":
    main()
