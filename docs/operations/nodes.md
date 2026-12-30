# ノードの保守

**[Mac]** = kubectl を使う端末、**[node]** = 対象のノードに SSH。

## ノードの状態をまとめて調べる

```bash
# [Mac] 読み取りだけ。省略すると prod と dev の両方
python3 tools/nodes/check-nodes.py
python3 tools/nodes/check-nodes.py prod --ssh    # SSH して NVMe の割り込み抜け（completion polled）も調べる
```

- 調べるもの: Ready などの状態・cordon・taint、そのノードの Pod、apiserver と etcd（ノードごとの `/readyz`）、CPU 周波数・SMC の温度・ファン（下の「SMC による CPU の強制減速」）、load・メモリ・ディスク・時計・起動からの時間
- 終了コードは 0 = 正常、1 = 注意あり、2 = 異常あり。1 時間以内の再起動は「注意」になる
- API が応答しないときも、ノードの IP に直接つないで調べる。ノードや IP を変えたら、スクリプトの `NODES` も直す

## etcd の状態を見る（本番）

```bash
# [Mac] ETCD は稼働中の CP のどれか
ETCD=sirius
kubectl --context prod -n kube-system exec etcd-$ETCD -- etcdctl --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key endpoint health --cluster          # 3 つとも healthy
#   member list で ID を確認できる（endpoint health の代わりに member list）
```

## 1 台を再起動する（本番）

**1 台ずつ行う。** 1 台止まっている間は etcd の耐障害性が 0（もう 1 台止まるとクラスタ全体が止まる）。

```bash
# [Mac]
NODE=spica
kubectl --context prod get nodes                    # 3 台 Ready、etcd 3 つ healthy を先に確認
kubectl --context prod drain $NODE --ignore-daemonsets --delete-emptydir-data
ssh $NODE sudo reboot
kubectl --context prod wait --for=condition=Ready node/$NODE --timeout=600s
kubectl --context prod uncordon $NODE
kubectl --context prod get pods -A -o wide | grep -v -E 'Running|Completed'   # 見出しだけ
```

- drain が PDB で止まる場合は、そのアプリの replicas と PDB を確認する（本番は replicas 2 以上・PDB で 1 台ずつ）
- 次のノードに進む前に etcd の health を確認する

## 本番を全台停止する・起動する

停電対策や長期の不在などで、本番 3 台をすべて止めるとき。

- 3 台とも etcd のメンバーなので、2 台止まった時点で etcd が過半数を失い API が止まる。**1 台ずつ drain するのではなく、まとめて止めてまとめて起動する**
- 停止中は kakeibon（https://kakeibon.kappa-as.com）・weather-forecast（https://weather-forecast.kappa-as.com）が使えない。アラートの通知（Alertmanager）も止まる
- ノードのローカルディスク（openebs-hostpath）にデータを持つ Pod がある: Prometheus（PV は capella）、Grafana（PV は sirius）。この Pod はそのノードでしか起動しない

### 事前

1. **[Mac]** 状態を確認する: 3 台 Ready、etcd 3 メンバー healthy（上の「etcd の状態を見る」）、全アプリ Synced / Healthy、Running / Completed 以外の Pod が無い
2. **[Mac]** etcd のスナップショットを Mac に保存する（万一 etcd が壊れたときの復旧用）

   ```bash
   D=$(date +%F)
   kubectl --context prod -n kube-system exec etcd-sirius -- etcdctl --endpoints=https://127.0.0.1:2379 \
     --cacert=/etc/kubernetes/pki/etcd/ca.crt --cert=/etc/kubernetes/pki/etcd/server.crt \
     --key=/etc/kubernetes/pki/etcd/server.key snapshot save /var/lib/etcd/snapshot-$D.db
   ssh sirius "sudo cat /var/lib/etcd/snapshot-$D.db" > ~/k8s-backup/etcd-snapshot-$D.db
   ssh sirius "sudo rm /var/lib/etcd/snapshot-$D.db"
   ls -l ~/k8s-backup/etcd-snapshot-$D.db           # 数十 MB 程度
   ```

3. **[node]** 長く止める場合は、kubeadm の証明書の期限を確認する（`ssh sirius sudo kubeadm certs check-expiration`）。停止中に期限が来るなら、起動後に 3 台で `sudo kubeadm certs renew all` と、static pod（apiserver など）の再起動が必要
4. （任意・1 回だけ）kubelet の graceful node shutdown を有効にする。今は `shutdownGracePeriod: 0s` で、poweroff のときに Pod が終了処理をせずに止まる（Prometheus は WAL から復旧するので必須ではない）。
   `kube-system/kubelet-config` に `shutdownGracePeriod: 60s`・`shutdownGracePeriodCriticalPods: 20s` を書き、下の「kubelet の設定を変える」で 3 台に反映する

