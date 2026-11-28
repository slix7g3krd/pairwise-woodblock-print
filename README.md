# pairwise-woodblock-print

## 领域

游戏、图形与多媒体

## 主题

木版年画的套版伸缩与印版磨损

## 说明

套版按纸伸缩重测、刷墨按刻痕深度分配、印版磨损按批次补偿。

初始状态下 `imaging/woodblock.py` 中所有函数抛出 `NotImplementedError`，测试全部失败。
修复实现后运行：

```bash
python -m pytest -q
```

期望全部通过。
