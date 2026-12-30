#!/usr/bin/env python3
"""クラスタの各ノードが正常に動いているかを調べる（読み取りだけ。kubectl を使う）。
使い方: python3 check-nodes.py [prod|dev ...] [--ssh]   ※省略すると prod と dev の両方
  --ssh  各ノードに SSH して、NVMe の割り込み抜け（completion polled）の回数も調べる（NOPASSWD sudo が必要）
終了コード: 0 = 正常、1 = 注意あり、2 = 異常あり
見かた・対処: docs/operations/nodes.md
"""
import argparse
import json
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

# あるはずのノード。API が応答しないときもノードを直接調べられるよう、IP も持っておく
NODES = {
    "prod": {"sirius": "192.168.3.124", "capella": "192.168.3.126", "spica": "192.168.3.127"},
    "dev": {"altair": "192.168.3.125"},
}
CONTROL_PLANE = ("etcd", "kube-apiserver", "kube-controller-manager", "kube-scheduler")

# しきい値。SMC の温度とファンは charts/kube-prometheus-stack/values.yaml のアラートと同じ
CPU_MHZ_MIN = 600          # 正常は 800 以上、SMC の強制減速で約 220
SMC_TEMP_MAX = 90          # ℃
SMC_LABELS = ("TC0F", "TC0E", "TCXC", "TPCD")
FAN_RPM_MAX = 4000
LOAD_PER_CPU_MAX = 2       # 5 分平均 ÷ コア数
MEM_AVAILABLE_MIN = 10     # %
DISK_USED_WARN, DISK_USED_FAIL = 80, 90   # %
CLOCK_DIFF_MAX = 30        # 秒（この端末の時計との差）
RESTART_RECENT = 3600      # 秒。これより新しい再起動は注意にする

OK, WARN, FAIL = 0, 1, 2
MARK = {OK: "OK  ", WARN: "注意", FAIL: "異常"}


class Report:
    def __init__(self):
        self.worst = OK

    def add(self, level, item, detail):
        self.worst = max(self.worst, level)
        print(f"  [{MARK[level]}] {item}: {detail}")


def run(cmd, timeout):
    """(成功したか, 標準出力, エラーの最後の行) を返す"""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "", f"{timeout} 秒以内に応答なし"
    err = p.stderr.strip().splitlines()
    return p.returncode == 0, p.stdout, err[-1] if err else f"終了コード {p.returncode}"


def kubectl(context, *args):
    return run(["kubectl", "--context", context, "--request-timeout=10s", *args], 30)


def age(timestamp):
    t = datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return time.time() - t.timestamp()


def duration(sec):
    if sec < 3600:
        return f"{int(sec // 60)} 分"
    return f"{int(sec // 3600)} 時間" if sec < 86400 else f"{int(sec // 86400)} 日"


def check_node_object(rep, node):
    conds = {c["type"]: c for c in node["status"]["conditions"]}
    ready = conds.get("Ready", {})
    if ready.get("status") == "True":
        rep.add(OK, "Ready", f"{duration(age(ready['lastTransitionTime']))}前から")
    else:
        rep.add(FAIL, "Ready", f"{ready.get('status')} {ready.get('message', '')}")
    bad = [f"{t}={c['status']}" for t, c in conds.items() if t != "Ready" and c["status"] != "False"]
    if bad:
        rep.add(FAIL, "ノードの状態", "、".join(bad))
    if node["spec"].get("unschedulable"):
        rep.add(WARN, "cordon", "Pod が割り当てられない状態（kubectl uncordon で戻す）")
    taints = [t["key"] for t in node["spec"].get("taints", []) if t["key"] != "node.kubernetes.io/unschedulable"]
    if taints:
        rep.add(WARN, "taint", "、".join(taints))