### 停止

- drain・cordon はしない（移す先が無く、PDB で止まる）
- **3 台を続けて止める。** 間が空くと、残ったノードで Pod の付け替えやアラートが起きる

```bash
# [Mac]
for h in spica capella sirius; do ssh $h sudo poweroff; done
# 1〜2 分後。すべて「停止」になること
for ip in 192.168.3.127 192.168.3.126 192.168.3.124; do ping -c1 -t2 $ip >/dev/null && echo "$ip まだ応答" || echo "$ip 停止"; done
```

- 電源ケーブルを抜くのは、電源ランプが消えてから

### 起動

1. **[本体]** 3 台の電源ボタンを押す。順番は問わないが、数分以内にそろえる（etcd は 2 台そろうまで動かず、その間 apiserver が再起動を繰り返すのは正常）
2. **[Mac]** 5〜10 分待ってから確認する

   ```bash
   ping -c3 192.168.3.250                                    # VIP（kube-vip）
   kubectl --context prod get nodes                          # 3 台 Ready
   for h in sirius capella spica; do echo "$h: $(ssh $h "grep MHz /proc/cpuinfo | head -1")"; done   # 数百 MHz なら下の「SMC による CPU の強制減速」
   kubectl --context prod get pods -A -o wide | grep -v -E 'Running|Completed'   # 見出しだけ
   kubectl --context prod -n monitoring get pods -o wide | grep -E 'prometheus-kube|grafana'          # Prometheus は capella、Grafana は sirius
   kubectl --context prod -n argocd get app                  # 全 Synced / Healthy
   kubectl --context prod get secretstore,externalsecret,certificate -A        # Ready / SecretSynced
   curl -s -o /dev/null -w "%{http_code}\n" https://kakeibon.kappa-as.com/     # 200
   ```

   - etcd の health も確認する（上の「etcd の状態を見る」。3 つとも healthy）
   - https://argocd.local に開ける・ログインできる
3. Unknown や Terminating のまま残る Pod があれば削除する（まとめて止めれば通常は出ない）

- 停止中に期限が来た証明書（cert-manager の Certificate）は、起動後に cert-manager が自動で更新する。AWS の一時資格情報もサイドカーが取り直す

## altair（開発）を止める・起動する

開発は必要なときだけ起動してよい。止めても本番には影響しない。

```bash
# [Mac] 止める（Pod は止まるだけで、起動すると元に戻る）
ssh altair sudo poweroff
```

- 起動は本体の電源ボタン。起動後 `kubectl --context dev get nodes` で Ready、`kubectl --context dev -n argocd get app` で Synced / Healthy を確認する
- 止めている間に dev ブランチにマージしたものは、起動後に Argo CD が同期する
- 1 台なので drain は不要（drain しても移す先が無い）
- （任意）kubelet にシャットダウン時の待ち時間を設定すると、poweroff のときに Pod を順に止めるようになる。`kube-system/kubelet-config` に `shutdownGracePeriod: 60s`・`shutdownGracePeriodCriticalPods: 20s` を足し、下の「kubelet の設定を変える」で反映する

## altair のディスク

altair の OS（`/`）は 2.5 インチの HDD（`sda`、`APPLE_HDD_HTS541`）。HDD だと I/O が詰まって etcd が遅れ、kube-apiserver が再起動を繰り返す（2026-11-25。[history/2026-11-monitoring.md](../history/2026-11-monitoring.md) の問題 4）。
そのため、I/O の多い 3 つを 128GB の SSD（`sdb`、`APPLE_SSD_SM0128`）に置き、bind マウントで元のパスに見せている。containerd・kubeadm・OpenEBS の設定（パス）は変えていない。

| パス | SSD 上の場所 | 中身 |
|---|---|---|
| `/var/openebs` | `/mnt/ssd/openebs` | OpenEBS の PV（Prometheus・Grafana のデータ） |
| `/var/lib/etcd` | `/mnt/ssd/etcd` | etcd のデータ |
| `/var/lib/containerd` | `/mnt/ssd/containerd` | イメージ・コンテナの層 |

