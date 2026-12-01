"""合成演示曲线。仅用于跑通工具和回归测试，不代表任何实际站址的资源水平，不得用于工程结论。"""
from __future__ import annotations

import numpy as np
import pandas as pd


def synthetic_profiles(
    days: int = 365,
    dt_h: float = 1.0,
    seed: int = 0,
    outages: list[tuple[int, int]] | None = None,
    start: str = "2025-01-01",
    aidc: bool = False,
) -> pd.DataFrame:
    """生成 pv_pu / wind_pu / load_pu / grid_available 时序。

    outages: [(起始步, 持续步数)] 电网停电窗口。
    aidc: True 时不输出 load_pu，改为输出 it_pu 与 ambient_c（供 load.model = it_cooling 使用）。
    """
    rng = np.random.default_rng(seed)
    per_day = int(round(24 / dt_h))
    n = days * per_day
    hour = (np.arange(n) % per_day) * dt_h
    day = np.arange(n) // per_day

    season = 0.75 + 0.25 * np.sin(2 * np.pi * (day - 80) / 365)  # 夏高冬低
    cloud = np.repeat(rng.beta(4, 1.5, days), per_day)  # 日级云量系数
    pv = np.clip(np.sin(np.pi * (hour - 6) / 12), 0, None) ** 1.2 * season * cloud

    x = np.zeros(n)  # AR(1) 隐变量，相关时间约 12 h
    rho = np.exp(-dt_h / 12)
    noise = rng.normal(0, np.sqrt(1 - rho**2), n)
    for i in range(1, n):
        x[i] = rho * x[i - 1] + noise[i]
    wind = 1 / (1 + np.exp(-(1.6 * x - 0.6)))

    load = 0.90 + 0.05 * np.sin(2 * np.pi * (hour - 9) / 24) + rng.normal(0, 0.01, n)

    grid = np.ones(n, int)
    for s, length in outages or []:
        grid[s : s + length] = 0
    df = pd.DataFrame({
        "timestamp": pd.date_range(start, periods=n, freq=pd.Timedelta(hours=dt_h)),
        "pv_pu": pv.round(5), "wind_pu": wind.round(5),
        "load_pu": np.clip(load, 0, 1).round(5), "grid_available": grid,
    })
    if aidc:
        # 环境温度：年均 12 °C、年较差 ±13 °C、日较差 ±5 °C，叠加日级随机扰动（示意）
        ambient = (12 + 13 * np.sin(2 * np.pi * (day - 105) / 365) + 5 * np.sin(2 * np.pi * (hour - 9) / 24)
                   + np.repeat(rng.normal(0, 2.5, days), per_day))
        df = df.rename(columns={"load_pu": "it_pu"})
        df.insert(4, "ambient_c", ambient.round(2))
    return df
