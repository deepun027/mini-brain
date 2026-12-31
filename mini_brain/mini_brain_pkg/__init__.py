"""MiniBrain 模块包：单文件 mini_brain.py 的模块化源码形态。

架构分层（依赖单向，无环）：
  config -> normalize -> guard -> kb -> rank -> qa -> core -> calc -> sandbox
       -> semantic -> vector -> session -> ask -> server -> cli

- 运行：python -m mini_brain_pkg --serve --port 5392（与单文件完全等价）
- 单文件分发产物由 build_singlefile.py 聚合生成（提交进 git，既有脚本 import mini_brain 不变）
"""
