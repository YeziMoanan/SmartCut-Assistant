"""兼容旧启动命令；窗口实现只存在于 ui_main.py。"""
from app_main import main

if __name__ == "__main__":
    raise SystemExit(main())
