# メール送信サービス kappaas-mail-sender（services/kappaas-mail-sender）

kappaas-mail-sender は、業務アプリのサーバーが Amazon SES でメールを送るための API。送信数の上限、二重送信の防止、不達が増えたときの停止をここでまとめて行う。マニフェストは `services/kappaas-mail-sender/` にあり、Argo CD の `app-kappaas-mail-sender` が Namespace `kappaas-mail-sender` に同期する。**今は開発だけに入れている。**
アプリのソース・API の仕様（`openapi.yaml`）は kappaas-mail-sender リポジトリ。イメージは GHCR の `ghcr.io/cupperservice/kappaas-mail-sender`（タグは `sha-<コミット>`）。

kappaas-auth の招待・パスワード再設定のメールは、Cognito が SES から直接送るので、ここを通らない。

## 構成

```
services/kappaas-mail-sender/
├── base/                          両環境で共通
│   ├── external-secrets.yaml      SecretStore と ExternalSecret（GHCR の PAT だけ）
│   ├── configmap.yaml             送信元、呼び出し元の許可リストと上限（MAIL_CLIENTS）
│   ├── serviceaccount.yaml        自身の SA（公開鍵を取るときに使う）
│   ├── valkey.yaml                送信数と依頼の番号（ディスクには保存しない）
│   ├── deployment.yaml            ポート 8080（API）・9464（/metrics）、AWS 認証のサイドカー
│   ├── aws-certificate.yaml・aws-config.yaml   サイドカー用（aws-iam.md）
│   ├── service.yaml               ClusterIP 8080
│   ├── networkpolicy.yaml         接続できる相手（利用するアプリと Prometheus だけ）
│   ├── podmonitor.yaml            送信数の収集
│   └── prometheusrule.yaml        送信の停止などの通知（Slack）
└── overlays/dev/                 ARN・不達の通知の受け取り先・replicas 1
```

- SES の ID `kappa-as.com` と送信枠（1 日 50,000 通、1 秒 14 通。2027-01-02 に確認）は、両環境・kakeibon・Cognito で共用。**開発からも本物のメールが届く**
- Valkey が止まると、上限を確かめられないので送らずに 503 を返す。Pod も Ready でなくなる。再起動すると送信数と不達の数は 0 に戻る
- 不達と苦情の通知は SES（設定セット）→ SNS → SQS と届き、kappaas-mail-sender が SQS を読みに行く。スタックは `kappaas-mail-sender-ses-<env>`（kappaas-mail-sender リポジトリの `cloudformation/ses-feedback.yaml`）
- `/readyz` は SES への疎通と権限を確認しない。Ready でも送れるとは限らないので、入れた後は下の「送信を確かめる」を行う

## 公開方法

LAN にもインターネットにも公開しない（HTTPProxy を置かない）。各アプリの**サーバー側**から、`http://kappaas-mail-sender.kappaas-mail-sender.svc.cluster.local:8080/v1` で呼ぶ。接続できるのは `networkpolicy.yaml` に書いたアプリだけ。

## 認証

呼び出し元の Kubernetes ServiceAccount の projected token（`audience: kappaas-mail-sender`）で認証する。方式は kappaas-blob と同じ（[kappaas-blob.md](kappaas-blob.md)「認証」）。受け入れる相手は `configmap.yaml` の `MAIL_CLIENTS` で決め、無い相手は 403。

## 初めて入れる（開発）

上から順に行う。順番を変えると、スタックの更新か Pod の起動が失敗する。

```bash
# [Mac] 1. 不達の通知とアプリ用の IAM ポリシー（kappaas-mail-sender リポジトリのルートで）
aws cloudformation deploy --region ap-northeast-1 --stack-name kappaas-mail-sender-ses-dev \
  --template-file cloudformation/ses-feedback.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides Environment=dev

# ConfigurationSetName・FeedbackQueueUrl が overlays/dev/patches/configmap-patch.yaml と同じか確かめる
aws cloudformation describe-stacks --region ap-northeast-1 --stack-name kappaas-mail-sender-ses-dev \
  --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output text
```

2. `kappaas-dev-rolesanywhere` スタックを更新する（[aws-iam.md](aws-iam.md)「スタックを更新する」）。dev への PR に `aws/rolesanywhere.yaml` の変更も入っている場合は、マージ前にその PR のブランチのテンプレートで更新する
3. dev への PR をマージし、確認する

```bash
kubectl --context dev -n kappaas-mail-sender get pod,externalsecret,certificate
kubectl --context dev -n kappaas-mail-sender logs deploy/kappaas-mail-sender -c kappaas-mail-sender   # Server running on ...
```

4. 下の「送信を確かめる」と「止まることを確かめる」を行う

## 送信を確かめる

Mac からポートをつなぎ、shakyo-backend のトークンを発行して送る。**本物のメールが届く。** shakyo の送信数に数えられる。

```bash
# [Mac] 1. 別のターミナルで（終わったら Ctrl+C）
kubectl --context dev -n kappaas-mail-sender port-forward deploy/kappaas-mail-sender 8090:8080

# 2. 自分のアドレスと、AWS のテスト用の宛先（成功・不達）に送る（zsh）
read -r "TO?自分のメールアドレス: "
TOKEN=$(kubectl --context dev -n shakyo create token shakyo-backend --audience kappaas-mail-sender --duration 10m)
T="$TO" jq -n '{to:[env.T,"success@simulator.amazonses.com","bounce@simulator.amazonses.com"],subject:"kappaas-mail-sender の確認",text:"日本語の本文が読めれば成功です。\n"}' \
  | curl -sS http://localhost:8090/v1/messages -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: $(uuidgen)" \
    -H 'Content-Type: application/json' -d @- | jq .
unset TOKEN
```

