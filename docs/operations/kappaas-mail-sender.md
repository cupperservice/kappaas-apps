# メール送信サービス kappaas-mail-sender（services/kappaas-mail-sender）

kappaas-mail-sender は、業務アプリのサーバーが Amazon SES でメールを送るための API。送信数の上限と、二重送信の防止をここでまとめて行う。マニフェストは `services/kappaas-mail-sender/` にあり、Argo CD の `app-kappaas-mail-sender` が Namespace `kappaas-mail-sender` に同期する。開発・本番の両方に入れる。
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
│   └── podmonitor.yaml            送信数の収集
└── overlays/<env>/               ARN。開発は replicas 1、本番は base の 2
```

- SES の ID `kappa-as.com` と送信枠（1 日 50,000 通、1 秒 14 通。2027-01-02 に確認）は、両環境・kakeibon・Cognito で共用。**開発からも本物のメールが届く**
- Valkey が止まると、上限を確かめられないので送らずに 503 を返す。Pod も Ready でなくなる。再起動すると送信数は 0 に戻る
- `/readyz` は SES への疎通と権限を確認しない。Ready でも送れるとは限らないので、入れた後は下の「送信を確かめる」を行う

## 公開方法

LAN にもインターネットにも公開しない（HTTPProxy を置かない）。各アプリの**サーバー側**から、`http://kappaas-mail-sender.kappaas-mail-sender.svc.cluster.local:8080/v1` で呼ぶ。接続できるのは `networkpolicy.yaml` に書いたアプリだけ。

## 認証

呼び出し元の Kubernetes ServiceAccount の projected token（`audience: kappaas-mail-sender`）で認証する。方式は kappaas-blob と同じ（[kappaas-blob.md](kappaas-blob.md)「認証」）。受け入れる相手は `configmap.yaml` の `MAIL_CLIENTS` で決め、無い相手は 403。

## 初めて入れる（開発）

1. `kappaas-dev-rolesanywhere` スタックを更新し、`KappaasMailSenderDevRole` を作る（[aws-iam.md](aws-iam.md)「スタックを更新する」）。dev への PR に `aws/rolesanywhere.yaml` の変更も入っている場合は、マージ前にその PR のブランチのテンプレートで更新する
2. dev への PR をマージし、確認する

```bash
kubectl --context dev -n kappaas-mail-sender get pod,externalsecret,certificate
kubectl --context dev -n kappaas-mail-sender logs deploy/kappaas-mail-sender -c kappaas-mail-sender   # Server running on ...
```

3. 下の「送信を確かめる」を行う

## 初めて入れる（本番）

1. `kappaas-prod-rolesanywhere` スタックを更新し、`KappaasMailSenderRole` を作る（[aws-iam.md](aws-iam.md)「スタックを更新する」）。本番の external-secrets・kakeibon・kappaas-auth・shakyo・kappaas-blob も使うスタックなので、変更セットで次の 2 つだけであることを確かめてから実行する
   - `KappaasMailSenderRole` の追加（Add）
   - `Profile` の変更（Modify、Replacement が False。ロールの一覧に足すだけ）
2. dev → main → release の順に PR をマージし、確認する

```bash
kubectl --context prod -n kappaas-mail-sender get pod,externalsecret,certificate
kubectl --context prod -n kappaas-mail-sender logs deploy/kappaas-mail-sender -c kappaas-mail-sender   # Server running on ...
```

3. 下の「送信を確かめる」を `--context prod` で行う

## 送信を確かめる

Mac からポートをつなぎ、shakyo-backend のトークンを発行して送る。**本物のメールが届く。** shakyo の送信数に数えられる。本番で行うときは、`--context dev` を 2 か所とも `--context prod` に変える。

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
- 500 なら権限の誤り（ロールか送信元のアドレス）。ログの `[SES] send failed` を見る

## 送信数を見る

Grafana の Explore で、`kappaas_mail_messages_total` を見る。

```promql
sum by (service, result) (increase(kappaas_mail_messages_total[1d]))
```

| result | 意味 |
|---|---|
| `sent` | 送った |
| `replayed` | 送り直しの依頼だったので、送らずに前の結果を返した |
| `recipient_limited`・`service_limited` | 上限（宛先ごと・サービスの 1 日）で断った。急に増えたら悪用を疑う |
| `rejected` | SES が宛先か内容を断った |
| `failed` | 送れなかった（SES の停止・権限など） |
| `unknown` | 送れたか分からない（SES の応答がない） |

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