```bash
# [altair] /etc/fstab の末尾（SSD は LABEL=altair-ssd の ext4）
LABEL=altair-ssd /mnt/ssd ext4 defaults,noatime 0 2
/mnt/ssd/openebs     /var/openebs        none bind 0 0
/mnt/ssd/etcd        /var/lib/etcd       none bind 0 0
/mnt/ssd/containerd  /var/lib/containerd none bind 0 0

# 確認（3 つとも SOURCE が /dev/sdb1[...]）
for d in /var/openebs /var/lib/etcd /var/lib/containerd; do findmnt -M $d -n -o TARGET,SOURCE; done
```

- 移したときの手順: SSD をフォーマット（`mkfs.ext4 -L altair-ssd`）→ `systemctl disable kubelet containerd` して再起動 → `rsync -aHAX --numeric-ids` で 3 つをコピー → 元を `*.hdd-bak` に退避して bind マウント → `systemctl enable kubelet containerd` して再起動
- 戻すとき: fstab の bind の 3 行を消し、`*.hdd-bak` が残っていれば元の名前に戻して再起動
- altair を作り直すときは、SSD に OS ごと入れてもよい（`/` の使用量は 30GB 弱）
- 確認: iowait は `100*avg(rate(node_cpu_seconds_total{mode="iowait"}[5m]))`（HDD だけのときは 60〜70%、SSD に移して約 3%）

## SSD の健康状態

```bash
# [node] 初回だけ sudo apt install smartmontools
lsblk -d -o NAME,MODEL,SIZE        # nvme0n1 なら NVMe、sda なら SATA
sudo smartctl -a /dev/nvme0        # NVMe（sirius・spica）
sudo smartctl -a /dev/sda          # SATA（capella、altair の HDD）
sudo smartctl -a /dev/sdb          # SATA（altair の SSD）
```

見る項目:

- NVMe: `Percentage Used`（寿命の消費。80% を超えたら交換を検討）、`Available Spare`、`Media and Data Integrity Errors`（0 でなければ注意）
- SATA: `Reallocated_Sector_Ct`・`Current_Pending_Sector`・`UDMA_CRC_Error_Count`（RAW_VALUE が 0 でなければ注意）、`Wear_Leveling_Count` の VALUE（THRESH の 100 に近づいたら交換を検討）

### 記録（2026-12-07）

| ノード | SSD | 接続 | 寿命の消費 | 書き込み量 | エラー | 判定 |
| ------ | --- | ---- | ---------- | ---------- | ------ | ---- |
| sirius | Viper VP4300L 1TB | NVMe | 2%（予備 100%） | 10.0 TB | 0 | 良好 |
| spica | APPLE SSD AP0256H 256GB | NVMe | 10%（予備 100%） | 25.1 TB | 0 | 良好 |
| capella | APPLE SSD SM0512G 512GB | SATA | Wear_Leveling_Count 198（THRESH 100） | 5.8 TB | 再配置・保留・CRC とも 0 | 良好 |
| altair（`/`） | APPLE HDD HTS541010A9E662 1TB（5,400 rpm） | SATA | 下の注意 | — | 再配置 1・保留 0・CRC 0 | **要注意** |
| altair（`/mnt/ssd`） | APPLE SSD SM0128F 128GB | SATA | Wear_Leveling_Count 163（THRESH 100） | 36.5 TB | 再配置・保留・CRC とも 0 | 良好（消耗は SSD の中で最も進んでいる） |

- sirius・spica の SSD は Mac mini Late 2014 の出荷時のもの（capella と同じ SM0xxxG 系）ではない。入手したときに交換済みだったと見られる
- spica の `Power On Hours`（1,309）は電源の入切の回数（1,930）より少なく、当てにならない（Apple の NVMe は通電時間を正しく数えない）
- altair の HDD: `Load_Cycle_Count`（ヘッドの退避の回数）が 1,225,088 回で、VALUE が 001 まで下がっている（この型の想定は 60 万回前後）。通電 19,322 時間、`Reallocated_Sector_Ct` 1。PASSED だが、いつ壊れてもおかしくない。altair は開発用で、HDD に残っているのは OS（`/`）だけ（I/O の多い 3 つは SSD。上の「altair のディスク」）。作り直すときは SSD に OS ごと入れる
- altair の SSD: 容量 128GB に 36.5 TB 書いていて（約 290 回分の全体の書き換え）、Wear_Leveling_Count が 163 まで下がっている（capella は 198）。etcd などを移したのは 11-25 なので、大半はそれより前（Fusion Drive の SSD 側として使われていた頃）の書き込みと見られる。当面は問題ないが、etcd を載せているので次に測ったときに下がり方を見る
- capella の `Warning! SMART Selective Self-Test Log Structure error: invalid SMART checksum` は Apple の SSD でよく出るもので、問題ない

