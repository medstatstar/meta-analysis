# -*- coding: utf-8 -*-
"""打包一致性校验：核对「取件说明文档」与「zip 包」的 SHA 是否逐件一致。

2026-12-12 由来：开发端曾出现「改代码 → 重打包 → 只更新了 ZIP 总 SHA，
漏更新包内文件清单」的疏漏，导致服务器侧按旧文档校验时看到 6aa77dfb≠3e688a14。
本脚本把当时的比对逻辑固化，供每次出包后自检，避免同类返工。

用法：
    python scripts/check_pack_consistency.py <zip路径> <取件说明.md>

退出码：0 = 全部一致；1 = 有不一致（会逐条列出）
"""
import hashlib
import os
import re
import sys
import zipfile


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def main(zip_path, doc_path):
    if not os.path.isfile(zip_path):
        print("✕ 找不到包：%s" % zip_path)
        return 1
    if not os.path.isfile(doc_path):
        print("✕ 找不到说明文档：%s" % doc_path)
        return 1

    doc = open(doc_path, encoding="utf-8").read()
    zip_sha = sha256_file(zip_path)

    print("包：%s" % os.path.basename(zip_path))
    print("文档：%s" % os.path.basename(doc_path))
    print("ZIP 总 SHA256：%s" % zip_sha)
    ok = True
    if zip_sha not in doc:
        print("  ✕ ZIP 总 SHA 未出现在文档中")
        ok = False
    else:
        print("  ✓ ZIP 总 SHA 与文档一致")

    print("\n逐件比对：")
    with zipfile.ZipFile(zip_path) as f:
        bad = f.testzip()
        if bad is not None:
            print("  ✕ 包损坏，首个坏件：%s" % bad)
            return 1
        for name in f.namelist():
            h12 = hashlib.sha256(f.read(name)).hexdigest()[:12]
            m = re.search(r"`" + re.escape(name) + r"`\s*=\s*`([0-9a-f]{12})", doc)
            if m:
                match = m.group(1) == h12
                ok &= match
                print("  %s %-44s 文档=%s 实际=%s"
                      % ("✓" if match else "✕", name, m.group(1), h12))
            elif h12 in doc:
                # app.js 与 app.<hash>.js 常以合并形式描述
                print("  ✓ %-44s 实际=%s（文档合并表述，含该哈希）" % (name, h12))
            else:
                ok = False
                print("  ✕ %-44s 实际=%s —— 文档未找到该文件条目" % (name, h12))

    print("\n结论：%s" % ("全部一致 ✓" if ok else "存在不一致 ✕，请回填文档"))
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1], sys.argv[2]))
