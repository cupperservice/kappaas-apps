# 業務アプリ shakyo（services/shakyo）

shakyo（iPad で英文を手書きで写すアプリ）のマニフェストは `services/shakyo/` にあり、Argo CD の `app-shakyo` が Namespace `shakyo` に同期する。
アプリのソース、イメージのビルド、AWS のテーブルのテンプレート（`cloudformation/`）は shakyo リポジトリにある。筆跡と画像は kappaas-blob（[kappaas-blob.md](kappaas-blob.md)）に置く。GitHub Actions は GHCR に push するだけで、マニフェストは更新しない。

## 構成

```
services/shakyo/
├── base/                         両環境で共通
│   ├── kustomization.yaml
│   ├── external-secrets.yaml     SecretStore と ExternalSecret（GHCR の PAT だけ）
│   ├── backend/                  ConfigMap・ServiceAccount・Deployment・Service・NetworkPolicy・PodMonitor、AWS 認証のサイドカー用（aws-certificate.yaml・aws-config.yaml）
│   └── client/                   ConfigMap・Deployment・HTTPProxy・Service
└── overlays/
    ├── prod/                     本番の値
    │   ├── shakyo-client-tls.yaml          LAN 内の HTTPS の証明書（k8s-ca で発行）
    │   └── patches/
    │       ├── backend/aws-config-patch.yaml   IAM Roles Anywhere の ARN
    │       ├── backend/configmap-patch.yaml    DynamoDB テーブル・kappaas-auth の issuer（dev は TIMING_LOG も）
    │       ├── client/configmap-patch.yaml     画像を読む取得元（CSP の IMAGE_ORIGINS）
    │       └── client/httpproxy-patch.yaml     LAN 内のホスト名と TLS
    └── dev/                      開発の値（上と同じものに加えて、replicas 1 の deployment-patch）
```

- Application は `argocd-config/applications/base/app-shakyo.yaml`（`app-shakyo`）。path と targetRevision は `argocd-config/applications/overlays/<env>/patches/app-shakyo-patch.yaml`
- Namespace は Application の `CreateNamespace=true` で作られる
- ログインは kappaas-auth を使う。kappaas-auth はインターネットに出ていないため、ブラウザからは呼ばず、shakyo-backend がクラスタ内の URL で呼ぶ。kappaas-auth の `KAPPAAS_SERVICES` と `networkpolicy.yaml` に shakyo を登録してある
- 使えるのは、kappaas-auth のロール `shakyo:user`（Cognito のグループ）を持つ利用者だけ
- ブラウザにはトークンを置かない。backend がログインで kappaas-auth のセッション（`/v1/sessions`、[kappaas-auth.md](kappaas-auth.md)「セッション用の Valkey」）を作り、ID だけを HttpOnly の Cookie `__Host-shakyo-session` に置く。アクセストークンは backend が取り直してメモリに覚える
  - セッションは 1 日使わなければ切れ、ログインから最長 30 日で切れる。タブを閉じてもログインしたまま
  - kappaas-auth のセッション用の Valkey が止まると、ログインも API も 503 になる
  - client の `/api/*` は、書き込みの要求の `Origin` が自分のホストと違えば 403 を返す（CSRF への備え）
- 筆跡と画像は kappaas-blob に置く。shakyo-backend は専用の ServiceAccount `shakyo-backend` で動き、`audience: kappaas-blob` の projected token（10 分で入れ替わる）を `/var/run/secrets/kappaas-blob/token` にマウントして送る。kappaas-blob の `BLOB_CLIENTS` と `networkpolicy.yaml` に shakyo-backend を登録してある

| 項目 | 本番 | 開発 |
|---|---|---|
| DynamoDB | `shakyo-prod`（スタック `shakyo-dynamodb-prod`） | `shakyo-dev`（スタック `shakyo-dynamodb-dev`） |
| 筆跡と画像 | kappaas-blob（`kappaas-blob-prod-391726422976` の `shakyo/` の下） | kappaas-blob（`kappaas-blob-dev-391726422976` の `shakyo/` の下） |
| IAM ロール（サイドカー） | `ShakyoBackendRole` | `ShakyoBackendDevRole` |
| kappaas-auth の issuer | `https://auth.kappa-as.com` | `https://kappaas-auth-dev.local` |
| LAN 内のホスト名 | `https://shakyo.local`（192.168.3.120） | `https://shakyo-dev.local`（192.168.3.121） |
| 外部公開 | Cloudflare Tunnel（https://shakyo.kappa-as.com） | なし |
| replicas | 2 | 1 |
| 同期するもの | `release` の `overlays/prod` | `dev` の `overlays/dev` |