## kubelet の設定を変える

kubelet の設定はクラスタの `kube-system/kubelet-config`（ConfigMap）に置き、各ノードに反映する。ConfigMap にあれば、後から join するノードにも入る。

```bash
# [Mac] バックアップを取り、取り出して編集
kubectl --context prod -n kube-system get cm kubelet-config -o yaml > ~/k8s-backup/kubelet-config-$(date +%F).yaml
kubectl --context prod -n kube-system get cm kubelet-config -o jsonpath='{.data.kubelet}' > /tmp/kubelet.yaml
#   /tmp/kubelet.yaml を編集（evictionHard は 5 項目すべて書く）
kubectl --context prod -n kube-system create cm kubelet-config --from-file=kubelet=/tmp/kubelet.yaml --dry-run=client -o yaml \
  | kubectl --context prod replace -f -

# 1 台ずつ反映（NOPASSWD sudo が必要。setup/02-node.md の 3）
for h in capella sirius spica; do
  ssh $h 'sudo kubeadm upgrade node phase kubelet-config && sudo systemctl restart kubelet'
  kubectl --context prod wait --for=condition=Ready node/$h --timeout=120s
done
```

- エディタで直接編集するなら `KUBE_EDITOR="code --wait" kubectl -n kube-system edit cm kubelet-config`
- 今の予約（systemReserved・kubeReserved 各 250m / 512Mi、evictionHard）は [setup/04-prod-cluster.md](../setup/04-prod-cluster.md) の 1-2。Allocatable は CPU 3500m 前後、メモリは約 1.5Gi 減る

## CP が故障したとき（本番）

予備機は無いので、故障したノードを直して同じノードを join し直す。**故障中は etcd が実質 2 メンバー（耐障害性 0）** なので、
他のノードの再起動・drain は避け、なるべく早く戻す。

### 短時間で戻る場合（再起動で直る・ハードは無事）

そのまま起動すれば etcd のメンバーとして戻る。`kubectl get nodes` と etcd の `endpoint health --cluster` が 3/3 になることを確認する。

### 作り直す場合（ディスク交換・OS の入れ直しなど）

1. **[Mac]** 故障ノードを etcd から外す（作り直す前に必ず行う。残したまま join すると etcd が壊れる）

   ```bash
   ETCD=capella        # 稼働中の CP
   kubectl --context prod -n kube-system exec etcd-$ETCD -- etcdctl --endpoints=https://127.0.0.1:2379 \
     --cacert=/etc/kubernetes/pki/etcd/ca.crt --cert=/etc/kubernetes/pki/etcd/server.crt \
     --key=/etc/kubernetes/pki/etcd/server.key member list
   #   故障ノードの ID で ... member remove <ID>
   kubectl --context prod delete node <故障ノード>
   ```

2. **[故障ノード]** [setup/02-node.md](../setup/02-node.md) で、クラスタと同じバージョンにする。残骸があれば `sudo kubeadm reset -f` と `/etc/cni/net.d` の削除
3. control plane として join し、kube-vip を置く（[setup/04-prod-cluster.md](../setup/04-prod-cluster.md) の 4。token・certificate-key は作り直す）
4. **[Mac]** taint と exclude-from-external-load-balancers ラベルを外す（同 5）
5. etcd 3 メンバー healthy、すべての Pod が Running を確認

修理に時間がかかる場合は、altair（開発クラスタ）を `kubeadm reset` して本番に入れることもできる（開発環境は作り直しになる）。

## SMC による CPU の強制減速（2026-11-17 capella、11-25・11-28・12-19 altair で発生）

### 症状

- ノードが NotReady（kubelet が `Kubelet stopped posting node status`）。ping・SSH は通る
- load average が 40〜60 台（4 コア）。メモリには余裕がある
- そのノードの kube-apiserver が再起動を繰り返す（自分自身への接続が `TLS handshake timeout` になり、`PostStartHook "rbac/bootstrap-roles" failed` で終了）
  - kubelet は自ノードの apiserver に接続するので、状態を報告できなくなる
- etcd の `endpoint health` でそのノードだけ応答が秒単位に遅い
- そのノードにあった Pod は他のノードに移り、元の Pod は Terminating のまま残る（サービスは継続）

### 原因

