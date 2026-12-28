"""生成路线索引，并在投稿时限制允许更改的文件。仅使用 Python 标准库。"""
import argparse
import hashlib
import json
import math
import re
import subprocess
from pathlib import Path

MAPS = {
    "701001": ("家园", "home-pixel-v1", 8192),
    "200000": ("夏露露村", "village-pixel-v1", 2048),
    "100000": ("新芽山谷", "map-pixel-v1", 8192),
    "101000": ("弗利斯城邦", "map-pixel-v1", 8192),
}
PLAYER = re.compile(r"(采集|扫图|测试)/([a-zA-Z0-9-]{1,39})/([^/\\:<>\"|?*\x00-\x1f]{1,100})\.json")
LIMIT = 2 * 1024 * 1024


def require(condition, message):
    if not condition:
        raise ValueError(message)


def fields(value, allowed):
    require(type(value) is dict and value.keys() <= set(allowed.split()), "含未知字段或不是对象")


def unique(items):
    result = dict(items)
    require(len(items) == len(result), "字段重复")
    return result


def number(n, lo, hi):
    return type(n) in (int, float) and math.isfinite(n) and lo <= n <= hi


def location(m):
    fields(m, "id floor coordinateVersion")
    name, version, width = MAPS[m["id"]]
    require(m["floor"] == 0 and m["coordinateVersion"] == version, "地图或坐标版本不匹配")
    return name, width


def coordinates(p, width):
    require(all(number(p[k], 0, width - 0.001) for k in ("x", "y")), "坐标越界")


