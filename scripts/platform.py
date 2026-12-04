"""scripts/start.sh|stop.sh 的平台分支后端：委托 PlatformManager，与桌面共用同一套单实例/停止语义。

用法:
  python scripts/platform.py start <qq|bilibili> [--dry-run]
  python scripts/platform.py stop  <qq|bilibili>
  python scripts/platform.py status
退出码: 0 成功 / 2 平台拒绝(已在运行/无法唯一确认/身份变化) / 1 其他错误
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sprite.platforms import AlreadyRunning, PlatformError, PlatformManager  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("action", choices=("start", "stop", "status"))
    parser.add_argument("platform", nargs="?", default="", choices=("", "qq", "bilibili"))
    parser.add_argument("--dry-run", action="store_true",
                        help="B站单轮预演(不发布)；与桌面平台页的默认值一致")
    args = parser.parse_args()
    manager = PlatformManager()
    try:
        if args.action == "status":
            result = manager.status()
        elif not args.platform:
            parser.error("start/stop 需要指定 qq 或 bilibili")
        elif args.action == "start":
            result = manager.start(args.platform, dry_run=args.dry_run)
        else:
            result = manager.stop(args.platform)
    except AlreadyRunning as error:
        print(f"⛔ {error}")
        return 2
    except PlatformError as error:
        print(f"⛔ {error}")
        return 2
    target = next((i for i in result["items"] if i["id"] == args.platform), None) if args.platform else None
    if args.action == "start" and target and target["state"] == "starting":
        # start() 返回的是瞬时快照：子进程可能1秒后才因锁冲突/配置问题退出。
        # 短暂等待终态落定，避免CLI用户看到"正在进行"却实际已失败。
        import time
        for _ in range(12):
            time.sleep(0.5)
            target = next((i for i in manager.status()["items"] if i["id"] == args.platform), None)
            if not target or target["state"] != "starting":
                break
        result = manager.status()
    for item in result["items"]:
        if args.platform and item["id"] != args.platform:
            continue
        print(f"[{item['id']}] {item['state']}: {item['message']}")
    if target and target["state"] in ("failed", "conflict", "auth_required"):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