本体の管理チップ（SMC）が温度センサーの異常値（CPU 100℃、チップセット 116℃）を報告し、ファンを最大にして CPU を約 220 MHz まで絞った。
CPU 自身のセンサーは 29℃ で、実際には熱くなっていなかった。停止 → 電源を抜いて SMC をリセット → 起動で正常に戻った。
センサー・SMC の一時的な誤動作と考えられるが、ほこりなどで実際に熱がこもっていた可能性も残る。

### 見分け方（そのノードで実行）

```bash
# CPU の周波数。正常なら 800〜3,500 MHz。数百 MHz なら強制減速されている
grep MHz /proc/cpuinfo

# SMC が報告する温度とファン。TC0F・TC0E・TCXC（CPU）、TPCD（チップセット）が 100℃ 前後、ファンが最大（約 4,900 rpm）なら異常
d=/sys/devices/platform/applesmc.768
cat $d/fan1_input
for t in $d/temp*_input; do l=$(cat ${t%_input}_label); case $l in TC0F|TC0E|TCXC|TPCD|TC0P|TC0C) echo "$l $(( $(cat $t)/1000 ))";; esac; done

# 性能を制限している理由。「Active: ThermStatus」が出ていれば熱による制限（正常時は Auto-HWP や MultiCoreTurbo だけ）
sudo turbostat --debug --num_iterations 1 --interval 1 2>&1 | grep CORE_PERF_LIMIT
```

- 正常なノードと比べると分かりやすい（周波数・SMC の温度・ファンの回転数）
- Prometheus にもアラート `NodeSmcTemperatureHigh`（SMC 温度 90℃ 超が 5 分）・`NodeSmcFanHigh`（ファン 4,000 rpm 超が 5 分）がある（`charts/kube-prometheus-stack/values.yaml`）。Slack に通知される（[monitoring.md](monitoring.md)「アラートの通知」）
  - 誤動作中はそのノードが重すぎて Prometheus が値を取れず、欠損になることが多い（altair の 2 回とも、直前まで正常値のまま途切れた）。SMC のアラートが来なくても、標準のアラート `KubeNodeNotReady`・`KubeNodeUnreachable`・`TargetDown` で気づける（本番は Prometheus・Alertmanager が別のノードにあれば届く。同じノードに載っていた場合は来ない）
  - 開発の Prometheus・Alertmanager は altair 上で動くので、altair で起きると通知は来ない
- CPU 自身のセンサー（TC0P・TC0C）が低いのに SMC の値だけ高い場合は、センサー・SMC の異常

### 対処

1. **[Mac]** サービスが他のノードで動いていることを確認（`kubectl --context prod get pods -A -o wide | grep -v Running`、kakeibon の外部 URL）
2. **[node]** 停止する: `sudo poweroff`（停止中は etcd が 2 台になり、もう 1 台止まるとクラスタ全体が止まる）
3. **[本体]** SMC をリセットする: 電源ケーブルを抜いて 15 秒待つ → 差し直して 5 秒待つ → 電源ボタン。吸排気口のほこりも確認する
4. **[node] [Mac]** 起動後に確認
   - 周波数が 3 GHz 前後、SMC の温度が 40〜50℃、ファンが最低（約 1,800 rpm）
   - `kubectl --context prod get nodes` で Ready、unreachable の taint が消えている
   - etcd が 3 メンバーとも healthy、Terminating の Pod が消えている

### 再発したら

センサー・SMC・冷却（チップセットのヒートシンクなど）のハードウェア故障を疑う。修理するまでそのノードを本番から外す。
外している間の etcd は 2 台（耐障害性 0）になるので、必要なら altair を本番に入れる（上の「CP が故障したとき」）。

別の本体（capella・altair）でも起きているので、1 台の故障だけでなく共通の原因も疑う。2026-11-28 時点の切り分け（altair の行だけ 2026-12-20 に更新）:

| ノード | 機種 | ファームウェア | カーネル | 発生 |
| ------ | ---- | -------------- | -------- | ---- |
| sirius | Macmini7,1 | 244 | 7.0.0-42 | なし |
| capella | Macmini7,1 | 483 | 7.0.0-43 | 11-17 |
| spica | Macmini7,1 | 483 | 7.0.0-43 | なし |
| altair | Macmini7,1 | 249 | 7.0.0-43 → -44 → -48（12-20〜） | 11-25・11-28・12-19 |