- LAN 内の入口は両環境とも HTTPS（Contour が TLS を終端。HTTP は HTTPS にリダイレクト）。証明書は k8s-ca で発行した `overlays/<env>/shakyo-client-tls.yaml` なので、その環境の k8s-ca を Mac・iPad で信頼しておく（[setup/06-gitops.md](../setup/06-gitops.md) の 7）
- shakyo-backend の API（8080）に接続できるのは、同じ Namespace の shakyo-client だけ（`base/backend/networkpolicy.yaml`）。backend は X-Forwarded-For の右端を利用者の IP として kappaas-auth のレート制限に渡すので、他の Pod から直接つながせない
- backend の CPU は requests 256m・limits 1000m。保存・読み込みで数 MB の筆跡の JSON を読み、gzip で縮める・ほどくときだけ多く使う（limits が 256m のときは、止められて保存に 2 秒ほどかかった）
- backend・client とも UID 1000 で動き、ルートファイルシステムは読み取り専用（各 `deployment.yaml` の `securityContext`）
- shakyo-backend は Pod 内のサイドカー（aws_signing_helper）で IAM ロールを引き受けて、DynamoDB を使う（[aws-iam.md](aws-iam.md)）
- 一覧のサムネイルは kappaas-blob が発行する S3 のプリサインド URL（15 分）で、ブラウザが S3 から直接読む
- client は画面に Content-Security-Policy を付け、画像は `IMAGE_ORIGINS`（`overlays/<env>/patches/client/configmap-patch.yaml`）の取得元からだけ読ませる。kappaas-blob のバケットを変えたら、ここも変える（合っていないと一覧の画像が出ない）。ほかに nosniff・`X-Frame-Options: DENY`・`Referrer-Policy: same-origin` などを付ける
- backend の `/readyz` は DynamoDB に接続できるかを確かめ、client の `/readyz` は backend の `/health` を呼ぶ。**AWS の認証が無いと、両方とも Ready にならない**
- 開発だけ、backend に `TIMING_LOG: "true"` を入れている。手書きの API の要求ごとに、処理ごとの時間（kappaas-blob・DynamoDB など）が `… timing` のログに出る（名前の一覧は shakyo リポジトリの docs/deploy.md）。`kubectl --context dev -n shakyo logs deploy/shakyo-backend -c backend | grep timing` で見る
- 利用者の IP は `X-Forwarded-For` の右端から取る（`TRUSTED_PROXY_COUNT: "1"`）。右端の値は Contour（Envoy）か cloudflared が足す。client はヘッダーをそのまま backend に渡す。backend はこの IP を kappaas-auth に渡し、kappaas-auth はそれをレート制限に使う

## お試しの計測を見る

ログインなしで書けるお試しの画面（`/texts/…`）で、開いた・書き始めた・書き終えた数を、backend が `shakyo_trial_events_total` に数える。Prometheus が 9464 番の `/metrics` から 30 秒ごとに集める（`base/backend/podmonitor.yaml`。通信は `networkpolicy.yaml` で Prometheus だけに許す）。

Grafana の Explore で見る。書き終えた割合（目安は 0.3）は次のとおり。ほかのクエリとラベルの意味は shakyo リポジトリの docs/deploy.md。

```promql
sum(increase(shakyo_trial_events_total{event="finish"}[7d])) / sum(increase(shakyo_trial_events_total{event="text_open"}[7d]))
```

- 残るのは Prometheus の保持期間まで（本番 15 日・開発 7 日。[monitoring.md](monitoring.md)）
- 数が出ないときは、`up{namespace="shakyo"}` が 1 かを見る

## 初めて入れる

順番を守る。AWS のリソースとロールより先にマニフェストを入れると、Pod は Ready にならない（入れ終われば Ready になる）。

### 開発

1. **[Mac]** shakyo リポジトリのルートで、テーブルを作る（shakyo の `docs/deploy.md`）。筆跡と画像の置き場所は kappaas-blob なので、バケットは作らない（kappaas-blob が開発で動いていること）

```bash
aws cloudformation deploy --region ap-northeast-1 --stack-name shakyo-dynamodb-dev \
  --template-file cloudformation/dynamodb.yaml --parameter-overrides Environment=dev
```