def validate(route, official):
    fields(route, "schemaVersion name description map autoPickup markEggs markKibo autoCombat combatTemplateName "
                  "characterSwitchEnabled characterSwitchSeconds points")
    require(route["schemaVersion"] in (4, 5), "请用新版助手导出")
    name = route["name"]
    require(isinstance(name, str) and 0 < len(name.strip()) <= 80 and name.strip() == name and name.startswith("【内置】") == official, "名称或内置前缀不符")
    desc = route.get("description", "")
    require(isinstance(desc, str) and len(desc) <= 100 and (official or desc.strip()), "请填写 1 到 100 字说明")
    for flag in ("autoPickup", "markEggs", "markKibo", "autoCombat", "characterSwitchEnabled"):
        require(type(route.get(flag, False)) is bool, flag + " 应为开关")
    if "characterSwitchEnabled" in route:
        require(route["schemaVersion"] == 5, "定时切人需要新版路线格式")
    if route.get("characterSwitchEnabled") or "characterSwitchSeconds" in route:
        require(route["schemaVersion"] == 5 and type(route["characterSwitchSeconds"]) is int
                and 1 <= route["characterSwitchSeconds"] <= 3600, "切人间隔无效")
    pts = route["points"]
    require(isinstance(pts, list) and 1 <= len(pts) <= 2000 and pts[0]["map"] == route["map"], "点位数或起始地图不符")
    mount = None
    moved = False
    for i, p in enumerate(pts):
        fields(p, "name map x y facingDegrees teleportId landing action preciseLanding landingRadius")
        require(isinstance(p["name"], str) and 0 < len(p["name"].strip()) <= 80, "点名无效")
        _, width = location(p["map"])
        require(type(p.get("preciseLanding", False)) is bool, "落脚开关无效")
        if "action" in p:
            fields(p, "name map action")
            a = p["action"]
            fields(a, "kind mountType slot seconds key")
            kind = a["kind"]
            require(kind in ("mount", "dismount", "descend", "ascend", "attack", "heavy-attack", "switch",
                             "skill", "seek-and-clear", "wait"), "不支持的动作")
            argument = {"mount": "mountType slot", "skill": "key", "switch": "slot",
                        "ascend": "seconds", "descend": "seconds", "wait": "seconds"}.get(kind, "")
            fields(a, "kind " + argument)
            if kind == "mount":
                require(mount is None and p["map"]["id"] != "200000", "不可重复骑乘或在夏露露村骑乘")
                mount = a["mountType"]
            elif kind == "dismount":
                require(mount is not None, "没有可退出的骑乘")
                mount = None
            elif kind in ("ascend", "descend"):
                require(mount == "flying", "飞行升降需要飞行坐骑")
            elif kind in ("heavy-attack", "seek-and-clear"):
                require(mount is None, "请先下坐骑")
            if kind in ("ascend", "descend", "wait"):
                require(number(a["seconds"], 0.001, 600 if kind == "wait" else 180), "动作时长越界")
            elif kind in ("mount", "switch"):
                require(type(a["slot"]) is int and 1 <= a["slot"] <= (8 if kind == "mount" else 3), "槽位无效")
                if kind == "mount":
                    require(a["mountType"] in ("flying", "ground"), "坐骑类型无效")
            elif kind == "skill":
                require(a["key"] in ("Q", "E", "R"), "技能键无效")
            elif kind == "seek-and-clear":
                require(route.get("autoCombat"), "索敌需开启自动战斗")
        elif "teleportId" in p:
            fields(p, "name map teleportId landing")
            if p.get("landing", {}).get("map", p["map"])["id"] == "200000":
                mount = None
            require(re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", p["teleportId"]), "无效传送点")
            if "landing" in p:
                landing = p["landing"]
                fields(landing, "map x y")
                coordinates(landing, location(landing["map"])[1])
        else:
            fields(p, "name map x y facingDegrees preciseLanding landingRadius")
            coordinates(p, width)
            require(number(p["facingDegrees"], 0, 360) and p["facingDegrees"] < 360, "朝向无效")
            if "landingRadius" in p:
                following = pts[i + 1] if i + 1 < len(pts) else None
                require(number(p["landingRadius"], 2, 7) and p.get("preciseLanding") and mount == "flying"
                        and isinstance(following, dict) and following.get("map") == p["map"]
                        and following.get("action") == {"kind": "dismount"},
                        "落点半径须为 2～7 像素，仅适用于同图飞行下骑前的精确落点")
            moved = True
    require(moved, "路线至少需一个移动点")
    return location(route["map"])[0]


def build(root):
    found, names, tracks = [], set(), set()
    require(not (root / "玩家路线").exists(), "请将旧投稿迁移到顶层的采集、扫图或测试目录")
    for section in ("助手内置", "采集", "扫图", "测试"):
        base = root / section
        require(base.is_dir() and not base.is_symlink(), "缺少路线目录或目录为链接")
        for file in sorted(base.rglob("*"), key=lambda f: f.relative_to(root).as_posix()):
            require(not file.is_symlink(), "不能使用符号链接")
            if file.is_dir() or file.name == ".gitkeep":
                continue
            path = file.relative_to(root).as_posix()
            official = section == "助手内置"
            m = PLAYER.fullmatch(path)
            require((official and file.parent == base and file.suffix == ".json") or m, "文件路径不符合投稿规范")
            require(file.is_file() and file.stat().st_size <= LIMIT, "文件超出 2 MiB")
            data = file.read_bytes()
            route = json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique)
            area = validate(route, official)
            track = json.dumps([{k:v for k,v in p.items() if k != "name"} for p in route["points"]], sort_keys=True)
            digest = hashlib.sha256(track.encode()).digest()
            key = route["name"].strip().casefold()
            require(key not in names and digest not in tracks, "同名或重复路线")
            names.add(key)
            tracks.add(digest)
            found.append(dict(name=route["name"], description=route.get("description", ""), map=area,
                              category=section if official else m[1], author="AzurAssistant" if official else m[2],
                              steps=len(route["points"]), path=path, sha256=hashlib.sha256(data).hexdigest()))
    text = json.dumps(dict(schemaVersion=1, routes=found), indent=2, ensure_ascii=False) + "\n"
    require(0 < len(found) <= 3000 and len(text.encode()) <= LIMIT, "目录为空或超过容量")
    return text.encode(), len(found)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--author")
    args = parser.parse_args()
    root = args.root
    if args.author:
        changed = subprocess.check_output(["git", "diff", "--name-only", "--no-renames", "-z", "HEAD^1", "HEAD"], cwd=root)
        paths = set(changed.decode().split("\0")) - {"", "index.json"}
        require(1 <= len(paths) <= 10, "每次投稿限 1 到 10 个路线文件")
        for path in paths:
            match = PLAYER.fullmatch(path)
            require(match and match[2].lower() == args.author.lower() and (root/path).is_file(),
                    "只允许提交本人账号目录的路线与自动生成的索引")
    data, count = build(root)
    index = root / "index.json"
    require(not index.is_symlink(), "索引不能是链接")
    if args.write:
        index.write_bytes(data)
    else:
        require(index.is_file() and index.stat().st_size <= LIMIT and index.read_bytes() == data,
                "请在仓库根目录运行 python tools/check.py --write")
    print(f"通过校验，共 {count} 条路线")


if __name__ == "__main__":
    main()