- ファームウェアは起きた 2 台で版が違い、同じ版の spica では起きていない → 版では説明できない
- 起きていない sirius だけカーネルが -42。新しいカーネル（-43 以降）の疑いが残る。**カーネルは下げずに修正版を待つ**方針。カーネルを更新したら上の表を直し、再発するか見る
  - 2026-12-07 時点: 3 台とも -44 で起動したが、spica だけ Apple の NVMe の不具合（下の「2026-12-06・07 の spica」。SMC の件とは別）のため -43 に戻して固定した。sirius・capella は -44
  - 2026-12-19 の altair は -44 で約 13 日動いたあとに再発した。12-20 の起動から -48 なので、-48 で再発するかを見る
- altair の Apple Diagnostics（起動時に D キー）は ADP000（異常なし）。ただし起動時の点検なので、ときどき起きる誤動作は見逃しうる
- 直前まで SMC の温度・ファンは正常値（最大 57℃・1,814 rpm）で、突然起きる。じわじわ熱くなった形跡はなく、ほこりなどで本当に熱がこもった線は薄い
- 直前のログに apt・cron・applesmc・thermal・ACPI のメッセージは無い。最初に出るのは containerd・kubelet のタイムアウト
- node-exporter（SMC を定期的に読む）の導入は 11-24 で、capella の発生より後。監視の導入はきっかけではない
- 11-28 までの復旧は毎回、電源ケーブルを抜く SMC リセットで行った。12-19 の altair は**ケーブルを抜かず**、`poweroff` 相当の停止から約 26 時間後に起動して復旧した
  - 効いたのが電源オフ・時間の経過・起動し直しのどれかは分からない。`sudo reboot` だけで直るかは試していない（直るなら自動で再起動する仕組みも作れる）

**次に altair で起きたら**（開発なので、どこまでやれば直るかを試す）:

1. SSH で入れるなら、直す前に上の「見分け方」の値（周波数・温度・ファン）と `uname -r`・`uptime` を記録する
2. 次の順に試し、1 つごとに「見分け方」の値を見て、直ったところで止める
   1. `sudo reboot`
   2. `sudo poweroff` → すぐに電源ボタンで起動（ケーブルは抜かない）
   3. 上の「対処」の SMC リセット（ケーブルを抜く）
3. どの段階で直ったかを下の表に書く

| 日付 | ノード | 対処 | 備考 |
| ---- | ------ | ---- | ---- |
| 2026-11-17 | capella | 停止 → SMC リセット → 起動 | NotReady は 05:31〜20:42 UTC 頃。サービス停止なし |
| 2026-11-25 | altair | 停止 → SMC リセット → 起動 | ファン 4,798 rpm、TC0F 100℃・TPCD 117℃（TC0P 32℃）、約 220 MHz、load 128。開発の API が応答しなくなった（本番に影響なし） |
| 2026-11-28 | altair | 停止 → SMC リセット → 起動 | 11-25 から 3 日で再発（11-27 21:55 UTC 頃）。ファンの音で気づいた。開発の kube-apiserver が止まった |
| 2026-12-19 | altair | 停止 → 約 26 時間後に起動（ケーブルは抜いていない） | ファンの音が大きくなった。暴走中の周波数・SMC の温度は未記録で、症状からの判断。12-18 22:16 UTC に `hrtimer: interrupt took 2004397 ns`、22:43〜22:45 UTC に停止、12-20 00:42 UTC に起動。起動後は約 2,200 MHz・ファン 1,799 rpm・TC0F 45℃・TPCD 45℃ で正常。前回の起動のカーネルログに OOM・I/O エラー・soft lockup は無い |

## ノードが暴走したときの調査

操作できなくなって再起動したノードで、前回の起動時のログを見る（`-b -1`）。2026-11-02 に 1 台で発生（原因は未特定。SMC と同じ症状だった可能性がある）。

```bash
# [node]
sudo journalctl -b -1 -p warning --no-pager | tail -100
sudo journalctl -k -b -1 --no-pager | grep -i -E 'oom|out of memory|hung task|soft lockup|watchdog|I/O error'
sudo journalctl -b -1 -u kubelet --no-pager | grep -i -E 'evict|pressure' | tail -30
grep MHz /proc/cpuinfo        # 今も遅ければ上の SMC を疑う
```

- 固まる直前に何が起きたかは、重要度を問わず全部のログを見る: `sudo journalctl -b -1 --since "<日時>" --no-pager | tail -80`
- 起動の一覧（いつ起動・停止したか）: `journalctl --list-boots --no-pager | tail -5`。きれいに止めた起動は、最後に `systemd-poweroff`・`Journal stopped` が残る