2. kappaas-auth リポジトリで `cloudformation/cognito.yaml` にグループ `shakyo:user` を足し、`kappaas-auth-dev` スタックを更新する（[kappaas-auth.md](kappaas-auth.md)「初めて入れる（開発）」の 1 のコマンド）
3. `kappaas-dev-rolesanywhere` スタックを更新し、`ShakyoBackendDevRole` を作る（[aws-iam.md](aws-iam.md)「スタックを更新する」）。PR をマージする前なら、PR のブランチのテンプレートを使う
4. dev への PR をマージする。Argo CD が `app-shakyo` を作り、kappaas-auth の ConfigMap と NetworkPolicy も更新する
5. kappaas-auth は ConfigMap を環境変数で読むので、同期が済んだら再起動する

```bash
kubectl --context dev -n kappaas-auth rollout restart deploy/kappaas-auth
```

6. Mac と iPad で `shakyo-dev.local` を 192.168.3.121 に向ける（Mac は `/etc/hosts` の `192.168.3.121` の行に足す）。iPad で証明書の警告を出さないには、開発の k8s-ca を iPad でも信頼する
7. 利用者にロールを付ける（下の「利用者を足す」）
8. 確認する

```bash
kubectl --context dev -n shakyo get pod,externalsecret,certificate
curl https://shakyo-dev.local/readyz                       # {"status":"ok"}
```

### 本番

開発で確かめた後に行う。

1. kappaas-blob を本番に入れる（[kappaas-blob.md](kappaas-blob.md)「本番に入れる」）。shakyo は筆跡と画像を kappaas-blob に置くので、無いと保存も一覧もできない
2. 開発の 1 を `Environment=prod`（スタック `shakyo-dynamodb-prod`）で行う
3. `kappaas-auth-prod` スタックを更新する（[kappaas-auth.md](kappaas-auth.md)「本番に入れる」の 2 のコマンド。SES のパラメーターも同じものを渡す）
4. `kappaas-prod-rolesanywhere` スタックを更新し、`ShakyoBackendRole` を作る。本番の external-secrets・kakeibon・kappaas-auth も使うスタックなので、変更セットを確かめてから実行する
5. dev → main → release の順に PR をマージし、同期が済んだら `kubectl --context prod -n kappaas-auth rollout restart deploy/kappaas-auth`
6. Cloudflare のダッシュボードで、`shakyo.kappa-as.com` を `client.shakyo.svc.cluster.local:3000`（Type `HTTP`）に向ける（[setup/03-external.md](../setup/03-external.md)「Cloudflare Tunnel」）
7. LAN 内で開くなら、`shakyo.local` を 192.168.3.120 に向ける（`https://shakyo.local`。本番の k8s-ca を信頼していれば警告は出ない）
8. 本番の利用者にロールを付ける

## 利用者を足す

kappaas-auth の管理者が、利用者に `shakyo` の `user` ロールを付ける。kappaas-auth に利用者がいなければ、先に招待する（[kappaas-auth.md](kappaas-auth.md)「ユーザーを招待する」）。

```bash
# [Mac] 管理者でログインし、TOKEN を取る（kappaas-auth.md「ユーザーを招待する」の 1 行目〜TOKEN まで）
API=https://kappaas-auth.local/v1        # 開発は https://kappaas-auth-dev.local/v1
read -r "EMAIL?ロールを付ける人のメールアドレス: "
ID=$(curl -sS -G "$API/users" --data-urlencode "q=$EMAIL" -H "Authorization: Bearer $TOKEN" | E="$EMAIL" jq -r '.data[] | select(.email==env.E) | .id')
curl -sS -X PUT "$API/users/$ID/roles/shakyo" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"roles":["user"]}' | jq .
```

- ロールが変わったことが shakyo に伝わるのは、本人が次にログインしたとき、または backend がアクセストークンを取り直したとき（15 分以内）
- ロールを持っていない人がログインすると「shakyo を使う権限がありません」と出る

## イメージを更新する

1. shakyo リポジトリの main にマージする。GitHub Actions が GHCR に push する（タグは `backend`・`client` ディレクトリのツリーハッシュ。`git rev-parse origin/main:backend` で分かる）
2. `services/shakyo/base/{backend,client}/deployment.yaml` の `image:` のタグを書き換え、feature ブランチから dev への PR を作る
3. 開発（https://shakyo-dev.local）で確かめ、dev → main → release で本番に出す

## 環境ごとの値を変える

- テーブル・issuer・ホスト名は `overlays/<env>/patches/` で変える
- テーブルを変えるときは、`aws/rolesanywhere.yaml` の `ShakyoTableArn` も変えて、スタックを更新する（権限が無いと Ready にならない）
- ServiceAccount の名前（`shakyo-backend`）を変えると、kappaas-blob の `BLOB_CLIENTS` と合わなくなり、保存も一覧もできなくなる（403）
