"""vm_deploy.sh から呼ぶ。VM の Python 標準ライブラリだけで動かす。値（秘密）は表示しない。

vm_config.py <フォルダ> <HA の URL> <要約の待受> <ポート>  標準入力のトークン（空なら今の値）で .env を、
    deploy/ha_entities.json で data/layout.json を HA 経由の形にする
vm_config.py --report <ha_entities.json>   標準入力の `src.cli status` の JSON を短く表示し、足りない・読めていない機器があれば 1
vm_config.py --summary <ha_entities.json>  標準入力の要約（/api/summary）で同じことをする。自動制御の周期が回っているかも見る
"""
import json
import os
import sys
from pathlib import Path


def update_env(path: Path, values: dict) -> None:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines()
             if line.partition("=")[0].strip() not in values]
    write(path, "\n".join(lines + [f"{k}={v}" for k, v in values.items()]) + "\n")


def update_layout(path: Path, entities: dict) -> None:
    layout = json.loads(path.read_text(encoding="utf-8"))
    devices = {d["id"]: d for d in layout["devices"] if d["type"] in ("sharp_aircon", "sharp_air_purifier")}
    if set(devices) != set(entities):
        raise SystemExit(f"間取りの機器 {sorted(devices)} と deploy/ha_entities.json の機器 {sorted(entities)} が違います")
    for key, device in devices.items():
        device["ha_entities"] = entities[key]
    write(path, json.dumps(layout, ensure_ascii=False, indent=2) + "\n")


def write(path: Path, text: str) -> None:
    """途中で失敗しても元のファイルを壊さない。持ち主と権限は元のまま。"""
    old = path.stat()
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    if hasattr(os, "chown"):
        os.chown(tmp, old.st_uid, old.st_gid)
    os.chmod(tmp, old.st_mode & 0o777)
    tmp.replace(path)


def line(name, ok, is_on, rest) -> None:
    print(f"{name}: {'読めた' if ok else '読めていない'} / 電源 {'入' if is_on else '切'} / {rest}")


def report(snapshot: dict, entities: dict) -> bool:
    aircons = snapshot.get("aircons") or []
    for a in aircons:
        line(a["name"], not a["stale"], a["is_on"],
             f"モード {a['operation_mode']} / 設定 {a['target_temperature']} / 室温 {a['internal_temperature']}")
    p = snapshot.get("air_purifier")
    if p is not None:
        line("空気清浄機", not p["stale"], p["is_on"], f"温度 {p['temperature']} / 湿度 {p['humidity']}")
    expected = sorted(k for k, row in entities.items() if "climate" in row)
    return (sorted(a["device_id"] for a in aircons if not a["stale"]) == expected
            and (p is not None and not p["stale"] or len(expected) == len(entities)))


def report_summary(summary: dict, entities: dict) -> bool:
    print(f"自動制御 {'オン' if summary['auto_control_enabled'] else 'オフ'} / 周期 {'回っている' if summary['loop_alive'] else '止まっている'}")
    for u in summary["units"]:
        line(u["name"], u["read_ok"] is True, u["is_on"], f"モード {u['mode']} / 設定 {u['target']} / 判断 {u['message'] or 'まだ'}")
    return summary["loop_alive"] is True and sorted(u["id"] for u in summary["units"] if u["read_ok"] is True) == sorted(entities)


def main(argv) -> int:
    if argv[:1] in (["--report"], ["--summary"]):
        entities = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        return 0 if (report if argv[0] == "--report" else report_summary)(json.load(sys.stdin), entities) else 1
    root, url, host, port = argv
    token = sys.stdin.read().strip()
    values = {"DEVICE_BACKEND": "homeassistant", "HA_URL": url, "WEB_SUMMARY_HOST": host, "WEB_SUMMARY_PORT": port}
    if token:
        if any(c.isspace() for c in token):
            raise SystemExit("HA_TOKEN に空白か改行が混じっています")
        values["HA_TOKEN"] = token
    update_env(Path(root) / ".env", values)
    update_layout(Path(root) / "data" / "layout.json",
                  json.loads((Path(root) / "deploy" / "ha_entities.json").read_text(encoding="utf-8")))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
