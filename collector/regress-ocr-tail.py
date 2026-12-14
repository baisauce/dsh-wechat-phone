# -*- coding: utf-8 -*-
"""regress-ocr-tail.py — a wrapped bubble's short last line must survive.

2026-12-13: a mention plus a 3-character tail reached the model as just the head,
so the persona answered a half sentence ("话说一半又停住啦"). The tail is 3
chars, ~44px tall and left of 0.30w, which is exactly the name-label rule in
extract_chat_messages, so it was dropped as a fake speaker.

Run: python regress-ocr-tail.py     (exit 0 = all checks pass)
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import ocr_channel as oc  # noqa: E402

W, H = 1200, 2664
PASS = FAIL = 0


def line(y, text, left, right, top, bottom):
    return oc.Line((left + right) / 2.0, float(y), text, 0.99,
                   float(left), float(right), float(top), float(bottom))


def parse(lines, last_sender="群友甲"):
    return oc.extract_chat_messages(lines, W, H,
                                    is_mine=lambda s: False,
                                    last_sender=last_sender)


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def main():
    # 1) wrapped 3-char tail, nothing below it on screen -> must stay text
    tail = [line(2200, "@测试员乙 明天的安排是", 214, 900, 2178, 2224),
            line(2265, "三点半", 214, 360, 2243, 2287)]
    msgs = parse(tail)
    check("短尾巴不被当成标签丢掉",
          len(msgs) == 1 and msgs[0]["text"].endswith("是三点半"),
          repr([m["text"] for m in msgs]))

    # 2) a real label followed by its bubble -> still a label, not text
    real = [line(2000, "上一条消息", 214, 700, 1978, 2024),
            line(2085, "阿明", 200, 300, 2065, 2105),
            line(2150, "@测试员乙 你说呢", 214, 800, 2128, 2174)]
    msgs = parse(real)
    check("真标签仍被识别为发言人",
          any((m["sender"] or "") == "阿明" and "你说呢" in m["text"] for m in msgs),
          str([(m["sender"], m["text"]) for m in msgs]))
    check("真标签没有被粘到上一条", bool(msgs) and msgs[0]["text"] == "上一条消息",
          repr(msgs[0]["text"]) if msgs else "no msgs")

    # 3) ordinary continuation (long tail) unchanged
    cont = [line(2200, "@测试员乙 这个方案的", 214, 800, 2178, 2224),
            line(2265, "成本大概是多少", 214, 700, 2243, 2287)]
    msgs = parse(cont)
    check("普通折行仍然合并",
          len(msgs) == 1 and msgs[0]["text"].endswith("成本大概是多少"),
          repr([m["text"] for m in msgs]))

    # 4) input-bar chrome must not become a message (it used to become the cursor)
    chrome = [line(2300, "上一条消息", 214, 700, 2278, 2324),
              line(2391, "：录转写 A创作", 200, 700, 2369, 2413)]
    msgs = parse(chrome)
    check("输入栏工具栏不会被当成消息",
          len(msgs) == 1 and msgs[0]["text"] == "上一条消息",
          repr([m["text"] for m in msgs]))

    print(f"\n===== 结果: {PASS} passed, {FAIL} failed =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