- 3 つとも `"status": "sent"` になる（SES が受け付けたという意味。不達は後から分かるので、`bounce@…` も `sent` になる）
- 自分のアドレスに、`shakyo <noreply@kappa-as.com>` から日本語のメールが届く。届かなければ迷惑メールも見る
- 1 分ほどで、ログに `[feedback] bounce service=shakyo` が出る（不達の通知が届いた）。shakyo の不達に 1 件数えられる
- 500 なら権限の誤り（ロールか送信元のアドレス）。ログの `[SES] send failed` を見る

## 止まることを確かめる（開発だけ）

**shakyo の送信が最長 24 時間止まるので、本番では行わない。** 「送信を確かめる」の 1 件に続けて、1 時間以内に不達を 4 件起こす（合わせて `dailyBounceLimit` の 5 件）。テスト用の宛先なので、AWS の不達率には入らない。

```bash
# [Mac] ポートは「送信を確かめる」の 1 でつないでおく（zsh）
TOKEN=$(kubectl --context dev -n shakyo create token shakyo-backend --audience kappaas-mail-sender --duration 10m)
send() {   # 引数は宛先
  jq -n '{to:$ARGS.positional,subject:"不達の確認",text:"不達の確認です。\n"}' --args "$@" \
    | curl -sS http://localhost:8090/v1/messages -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: $(uuidgen)" \
      -H 'Content-Type: application/json' -d @- | jq .
}
send bounce+{1..4}@simulator.amazonses.com   # 4 つとも sent

# 1 分ほど待ち、ログに「送信を止めました」が出たら
send success@simulator.amazonses.com         # SERVICE_PAUSED になる
unset TOKEN
```

数分で Slack に `MailServicePaused` が届く。終わったら、下の「すぐ再開する」で戻す。

## 不達が増えて送信が止まったとき

Slack に `MailServicePaused` が届く。止まるのはそのサービスだけで、ほかのサービス・kakeibon・Cognito のメールは止まらない。止まっている間、依頼には 429（`SERVICE_PAUSED`）を返す。

- 止まる条件は、24 時間の不達が `dailyBounceLimit`、苦情が `dailyComplaintLimit` に達したとき（`configmap.yaml` の `MAIL_CLIENTS`）。最初の 1 件から 24 時間で自動で再開する
- 受信箱がいっぱいなどの一時的な不達と、SES がこのアカウントの送信停止リストで止めて送らなかった分は数えない
- まず、でたらめな宛先での登録が増えていないかを、そのアプリの側で調べる。原因が残ったまま再開すると、AWS にアカウント全体の送信を止められ、kakeibon と Cognito のメールも止まるおそれがある

```bash
kubectl --context <env> -n kappaas-mail-sender logs -l app=kappaas-mail-sender -c kappaas-mail-sender --prefix --tail=-1 --since 24h | grep '\[feedback\]'
```

すぐ再開する（原因を取り除いてから）。不達と苦情の数だけを消す。

```bash
kubectl --context <env> -n kappaas-mail-sender exec deploy/valkey -- valkey-cli DEL mail:<サービス名>:bounces mail:<サービス名>:complaints
```

`MailFeedbackNotPolled` は、不達の通知を読めていないという意味。送信は続くが、不達が増えても止まらない。ログの `[feedback] poll failed` を見る。

## 送信数を見る

Grafana の Explore で、`kappaas_mail_messages_total` を見る。

```promql
sum by (service, result) (increase(kappaas_mail_messages_total[1d]))
```

| result | 意味 |
|---|---|
| `sent` | 送った |
| `replayed` | 送り直しの依頼だったので、送らずに前の結果を返した |
| `recipient_limited`・`service_limited` | 上限（宛先ごと・サービスごと。どちらも 1 時間と 1 日）で断った。急に増えたら悪用を疑う |
| `service_paused` | 不達か苦情が多く、送信を止めているので断った |
| `rejected` | SES が宛先か内容を断った |
| `failed` | 送れなかった（SES の停止・権限など） |
| `unknown` | 送れたか分からない（SES の応答がない） |

不達と苦情の数は `kappaas_mail_feedback_total`（`type` が `bounce`・`complaint`）、止めた回数は `kappaas_mail_service_pauses_total`。

## 利用するサービスを足す

1. `services/kappaas-mail-sender/base/configmap.yaml` の `MAIL_CLIENTS` に足す（項目の意味は kappaas-mail-sender リポジトリの `.env.example`）
2. `services/kappaas-mail-sender/base/networkpolicy.yaml` の `from` に、そのアプリのサーバーの Namespace と Pod を足す
3. アプリ側のマニフェストで、専用の ServiceAccount を使い、`audience: kappaas-mail-sender` の projected token をマウントする（書き方は [kappaas-blob.md](kappaas-blob.md)「利用するサービスを足す」と同じ）
4. アプリ側の使い方（依頼の番号・宛先ごとの結果・時間切れ）は、kappaas-mail-sender リポジトリの `openapi.yaml`

ConfigMap は環境変数として渡しているので、変えた後は同期を待ってから Pod を再起動する（`kubectl -n kappaas-mail-sender rollout restart deploy/kappaas-mail-sender`）。

登録済み: `shakyo`（`system:serviceaccount:shakyo:shakyo-backend`。token のマウントは、shakyo が使い始めるときに足す）。

## イメージを更新する

1. kappaas-mail-sender リポジトリの main にマージ → GitHub Actions が GHCR に push
2. `services/kappaas-mail-sender/base/deployment.yaml` の `image:` のタグを書き換え、feature ブランチ → dev への PR
