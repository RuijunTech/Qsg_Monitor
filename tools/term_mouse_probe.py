#!/usr/bin/env python3
"""终端鼠标/OSC52 探测：确认 SSH 客户端有没有把鼠标序列转发给程序。

用法（在**你自己的终端里**直接运行，不要通过 pi 的 bash 工具）：
    python3 tools/term_mouse_probe.py

- 打开鼠标上报（xterm 1000/1002/1006），把收到的原始字节打印出来
- 滚轮如果被客户端转发：会看到 ESC[<64;x;yM（上）/ ESC[<65;x;yM（下）
- 如果客户端不支持/没开：滚轮会被终端自己翻译成 ESC[A / ESC[B（方向键）
- 按 q 退出；退出时会打印 OSC 52 剪贴板测试串，请尝试粘贴验证

纯读 stdin，不改任何文件。
"""

import os
import select
import sys
import termios
import tty

ENABLE = "\x1b[?1000h\x1b[?1002h\x1b[?1006h"
DISABLE = "\x1b[?1006l\x1b[?1002l\x1b[?1000l"


def main() -> int:
    if not sys.stdin.isatty():
        print("请在交互式终端里运行（stdin 不是 TTY）", file=sys.stderr)
        return 2

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    print("已开启鼠标上报。滚轮 / 点击 / 移动，按 q 退出。\r")
    try:
        tty.setraw(fd)
        sys.stdout.write(ENABLE)
        sys.stdout.flush()
        while True:
            r, _, _ = select.select([fd], [], [], 10.0)
            if not r:
                print("\r\n[10s 内没有收到任何输入]\r")
                break
            data = os.read(fd, 64)
            if data == b"q":
                break
            pretty = data.replace(b"\x1b", b"\\x1b")
            print(f"\r收到 {len(data):2d} 字节: {pretty!r}\r")
            if data in (b"\x1b[A", b"\x1b[B"):
                print("\r>> 这是方向键：客户端没有转发鼠标事件（滚轮被翻译成 ↑/↓）\r")
            if data.startswith(b"\x1b[<"):
                print("\r>> 这是 SGR 鼠标事件：客户端转发正常，pi 全屏模式滚轮可用\r")
            sys.stdout.flush()
    finally:
        sys.stdout.write(DISABLE)
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, old)

    # OSC 52 剪贴板测试
    text = "PI-OSC52-TEST"
    b64 = __import__("base64").b64encode(text.encode()).decode()
    sys.stdout.write(f"\x1b]52;c;{b64}\x07")
    sys.stdout.flush()
    print("\r\n已发送 OSC 52 剪贴板测试串。请在本机任意位置粘贴：")
    print(f"  期望内容 = {text}；粘贴为空/旧内容 = 客户端不支持 OSC 52。\r")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