def check_pods(rep, name, pods):
    mine = [p for p in pods if p["spec"].get("nodeName") == name]
    names = {p["metadata"]["name"] for p in mine if p["metadata"]["namespace"] == "kube-system"}
    problems = 0
    for c in CONTROL_PLANE:
        if f"{c}-{name}" not in names:
            problems += 1
            rep.add(FAIL, "Pod", f"{c}-{name} が無い")
    for p in mine:
        meta, status = p["metadata"], p["status"]
        ns = meta["namespace"]
        label = f"{ns}/{meta['name']}"
        level = FAIL if ns == "kube-system" else WARN
        if status.get("phase") == "Succeeded":
            continue
        if status.get("phase") == "Failed":
            # Job の失敗はノードの問題とは限らないので、追い出し（Evicted）だけ見る
            if status.get("reason") == "Evicted":
                problems += 1
                rep.add(WARN, "Pod", f"{label} が追い出された（Evicted）")
            continue
        if meta.get("deletionTimestamp"):
            if age(meta["deletionTimestamp"]) > 0:   # 猶予の期限を過ぎた
                problems += 1
                rep.add(level, "Pod", f"{label} が Terminating のまま")
            continue
        if not any(c["type"] == "Ready" and c["status"] == "True" for c in status.get("conditions", [])):
            problems += 1
            rep.add(level, "Pod", f"{label} が Ready でない（{status.get('phase')}）")
            continue
        for c in status.get("containerStatuses", []):
            finished = c.get("lastState", {}).get("terminated", {}).get("finishedAt")
            if finished and age(finished) < RESTART_RECENT:
                problems += 1
                rep.add(WARN, "Pod", f"{label} の {c['name']} が {duration(age(finished))}前に再起動した")
    if not problems:
        rep.add(OK, "Pod", f"{len(mine)} 個に問題なし")


def check_apiserver(rep, context, ip):
    # VIP を通さず、このノードの apiserver に直接聞く（etcd につながるかも含む）
    ok, out, err = kubectl(context, "--server", f"https://{ip}:6443", "get", "--raw", "/readyz")
    if ok and out.strip() == "ok":
        rep.add(OK, "apiserver・etcd", "readyz ok")
    else:
        rep.add(FAIL, "apiserver・etcd", err)


def fetch_metrics(ip):
    """node-exporter の値を {名前: [(ラベル, 値), ...]} で返す"""
    # 自宅の LAN 内なのでプロキシは使わない
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://{ip}:9100/metrics", timeout=10) as r:
        text = r.read().decode()
    metrics = {}
    for line in text.splitlines():
        m = re.match(r"(\w+)(?:\{(.*)\})? (\S+)$", line)
        if m:
            labels = dict(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', m[2] or ""))
            metrics.setdefault(m[1], []).append((labels, float(m[3])))
    return metrics


def check_metrics(rep, ip):
    try:
        m = fetch_metrics(ip)
    except (OSError, ValueError) as e:
        rep.add(FAIL, "node-exporter", f"値を取れない（{e}）。以下の項目は調べていない: CPU・温度・メモリ・ディスク・時計")
        return

    def value(name):
        return m[name][0][1] if name in m else None

    def judge(item, val, bad, text, level=WARN):
        if val is None:
            rep.add(WARN, item, "値が無い")
        else:
            rep.add(level if bad(val) else OK, item, text(val))

    mhz = [v / 1e6 for _, v in m.get("node_cpu_scaling_frequency_hertz", [])]
    judge("CPU 周波数", max(mhz, default=None), lambda v: v < CPU_MHZ_MIN,
          lambda v: f"最大 {v:.0f} MHz" + ("（SMC の強制減速の疑い）" if v < CPU_MHZ_MIN else ""), FAIL)

    smc = {(l["chip"], l["sensor"]): l["label"].strip() for l, _ in m.get("node_hwmon_sensor_label", [])
           if l["label"].strip() in SMC_LABELS}
    temps = [(v, smc[l["chip"], l["sensor"]]) for l, v in m.get("node_hwmon_temp_celsius", [])
             if (l["chip"], l["sensor"]) in smc]
    judge("SMC 温度", max(temps, default=None), lambda t: t[0] > SMC_TEMP_MAX,
          lambda t: f"最大 {t[0]:.0f}℃（{t[1]}）", FAIL)
    judge("ファン", max((v for _, v in m.get("node_hwmon_fan_rpm", [])), default=None),
          lambda v: v > FAN_RPM_MAX, lambda v: f"{v:.0f} rpm", FAIL)

    cpus = len({l["cpu"] for l, _ in m.get("node_cpu_seconds_total", [])}) or 1
    judge("load average", value("node_load5"), lambda v: v / cpus > LOAD_PER_CPU_MAX,
          lambda v: f"{v:.2f}（5 分平均、{cpus} コア）")

    total, avail = value("node_memory_MemTotal_bytes"), value("node_memory_MemAvailable_bytes")
    judge("メモリ", avail / total * 100 if total and avail is not None else None,
          lambda v: v < MEM_AVAILABLE_MIN, lambda v: f"空き {v:.0f}%")

    size = {l["mountpoint"]: v for l, v in m.get("node_filesystem_size_bytes", [])}
    readonly = {l["mountpoint"] for l, v in m.get("node_filesystem_readonly", []) if v}
    disks = {}   # 同じデバイスの bind マウントは 1 つにまとめる
    for l, v in m.get("node_filesystem_avail_bytes", []):
        if l["fstype"] in ("ext4", "xfs", "vfat") and size.get(l["mountpoint"]):
            disks.setdefault(l["device"], (l["mountpoint"], 100 - v / size[l["mountpoint"]] * 100))
    if not disks:
        rep.add(WARN, "ディスク", "値が無い")
    for mount, used in disks.values():
        level = FAIL if used > DISK_USED_FAIL else WARN if used > DISK_USED_WARN else OK
        if mount in readonly:
            rep.add(FAIL, f"ディスク {mount}", "読み取り専用になっている（I/O エラーの疑い）")
        else:
            rep.add(level, f"ディスク {mount}", f"使用 {used:.0f}%")

    now, sync = value("node_time_seconds"), value("node_timex_sync_status")
    judge("時計", None if now is None or sync is None else now - time.time(),
          lambda v: abs(v) > CLOCK_DIFF_MAX or not sync,
          lambda v: f"この端末との差 {abs(v):.0f} 秒・" + ("同期済み" if sync else "NTP と同期していない"))
    boot = value("node_boot_time_seconds")
    if now is not None and boot is not None:
        up = now - boot
        rep.add(WARN if up < RESTART_RECENT else OK, "起動", f"{duration(up)}前")


def check_nvme(rep, name):
    ok, out, err = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", name,
                        "sudo -n journalctl -k -b 0 --no-pager"], 60)
    if not ok:
        rep.add(WARN, "NVMe の割り込み抜け", f"調べられない（{err}）")
        return
    n = out.count("completion polled")
    rep.add(FAIL if n else OK, "NVMe の割り込み抜け", f"今回の起動から {n} 回")


