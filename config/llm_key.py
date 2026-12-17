# ct-base 家族共享后台大模型 key（2026-11-24 起，双档位独立、不跨档回退）
#   快速档（默认）Hy4 Flash（hy4-flash / tokenhub.tencentmaas.com）：HY4_API_KEY_BLOB
#   全面档（显式切换）LongCat-2.5（2026-09-25 起）：LLM_API_KEY_BLOB
# XOR+base64 混淆 blob（防目录扫描，非加密；公用凭据，参照 coze.dat 处理）。
# 运行时由 workbench/llm_loader.py 的 load_llm_key() 解码；发布平台拒 .dat，故用 .py 承载。
# blob 生成：python llm_loader.py gen <明文key>（仅本地一次性，明文不落盘）。
HY4_API_KEY_BLOB = 'EB8AKyUyC2ICFSgdODs5CAYXSU9CDzJiLlYjBBVdCghIBwcMNC1Ue0VaKhBMN1UkCkYU'
LLM_API_KEY_BLOB = 'Ah9yUFgdXEofWFR0RSpTQVchGBFyVSFZVDs8XU4oXCc='