### 記録

| 日付 | ノード | 症状 | 対処 | 備考 |
| ---- | ------ | ---- | ---- | ---- |
| 2026-11-02 | （1 台） | 操作できなくなった | 再起動 | 原因は未特定。SMC と同じ症状だった可能性がある |
| 2026-12-06 | spica | 01:30 UTC 頃から固まった。ping と 22 番ポートは応答するが SSH でログインできず、kube-apiserver（6443）は閉じていた。01:36 に NotReady | 電源ボタン長押しで停止 → 電源ケーブルを抜いて SMC リセット → 起動（02:04 UTC）で復旧 | 下の「2026-12-06・07 の spica」 |
| 2026-12-06〜07 | spica | 12:10 UTC 頃から同じ症状。約 13.5 時間後（12-07 01:36 UTC）に再起動なしで自然に戻った | spica だけカーネルを 7.0.0-43 に戻した（12-07 09:31 UTC） | 同上。Slack に 21:21・09:31（JST、12 時間ごとの再通知）の通知 |
| 2026-12-28 | spica | 05:03 JST 頃に NotReady。ping は通るが kubelet が止まった | 再起動（15:07 JST） | 起動から約 17 時間後。前回の起動のログは未確認で、NVMe の件かは確定していない |
| 2026-12-29 | spica | 15:02 JST から約 2 分、ディスクの書き込みが止まり NotReady | なし（自然に戻った）。そのあと NVMe の時間切れを 5 秒に短縮 | 下の「2026-12-29 の spica」 |

#### 2026-12-06・07 の spica（カーネル 7.0.0-44 と Apple の NVMe）

**原因（と考えられるもの）**: カーネル 7.0.0-44 で、spica の SSD（Apple 純正の NVMe、`APPLE SSD AP0256H`・コントローラー `Apple S1X NVMe [106b:2001]`）の完了の割り込みが届かなくなる。

- 2 回目（12-06 12:10 UTC〜）は再起動せずに戻ったので、止まっていた間のログが残った。カーネルが `nvme nvme0: I/O tag … QID … timeout, completion polled` を 1,530 回出していた（SSD は処理を終えているが割り込みが届かず、30 秒の時間切れのあとにカーネルが確かめて完了を見つける）
  - 読み書きのたびに約 30 秒待たされ、etcd がタイムアウト（`etcdserver: request timed out`）→ kube-apiserver の probe が 500 → 6443 が閉じる → kubelet が状態を報告できず NotReady
  - systemd-journald も書き込めず watchdog で強制終了され、ログは戻ったときに 01:36:18 の時刻でまとめて書き出された（`Missed 2201 kernel messages`）
  - CPU・メモリ・ファンは正常のまま。ネットワークは動くので ping・SSH のポートは応答するが、ディスクが読めないのでログインできない
- 1 回目（12-06 01:30 UTC〜）はログが残っていないが、見え方が同じなので同じ原因と考えている（ディスクに書けないのでログが残らない）
- カーネルとの関係: spica は -42（11-13〜）・-43（11-19〜12-06、約 16 日）では起きていない。-44 は 11-24 に自動更新で入り、12-06 の全台の停止・起動で初めて使われ、その日に 2 回起きた
- 他のノードとの違い: 同じ -44 でも sirius（NVMe だが Apple 製ではない `Viper VP4300L`）・capella（NVMe ではない `APPLE SSD SM0512`、sda）では `completion polled` は 0 回
- 2 回しか起きていないので、SSD の故障が重なった可能性は残る。ただし 12-07 の SMART では、spica の SSD は健全だった（エラー 0・寿命の消費 10%。上の「SSD の健康状態」）

**対処（12-07）**: spica だけ -43 で起動するようにした（その後 -43 でも起きたため、12-27 に固定をやめた。今の対処は下の「2026-12-29 の spica」）。

```bash
# [spica] -43 を自動削除されないように固定し、GRUB の既定を -43 にする
dpkg -l | awk '/^ii/ && /7\.0\.0-43/ {print $2}' | xargs sudo apt-mark hold
sudo cp /etc/default/grub /etc/default/grub.bak
sudo sed -i 's|^GRUB_DEFAULT=.*|GRUB_DEFAULT="Advanced options for Ubuntu>Ubuntu, with Linux 7.0.0-43-generic"|' /etc/default/grub
sudo update-grub
# そのあと「1 台を再起動する」の手順で再起動し、uname -r が 7.0.0-43-generic になることを確認
```

