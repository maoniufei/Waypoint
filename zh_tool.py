"""Waypoint 一键汉化工具（本地批处理：扫描 -> 补 batch_extra.json -> 构建）。

在「一键重建中文.bat」中的用法：
  [1] 扫描未汉化文本（导出 待译清单.json）
      读取 Mods\\Binaries 的 mod 与 Modules 下的模块（module.json、settings.json），
      导出尚未汉化、纯英文的展示文本。
  [2] 构建汉化 exe（注入 + 校验 + 构建 + 替换）
      把 batch.json 与 batch_extra.json 注入三语 resx，检查 mod 与模块是否仍有缺译，
      再构建并替换 E:\\LocalExile\\Waypoint.exe；不会执行 git checkout / git pull。
      若仍有缺译，会写回 待译清单.json 并在替换 exe 前中止。
  [3] 显示本说明。

补译步骤：
  1. 先选 [1] 扫描，打开本目录的 待译清单.json。
  2. 把每条英文原文的译文追加到 batch_extra.json，格式：
       "English source": {"ru": "English source", "zh-CN": "中文译文"}
     没有已审校俄文时 ru 填英文回退；保留占位符、换行、命令、路径和内部值。
     新名称/术语先用 glossary.py lookup 查词，审校后用 glossary.py add 回填。
     不要手改 resx。
  3. 再选 [2]；它会自动包含刚补入 batch_extra.json 的 mod/模块译文并替换已安装的 exe。
     若 Waypoint 正在运行，[2] 会拒绝替换；可先用 build --out-only 在 out 生成 exe，
     正常关闭 Waypoint 后再替换。build 直接使用当前工作区，不会冲掉本地汉化源码。

其他命令：
    python -X utf8 zh_tool.py scan            同 [1]
    python -X utf8 zh_tool.py build           同 [2]
    python -X utf8 zh_tool.py build --out-only 只构建 out/Waypoint.exe，不替换已安装的 exe
    python -X utf8 zh_tool.py audit           只读校验三语资源、本地 batch 与无待译
    python -X utf8 zh_tool.py help            显示本说明（同 [3]）

完整操作流程、字典/测试/安装要求见 ../Agents/docs/handbook/workflows/waypoint.md；路径固定为本工具所在目录与 E:\\LocalExile。
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
RES = HERE / "src/Launcher.Core/Resources"
MODS = Path("E:/LocalExile/Mods/Binaries")
MODULES = Path("E:/LocalExile/Modules")
INSTALL_EXE = Path("E:/LocalExile/Waypoint.exe")
BACKUP = Path("E:/LocalExile/自行备份")
BATCH = HERE / "batch.json"
EXTRA = HERE / "batch_extra.json"
TODO = HERE / "待译清单.json"
CJK = re.compile(r"[\u4e00-\u9fff]")
RESX = ("Strings.resx", "Strings.ru.resx", "Strings.zh-CN.resx")
MODULE_TREE_SKIP = {"bin", "obj", ".git", "Source", "Binaries"}


def key_of(s: str) -> str:
    """与 Localization.cs / add-translations.py 完全一致：SHA256(UTF8, LF) 前 12 位。"""
    return "Text_" + hashlib.sha256(s.replace("\r\n", "\n").encode("utf-8")).hexdigest()[:12]


def zh_keys() -> set:
    root = ET.parse(RES / "Strings.zh-CN.resx").getroot()
    return {d.attrib["name"] for d in root.findall("data")}


def load_batch() -> dict:
    """合并 batch.json 与 batch_extra.json；同名 key 以 batch_extra 为准。"""
    merged = {}
    for p in (BATCH, EXTRA):
        if p.exists():
            merged.update(json.loads(p.read_text(encoding="utf-8")))
    return merged


def _csharp_unescape(raw: str) -> str:
    """还原 GameSystems.cs 中普通字符串字面量的转义（内置模块说明目前只用双引号字符串）。"""
    escapes = {"n": "\n", "r": "\r", "t": "\t", "0": "\0", "a": "\a", "b": "\b", "f": "\f", "v": "\v",
               "\\": "\\", '"': '"', "'": "'"}

    def unescape(match):
        value = match.group(1)
        if value[0] in ("u", "x") and len(value) > 1:
            return chr(int(value[1:], 16))
        return escapes.get(value, value)

    return re.sub(r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{1,4}|.)", unescape, raw)


def shipped_module_descriptions() -> dict:
    """读取 Waypoint 内置的模块说明回退表；模块清单省略说明时，界面显示的就是这些文本。"""
    source_path = HERE / "src/Launcher.Core/GameSystems.cs"
    try:
        source = source_path.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    anchor = "static readonly Dictionary<string, string> ShippedDescriptions"
    start = source.find(anchor)
    if start < 0:
        return {}
    start = source.find("{", start)
    end = source.find("};", start)
    if start < 0 or end < 0:
        return {}
    entry = re.compile(r'\[\s*"((?:\\.|[^"\\])*)"\s*\]\s*=\s*"((?:\\.|[^"\\])*)"\s*,')
    return {_csharp_unescape(m[1]): _csharp_unescape(m[2]) for m in entry.finditer(source[start + 1:end])}


def module_folders() -> list:
    """按 GameSystems.Manifests 的规则查找 Modules/**/module.json（跳过构建目录，不进入子模块）。"""
    if not MODULES.is_dir():
        return []
    found = []
    for root, dirs, files in os.walk(MODULES):
        dirs[:] = sorted(d for d in dirs if d not in MODULE_TREE_SKIP)
        if "module.json" in files:
            found.append(Path(root))
            dirs[:] = []  # Waypoint 在该目录找到清单后不再向下查找。
    return found


def module_title_source(module_id: str, name) -> str:
    """与 GameSystem.TitleSource 一致：显式 name，或由未提供 name 的模块 ID 生成显示原文。"""
    title = name if isinstance(name, str) else module_id
    if title != module_id:
        return title
    if module_id == "Game":
        return "Core game rules"
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", title).replace("Npc ", "NPC ")


def cached_listing_texts() -> set:
    """Waypoint 浏览页显示的仓库／社区目录 mod 名与简介（读取本机 mod-cache 快照）。

    浏览列表的 BrowseItem.Title/Description 调用 L.Text(Listing.Name/Description) 查表；已安装
    mod 的 mod.json 可能已被本地化包写成中文，只看 Mods/Binaries 会漏掉上游清单里的英文
    name/description（例如社区目录里的 QOL Mods 1.5.0 简介）。缓存不存在或不可读时静默跳过。
    """
    out = set()
    data_dirs = []
    if os.environ.get("WAYPOINT_DATA"):
        data_dirs.append(Path(os.environ["WAYPOINT_DATA"]))
    if os.environ.get("LOCALAPPDATA"):
        data_dirs.append(Path(os.environ["LOCALAPPDATA"]) / "EmulatorWorkspaceLauncher")
    seen = set()
    for data_dir in data_dirs:
        cache = data_dir / "mod-cache"
        try:
            cache = cache.resolve()
        except OSError:
            continue
        if cache in seen or not cache.is_dir():
            continue
        seen.add(cache)
        rows = []
        cc = cache / "community-catalogue.json"
        if cc.exists():
            try:
                raw = json.loads(cc.read_text(encoding="utf-8")).get("RawJson")
                doc = json.loads(raw) if isinstance(raw, str) else None
                if isinstance(doc, dict):
                    for key in ("mods", "leceV1"):
                        if isinstance(doc.get(key), list):
                            rows.extend(doc[key])
            except (OSError, ValueError, TypeError):
                pass
        for p in sorted(cache.glob("repo-*.json")):
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            if isinstance(doc, dict) and isinstance(doc.get("Mods"), list):
                rows.extend(doc["Mods"])
        for row in rows:
            if not isinstance(row, dict):
                continue
            for field in ("name", "description", "Name", "Description"):
                v = row.get(field)
                if isinstance(v, str) and v.strip():
                    out.add(v)
    return out


def collect_texts() -> set:
    """提取所有 mod 与模块中会被 L.Text 查表、因而可经 resx 汉化的显示文本（去重）。

    字段规则来自源码：
      mod.json: name, description
      module.json: name（缺省时按 GameSystem.TitleSource 推导）, description（缺省时取内置说明）
      settings.json: label, description, unit, options 的字符串项 / options[].label
        （与 ModSettingsForm.Parse 一致：纯字符串选项的显示文本就是字符串本身；
         带 value 的对象没有 label 时显示 value 本身。内部 value 仍保持原样。）
      递归路径：group.settings / list.item / map.value
    """
    out = set()

    def walk(d):
        if not isinstance(d, dict):
            return
        t = d.get("type")
        for f in ("label", "description", "unit"):
            v = d.get(f)
            if isinstance(v, str) and v.strip():
                out.add(v)
        opts = d.get("options")
        if isinstance(opts, list):
            for o in opts:
                if isinstance(o, dict):
                    # 与 ModSettingsForm.Parse 一致：只有带 value 的对象是选项；
                    # label 缺省时显示 value 本身，因此字符串 value 也是可汉化文本。
                    if "value" not in o:
                        continue
                    label = o.get("label")
                    if isinstance(label, str) and label.strip():
                        out.add(label)
                    elif isinstance(o["value"], str) and o["value"].strip():
                        out.add(o["value"])
                elif isinstance(o, str) and o.strip():
                    # options: ["Easy", ...]——纯字符串选项的值即显示文本（界面用 L.Text 查表，
                    # 保存的 value 仍是原字符串，不需要改动 settings.json）。
                    out.add(o)
        if t == "group" and isinstance(d.get("settings"), dict):
            for x in d["settings"].values():
                walk(x)
        elif t == "list" and isinstance(d.get("item"), dict):
            walk(d["item"])
        elif t == "map" and isinstance(d.get("value"), dict):
            walk(d["value"])

    for m in sorted(MODS.iterdir()):
        if not m.is_dir():
            continue
        mj = m / "mod.json"
        if mj.exists():
            try:
                d = json.loads(mj.read_text(encoding="utf-8"))
            except Exception:
                d = {}
            for f in ("name", "description"):
                v = d.get(f)
                if isinstance(v, str) and v.strip():
                    out.add(v)
        sj = m / "settings.json"
        if sj.exists():
            try:
                sd = json.loads(sj.read_text(encoding="utf-8"))
            except Exception:
                sd = {}
            st = sd.get("settings")
            if isinstance(st, dict):
                for x in st.values():
                    walk(x)

    # Waypoint 的模块页与联盟模块设置也使用同一份 resx；Modules 下的清单不在 Mods\Binaries 中。
    shipped_descriptions = shipped_module_descriptions()
    for m in sorted(module_folders()):
        module_id = m.name
        d = {}
        mj = m / "module.json"
        if mj.exists():
            try:
                d = json.loads(mj.read_text(encoding="utf-8-sig"))
            except Exception:
                d = {}
        title = module_title_source(module_id, d.get("name"))
        if isinstance(title, str) and title.strip():
            out.add(title)
        description = d.get("description")
        if not isinstance(description, str):
            description = ""
        if not description:
            description = shipped_descriptions.get(module_id, "")
        if description.strip():
            out.add(description)
        sj = m / "settings.json"
        if sj.exists():
            try:
                sd = json.loads(sj.read_text(encoding="utf-8-sig"))
            except Exception:
                sd = {}
            st = sd.get("settings")
            if isinstance(st, dict):
                for x in st.values():
                    walk(x)
    out.update(cached_listing_texts())
    return out


def menu():
    """打印中文菜单（由 Python 输出，UTF-8，避免 cmd 代码页乱码）。"""
    print()
    print("  ==========================================")
    print("   Waypoint 一键汉化工具（模式 A）")
    print("  ==========================================")
    print("   [1] 扫描未汉化文本（导出待译清单）")
    print("   [2] 构建汉化 exe（注入+校验+构建+替换；不会 git pull）")
    print("   [3] 显示说明（1 扫描 → 补 batch_extra.json → 2 构建）")
    print("   [0] 退出")
    print("  流程文件: ../Agents/docs/handbook/workflows/waypoint.md")
    print()


def scan():
    texts = collect_texts()
    known = zh_keys()
    batch = load_batch()
    # 真正待译：key 不在 zh-CN 目录、文本不含中文、且尚未在 batch/batch_extra 中
    missing = sorted(s for s in texts if key_of(s) not in known and not CJK.search(s) and s not in batch)
    TODO.write_text(json.dumps(missing, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"可汉化文本(去重) : {len(texts)}")
    print(f"已汉化           : {sum(1 for s in texts if key_of(s) in known)}")
    print(f"待译(纯英文)     : {len(missing)}")
    print(f"已写出待译清单   : {TODO}")
    if missing:
        print("\n--- 待译清单 ---")
        for s in missing:
            print("  -", s[:100])
        print("\n请把 待译清单.json 发给助手翻译，译文会写入 batch_extra.json。")


def run(cmd):
    print(">", " ".join(str(x) for x in cmd))
    return subprocess.run([str(x) for x in cmd], cwd=HERE)


def waypoint_running() -> bool:
    # tasklist 在中文 Windows 输出 GBK；进程名是 ASCII，直接按 bytes 匹配以避免解码错误。
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Waypoint.exe"], capture_output=True)
        out = r.stdout or b""
    except Exception:
        return False
    return b"Waypoint.exe" in out


def build(out_only: bool = False):
    if waypoint_running() and not out_only:
        print("检测到 Waypoint.exe 正在运行，请先关闭它再构建。")
        print("（也可运行 python zh_tool.py build --out-only 只生成 out/Waypoint.exe，不替换正在使用的 exe。）")
        return
    BACKUP.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    # 1) 备份当前 resx 与 exe
    for f in RESX:
        shutil.copy2(RES / f, BACKUP / f"{f}.prebuild-{stamp}")
    if not out_only and INSTALL_EXE.exists():
        shutil.copy2(INSTALL_EXE, BACKUP / f"Waypoint-{stamp}-before.exe")
    print("已备份当前 resx 与 exe 到 自行备份。")

    # 2) 确认内嵌下载器在位
    if not (HERE / "tools/bundled/DepotDownloader-windows-x64.zip").exists():
        print("缺少 tools/bundled/DepotDownloader-windows-x64.zip，构建将不含内嵌下载器；请先补齐。")
        return

    # 3) 合并本地的 batch.json + batch_extra.json 并注入三语 resx
    #    直接使用当前工作区，不执行 git checkout / git pull：本地化源码与未提交译文都保留。
    merged = load_batch()
    merged_file = HERE / "_merged_batch.json"
    merged_file.write_text(json.dumps(merged, ensure_ascii=False, indent=1), encoding="utf-8")
    if run(["python", "tools/add-translations.py", "_merged_batch.json"]).returncode != 0:
        print("注入译文失败，已中止。")
        return

    # 4) 当前 mod 的纯英文展示文本必须已经落到本地 zh-CN 资源里
    texts = collect_texts()
    known = zh_keys()
    missing = sorted(s for s in texts if not CJK.search(s) and key_of(s) not in known)
    if missing:
        TODO.write_text(json.dumps(missing, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"仍有 {len(missing)} 条待译文本（已写入 待译清单.json），已中止（exe 未替换）。")
        return

    # 5) 官方完整性校验（退出码须为 0）
    if run(["python", "tools/missing-translations.py"]).returncode != 0:
        print("本地化校验未通过，已中止（exe 未替换）。")
        return

    # 6) 版本号：取最新 git tag，失败则用当前 exe 版本
    ver = subprocess.run(
        ["git", "describe", "--tags", "--abbrev=0"], cwd=HERE,
        capture_output=True, text=True,
    ).stdout.strip().lstrip("v") or "0.26.0"
    print("构建版本:", ver)

    # 7) 构建并按需替换 exe
    if run(["dotnet", "publish", "src/Waypoint", "-c", "Release", "-o", "out", f"-p:Version={ver}"]).returncode != 0:
        print("构建失败，已中止（exe 未替换）。")
        return
    built = HERE / "out/Waypoint.exe"
    if not built.exists():
        print("未找到构建产物 out/Waypoint.exe，已中止。")
        return
    if out_only:
        print("完成：已生成", built, "（--out-only，未替换", INSTALL_EXE, "）。")
        return
    shutil.copy2(built, INSTALL_EXE)
    merged_file.unlink(missing_ok=True)  # 清理构建临时文件
    print("完成：已用汉化 exe 覆盖", INSTALL_EXE)


def audit():
    """只读检查：三语资源一致、等于 HEAD + 本地 batch、无外部引用，且当前没有待译文本。"""
    def parse(raw: bytes):
        return {d.attrib["name"]: (d.find("value").text or "") for d in ET.fromstring(raw).findall("data")}

    paths = [f"src/Launcher.Core/Resources/{f}" for f in RESX]
    actual = [parse((HERE / p).read_bytes()) for p in paths]
    upstream = []
    for p in paths:
        r = subprocess.run(["git", "show", f"HEAD:{p}"], cwd=HERE, capture_output=True)
        if r.returncode != 0:
            print("FAIL: 无法读取 git HEAD 基线:", p)
            return 1
        upstream.append(parse(r.stdout))
    errors = []
    if not (actual[0].keys() == actual[1].keys() == actual[2].keys()):
        errors.append(f"三语资源键集合不一致: {[len(d) for d in actual]}")
    for name, catalog in zip(RESX, actual):
        empty = sum(1 for value in catalog.values() if not value.strip())
        if empty:
            errors.append(f"{name} 有 {empty} 条空译文")
    merged = load_batch()
    for i, language in enumerate(("en", "ru", "zh-CN")):
        expected = dict(upstream[i])
        for source, value in merged.items():
            expected[key_of(source)] = source if language == "en" else value.get(language, "")
        if expected != actual[i]:
            diff = len(set(expected.items()) ^ set(actual[i].items()))
            errors.append(f"{language}: 资源不等于 HEAD 上游 + 本地 batch（{diff} 处差异；译文必须先写入 batch_extra.json 再 build）")
    for name in RESX:
        for el in ET.parse(RES / name).getroot():
            if el.tag == "metadata" or (el.tag == "data" and set(el.attrib) - {"name", "{http://www.w3.org/XML/1998/namespace}space"}):
                errors.append(f"{name} 含外部引用/类型属性")
                break
    texts = collect_texts()
    known = set(actual[2])
    missing = sorted(s for s in texts if not CJK.search(s) and key_of(s) not in known)
    if missing:
        errors.append(f"仍有 {len(missing)} 条纯英文 mod/模块展示文本没有本地 zh-CN 资源")
    if errors:
        for e in errors:
            print("FAIL:", e)
        return 1
    print(f"PASS: 三语资源各 {len(actual[0])} 条，键一致、无空值，全部等于 HEAD 上游 + 本地 batch（{len(merged)} 条），无外部引用")
    print(f"PASS: 当前 mod/模块展示文本 {len(texts)} 条；纯英文 {sum(1 for s in texts if not CJK.search(s))} 条均在本地 zh-CN 资源中")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "scan":
        scan()
    elif cmd == "build":
        build(out_only="--out-only" in sys.argv[2:])
    elif cmd == "audit":
        sys.exit(audit())
    elif cmd == "menu":
        menu()
    elif cmd == "help":
        print(__doc__)
    else:
        print(__doc__)