def check_cluster(rep, context, use_ssh):
    print(f"\n##### {context}")
    ok, out, err = kubectl(context, "get", "nodes", "-o", "json")
    nodes = {n["metadata"]["name"]: n for n in json.loads(out)["items"]} if ok else None
    if nodes is None:
        rep.add(FAIL, "API", f"ノードの一覧を取れない（{err}）。ノードを直接調べる")
    ok, out, err = kubectl(context, "get", "pods", "-A", "-o", "json") if nodes is not None else (False, "", "")
    pods = json.loads(out)["items"] if ok else None
    if nodes is not None and pods is None:
        rep.add(FAIL, "API", f"Pod の一覧を取れない（{err}）")

    targets = dict(NODES[context])
    for name, n in (nodes or {}).items():
        for a in n["status"]["addresses"]:
            if a["type"] == "InternalIP":
                targets[name] = a["address"]
    for name, ip in targets.items():
        kernel = f" {nodes[name]['status']['nodeInfo']['kernelVersion']}" if nodes and name in nodes else ""
        print(f"\n{name}（{ip}{kernel}）")
        if nodes is not None:
            if name in nodes:
                check_node_object(rep, nodes[name])
            else:
                rep.add(FAIL, "Ready", "クラスタに登録されていない")
        if pods is not None:
            check_pods(rep, name, pods)
        check_apiserver(rep, context, ip)
        check_metrics(rep, ip)
        if use_ssh:
            check_nvme(rep, name)


def main():
    ap = argparse.ArgumentParser(description="クラスタの各ノードが正常に動いているかを調べる（読み取りだけ）")
    ap.add_argument("context", nargs="*", help="prod・dev（省略すると両方）")
    ap.add_argument("--ssh", action="store_true", help="SSH して NVMe の割り込み抜けも調べる")
    args = ap.parse_args()
    contexts = args.context or list(NODES)
    for c in contexts:
        if c not in NODES:
            ap.error(f"{c} は無い（{'・'.join(NODES)} のどれか）")
    rep = Report()
    for c in contexts:
        check_cluster(rep, c, args.ssh)
    print("\n結果: " + {OK: "すべて正常", WARN: "注意あり", FAIL: "異常あり"}[rep.worst])
    sys.exit(rep.worst)


if __name__ == "__main__":
    main()
