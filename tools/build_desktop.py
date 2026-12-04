"""构建 Windows 单文件桌宠 EXE，并产出/校验 SHA256。

本仓库不提供代码签名。构建完成后在 EXE 旁写 <name>.exe.sha256，任何人可用
--verify 独立核对拿到的文件就是本次构建产物（不能证明发布者身份，但能发现
传输损坏或被替换的文件）。发布时请把 .sha256 与 EXE 经不同渠道分发给用户。
"""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

EXE_NAME = "SpriteDesktop.exe"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def write_checksum(exe: Path) -> Path:
    checksum = exe.with_name(exe.name + ".sha256")
    checksum.write_text(f"{sha256_of(exe)}  {exe.name}\n", encoding="ascii")
    return checksum


def verify(exe: Path) -> int:
    checksum = exe.with_name(exe.name + ".sha256")
    if not exe.is_file():
        print(f"找不到 {exe}")
        return 1
    if not checksum.is_file():
        print(f"找不到校验文件 {checksum.name}；没有它就无法确认该 EXE 的来源。")
        return 1
    expected = checksum.read_text(encoding="ascii").split()[0].lower()
    actual = sha256_of(exe)
    if actual == expected:
        print(f"OK  {exe.name}\nSHA256 {actual}")
        return 0
    print(f"校验失败：文件与 .sha256 不一致。\n  期望 {expected}\n  实际 {actual}\n"
          "不要运行该文件；请从可信渠道重新获取。")
    return 1


def build(output: Path) -> Path:
    if os.name != "nt":
        raise SystemExit("请在 Windows 上构建（先安装 tools/requirements-desktop.txt）")
    root = Path(__file__).resolve().parents[1]
    source = root / "tools/desktop"
    output = output.resolve()
    if (output / EXE_NAME).exists():
        raise SystemExit("输出目录已存在同名 EXE；请换一个新的输出目录")
    required = ["app.py", "bridge.py", "client.py", "Main.qml", "Pet.qml"]
    for name in required:
        if not (source / name).is_file():
            raise SystemExit(f"缺少桌宠资源: {name}")
    if not (source / "assets/sprite.ico").is_file():
        raise SystemExit("请先运行 tools/prepare_pet_assets.py")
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
    exe = output / EXE_NAME
    checksum = write_checksum(exe)
    print(exe)
    print(checksum)
    return exe


def main():
    parser = argparse.ArgumentParser(description="构建 SpriteDesktop.exe 并产出 SHA256 校验文件")
    sub = parser.add_subparsers(dest="action", required=True)
    p_build = sub.add_parser("build", help="构建 EXE 并写入 .sha256")
    p_build.add_argument("--output", type=Path, required=True, help="输出目录（不能已有同名 EXE）")
    p_verify = sub.add_parser("verify", help="校验 EXE 与旁边的 .sha256 是否一致")
    p_verify.add_argument("exe", type=Path, help="要校验的 SpriteDesktop.exe 路径")
    p_hash = sub.add_parser("hash", help="仅计算并写入 .sha256（对已有 EXE 补校验文件）")
    p_hash.add_argument("exe", type=Path)
    args = parser.parse_args()
    if args.action == "build":
        build(args.output)
    elif args.action == "verify":
        raise SystemExit(verify(args.exe))
    else:
        print(write_checksum(args.exe))


if __name__ == "__main__":
    main()
