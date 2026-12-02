"""生成合成的全年逐时源荷曲线 profiles.csv（MW）。固定随机种子，可原样重建。

负荷：必保负荷 0.70～0.86 MW 日波动，可切负荷 0.40 MW 上下小幅波动。
光伏：晴空正弦日曲线 × 季节系数 × 逐日云量（Beta 分布），装机 0.75 MW（交流侧）。
全部是假设，只用于打通流程，不能用于工程结论。

    python examples/year-synth/make_profiles.py
"""

import csv
import math
import random
from pathlib import Path

HOURS, SEED = 8760, 20261202


def rows():
    rng = random.Random(SEED)
    cloud = [rng.betavariate(4, 1.5) for _ in range(HOURS // 24 + 1)]
    for h in range(HOURS):
        hod, day = h % 24, h // 24
        crit = 0.78 + 0.08 * math.sin((hod - 9) / 24 * 2 * math.pi) + rng.gauss(0, 0.005)
        flex = 0.40 + 0.03 * math.sin((hod - 13) / 24 * 2 * math.pi) + rng.gauss(0, 0.005)
        season = 0.75 + 0.25 * math.cos((day - 172) / 365 * 2 * math.pi)
        pv = 0.75 * max(0.0, math.sin((hod - 6) / 12 * math.pi)) * season * cloud[day]
        yield {"LOAD_CRIT": round(crit, 4), "LOAD_FLEX": round(flex, 4), "PV1": round(pv, 4)}


if __name__ == "__main__":
    out = Path(__file__).with_name("profiles.csv")
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["LOAD_CRIT", "LOAD_FLEX", "PV1"])
        w.writeheader()
        w.writerows(rows())
    print(f"wrote {out}")
