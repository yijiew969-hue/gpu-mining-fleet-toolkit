import re, sys

p = "/opt/miner/start.sh"
s = open(p, encoding="utf-8").read()

if "--gpu-lcore2" in s:
    print("already patched")
    sys.exit(0)

# 在 --gpu-core1 那一行后面插入 5050 的能效档
m = re.search(r"( *--gpu-core1 100 --gpu-lmem1 810 \\\n)", s)
if not m:
    print("ANCHOR NOT FOUND")
    sys.exit(1)

insert = "  --gpu-lcore2 1800 --gpu-lmem2 810 \\\n"
s = s[:m.end()] + insert + s[m.end():]

s = s.replace(
    "# 超频：0/1 = 两张 3070M（+100 / 显存 810）；2 = RTX 5050 保持出厂",
    "# 超频：0/1 = 两张 3070M（+100 / 显存 810）\n"
    "#       2 = RTX 5050 能效档：核心锁 1800MHz + 显存锁 810MHz\n"
    "#           实测 36.1 TH/s @ 38.8W = 930 GH/W\n"
    "#           （出厂 58.0 TH/s @ 130W = 446 GH/W，能效 2.09 倍）",
)
open(p, "w", encoding="utf-8").write(s)
print("patched OK")