- 新しいカーネルが自動で入っても、spica は -43 で起動し続ける。sirius・capella は -44 のまま
- 確認: `kubectl --context prod get nodes -o custom-columns=NAME:.metadata.name,KERNEL:.status.nodeInfo.kernelVersion`、spica で `sudo journalctl -k -b 0 | grep -c 'completion polled'`（0 のまま）
- -43 で 1〜2 週間止まらなければカーネルが原因と考えてよい。**-43 でも止まったら SSD の不調**を疑い、健康状態を見て（`sudo apt install nvme-cli` → `sudo nvme smart-log /dev/nvme0`）交換を検討する
- 修正版のカーネル（-45 以降）を試すときは元に戻す: `sudo cp /etc/default/grub.bak /etc/default/grub && sudo update-grub`、`apt-mark showhold` で出たものを `sudo apt-mark unhold`。その後「1 台を再起動する」。再発したら -43 に戻す

**影響**

- 1 回目: spica の Pod が Terminating のまま残り、StatefulSet の argocd-application-controller と Alertmanager が作り直されなかった。そのため Argo CD の同期が約 1 時間止まった（Deployment の Pod は他のノードで作り直され、サービスは継続）
- 2 回目: その時点で spica にはアプリの Pod が無く、サービス・Argo CD への影響は無し。止まっている間は etcd が 2/3（耐障害性 0）だった
- Prometheus のアラート（KubeNodeNotReady・KubeletInstanceUnreachable・TargetDown など）が Slack に届いた。止まっている間は `repeat_interval: 12h` で 12 時間ごとに再通知される

**その他（1 回目の直前の起動）**: その日の 00:35 UTC に全台を手動で停止・起動していた。その起動で **spica だけ本体の時計（RTC）が 2026-09-16 になっていた**（約 80 日遅れ）。起動直後に kubelet が失敗し、00:50 に chrony が時計を進めて直した（Pod の再起動の欄に「80d ago」と出たのはこのため）。sirius・capella はずれておらず、その後の spica の起動（02:04・12-07 09:31）でもずれていない。NVMe の件との関係は不明。全台を停止・起動したときに時計がずれていないか（`sudo journalctl -b 0 | grep chronyd` に `wrong by` が出ないか）を見る

#### 2026-12-29 の spica（-48 でも再発、時間切れを短縮）

12-06・07 と同じ NVMe の割り込み抜け。-43 でも起きたため、12-27 に -43 への固定をやめて -48 + `pcie_aspm=off` で起動していたが、防げなかった。

| 時刻（JST） | 内容 |
| ---- | ---- |
| 12-28 15:07 | 起動 |
| 12-29 15:02:15 | etcd の書き込み（fdatasync）が止まり、2 分 0 秒かかった（30 秒の時間切れ 4 回分とみられる） |
| 15:03 頃 | NotReady。kube-apiserver が liveness probe の失敗で再起動 |
| 15:04:43 | Ready に戻った |

- `completion polled` は spica が 6 回、sirius・capella は 0 回（3 台とも -48）
- 同じ時間帯に、sirius の csi-smb-controller と Grafana のサイドカーのコンテナも再起動した（API が一時的に不安定になったためとみられる）

**緩和策（12-29）**: NVMe の時間切れを 30 秒から 5 秒に短くした。割り込み抜けは防げないが、停止が短くなり NotReady を避けられる見込み（効果は確認中）。

```bash
# [spica] 再起動すると 30 秒に戻るので、恒久化するまでは起動のたびに設定する
echo 5000 | sudo tee /sys/block/nvme0n1/queue/io_timeout     # 単位はミリ秒。戻すときは 30000
cat /sys/block/nvme0n1/queue/io_timeout                      # 5000
```

効果は `python3 tools/nodes/check-nodes.py prod --ssh` の、spica の「NVMe の割り込み抜け」（12-29 の時点で 6 回）と「Ready」で見る。

- 回数が増えても Ready が続いている: 効いている。カーネルの起動オプション `nvme_core.io_timeout=5`（単位は秒）で恒久化する
- 回数が増えて NotReady にもなった: 5 秒でも足りない。SSD の交換を急ぐ

**根本対策（未実施）**: SSD を Apple 製以外の NVMe に交換する（同じ -48 の sirius の `Viper VP4300L` では起きていない）。カーネルを -42 に戻す手もあるが、セキュリティの更新が止まるので、交換までのつなぎとする。
