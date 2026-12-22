#!/usr/bin/env python3
"""发版一致性校验：manifest / README / CHANGELOG / fnpack.json 四处版本与产物一致。

用途：发版前一键核对，避免「manifest 已 1.3.8、README 徽章还 1.3.7、fnpack 指向旧包」。
不联网、不改任何文件。

用法：
    python3 scripts/check_release_consistency.py [--root .] [--fpk out/xxx.fpk]

退出码：0 = 一致（或 fnpack.json 不存在而跳过）；1 = 有不一致。
"""
import argparse
import hashlib
import json
import os
import re
import sys

OK, BAD = "OK  ", "FAIL"


def read(path):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def manifest_version(root):
    txt = read(os.path.join(root, "manifest"))
    m = re.search(r"^version\s*=\s*(\S+)\s*$", txt, re.M)
    return m.group(1) if m else None


def manifest_appname(root):
    txt = read(os.path.join(root, "manifest"))
    m = re.search(r"^appname\s*=\s*(\S+)\s*$", txt, re.M)
    return m.group(1) if m else None


def manifest_checksum(root):
    txt = read(os.path.join(root, "manifest"))
    m = re.search(r"^checksum\s*=\s*(\S+)\s*$", txt, re.M)
    return m.group(1) if m else None


def readme_versions(root):
    txt = read(os.path.join(root, "README.md"))
    badge = re.search(r"version-([0-9][0-9.]*)-", txt)
    row = re.search(r"^\|\s*\*\*([0-9][0-9.]*)\*\*\s*\|", txt, re.M)
    return (badge.group(1) if badge else None), (row.group(1) if row else None)


def changelog_version(root):
    txt = read(os.path.join(root, "CHANGELOG.md"))
    m = re.search(r"^##\s*\[([0-9][0-9.]*)\]", txt, re.M)
    return m.group(1) if m else None


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check(root, fpk):
    errs = []
    ver = manifest_version(root)
    print("manifest version   : %s" % ver)
    if not ver:
        errs.append("manifest 里读不到 version")

    badge, row = readme_versions(root)
    print("README badge       : %s" % badge)
    print("README 版本表首行  : %s" % row)
    for label, v in (("README 徽章", badge), ("README 版本表", row)):
        if v != ver:
            errs.append("%s 是 %s，manifest 是 %s" % (label, v, ver))

    clog = changelog_version(root)
    print("CHANGELOG 首节     : %s" % clog)
    if clog != ver:
        errs.append("CHANGELOG 首节是 %s，manifest 是 %s" % (clog, ver))

    fnpack_path = os.path.join(root, "fnpack.json")
    if not os.path.exists(fnpack_path):
        print("fnpack.json        : 未提交，跳过")
    else:
        try:
            data = json.loads(read(fnpack_path))
        except Exception as e:
            errs.append("fnpack.json 解析失败：%s" % e)
            data = {}
        appname = manifest_appname(root)
        apps = data.get("apps") or {}
        app = apps.get(appname) if appname else None
        if not app:
            errs.append("fnpack.json apps 里没有 %s（schema_version=%r）" % (appname, data.get("schema_version")))
            app = {}
        if data.get("schema_version") != "2":
            errs.append("fnpack.json schema_version 必须是字符串 \"2\"，实际 %r" % data.get("schema_version"))
        rels = app.get("releases") or {}
        keys = sorted(rels, key=lambda v: [int(x) for x in re.findall(r"\d+", v)] or [0])
        top = keys[-1] if keys else None
        print("fnpack top release : %s" % top)
        if top != ver:
            errs.append("fnpack.json 最新 release 是 %s，manifest 是 %s" % (top, ver))
        print("fnpack releases    : %s" % (keys,))
        rel = rels.get(ver) or {}
        pkgs = rel.get("packages") or {}
        if ver not in rels:
            errs.append("fnpack.json 缺少 releases['%s']" % ver)
        elif not pkgs:
            errs.append("fnpack.json releases['%s'] 没有 packages" % ver)
        for arch, p in pkgs.items():
            want_sha = (p.get("sha256") or "").lower()
            want_size = p.get("size")
            print("fnpack %-5s sha256=%.12s size=%s url=%s" % (arch, want_sha or "(空)", want_size, p.get("download_url")))
            if not p.get("download_url"):
                errs.append("fnpack %s 缺 download_url" % arch)
            if fpk and os.path.exists(fpk):
                got_sha = sha256_of(fpk)
                got_size = os.path.getsize(fpk)
                if want_sha != got_sha:
                    errs.append("fnpack %s sha256 与实际 fpk 不一致" % arch)
                if want_size != got_size:
                    errs.append("fnpack %s size=%s 与实际 %d 不一致" % (arch, want_size, got_size))

    cs = manifest_checksum(root)
    tgz = os.path.join(root, "app.tgz")
    if cs and os.path.exists(tgz):
        got = hashlib.md5(open(tgz, "rb").read()).hexdigest()
        print("manifest checksum  : %s" % cs)
        print("app.tgz md5        : %s" % got)
        if cs != got:
            errs.append("manifest checksum 与 app.tgz md5 不一致（先跑一次 build 再校验）")

    if errs:
        for e in errs:
            print("%s %s" % (BAD, e))
        return 1
    print("%s 四处版本与产物一致" % OK)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--fpk", default="")
    a = ap.parse_args()
    return check(a.root, a.fpk)


if __name__ == "__main__":
    sys.exit(main())
