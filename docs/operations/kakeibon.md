# 業務アプリ kakeibon（services/kakeibon）

kakeibon（家計簿アプリ）のマニフェストは `services/kakeibon/` にあり、Argo CD の `app-kakeibon` が同期する。
アプリのソースとイメージのビルドは kakeibon リポジトリ（GitHub Actions が GHCR に push するだけで、マニフェストは更新しない）。

## 構成

```
services/kakeibon/
├── base/                         両環境で共通
│   ├── kustomization.yaml
│   ├── external-secrets.yaml     SecretStore と ExternalSecret（GHCR の PAT）
│   ├── backend/                  ConfigMap・Deployment・Service・ServiceAccount、AWS 認証のサイドカー用（aws-certificate.yaml・aws-config.yaml）
│   └── client/                   ConfigMap・Deployment・HTTPProxy・Service
└── overlays/
    ├── prod/patches/             本番の値
    │   ├── backend/aws-config-patch.yaml   IAM Roles Anywhere の ARN
    │   ├── backend/configmap-patch.yaml    S3 バケット・DynamoDB テーブル・kappaas-auth の issuer
    │   ├── client/configmap-patch.yaml     画像の取得元（CSP の img-src。S3 バケットのオリジン）
    │   ├── client/httpproxy-patch.yaml     LAN 内のホスト名（HTTPS）
    │   └── ../kakeibon-client-tls.yaml     LAN 内のホスト名のサーバー証明書
    └── dev/                      開発の値（上と同じものに加えて、replicas 1 の deployment-patch）
```

- `base/external-secrets.yaml` は `.gitignore` の `secrets.yaml` に掛からない名前にしている
- Application は `argocd-config/applications/base/app-kakeibon.yaml`（`app-kakeibon`）。path と targetRevision は `argocd-config/applications/overlays/<env>/patches/app-kakeibon-patch.yaml`

| 項目 | 本番 | 開発 |
|---|---|---|
| DynamoDB | `kakeibon-prod` | `kakeibon-dev` |
| S3 | `kakeibo-data-bucket`（`S3_USER_BUCKET_NAME` も設定されているが使っていない） | `kakeibo-data-bucket-dev` |
| kappaas-auth の issuer（`KAPPAAS_ISSUER`） | `https://auth.kappa-as.com` | `https://kappaas-auth-dev.local` |
| IAM ロール（サイドカー） | `KakeibonBackendRole` | `KakeibonBackendDevRole` |
| LAN 内のホスト名 | `https://kakeibon.local`（192.168.3.120。HTTP は HTTPS にリダイレクト。証明書は k8s-ca で発行した `overlays/prod/kakeibon-client-tls.yaml`） | `https://kakeibon-dev.local`（192.168.3.121。HTTP は HTTPS にリダイレクト。証明書は k8s-ca で発行した `overlays/dev/kakeibon-client-tls.yaml`） |
| 外部公開 | Cloudflare Tunnel（https://kakeibon.kappa-as.com） | なし |
| 同期するもの | `release` の `overlays/prod` | `dev` の `overlays/dev` |

- kakeibon-backend は Pod 内のサイドカー（aws_signing_helper）で IAM ロールを引き受けて DynamoDB / S3 / SES を使う（[aws-iam.md](aws-iam.md)）
- ログインは kappaas-auth（[kappaas-auth.md](kappaas-auth.md)）。backend が BFF として kappaas-auth のセッションを作り、ブラウザにはセッション ID だけを HttpOnly・Secure の Cookie（`__Host-kakeibon-session`）で渡す。Secure なので、HTTP で開くとログインできない
- client は画面に CSP を付ける。画像は S3 の署名付き URL なので、そのオリジンを `IMAGE_ORIGINS`（`overlays/<env>/patches/client/configmap-patch.yaml`）に入れる。**S3 バケットを変えたときはここも変える**（変えないと画像が表示されない）
- backend・client とも UID 1000 で動き、ルートファイルシステムは読み取り専用（各 `deployment.yaml` の `securityContext`）。AWS のサイドカーは shakyo と同じく対象外
- backend に接続できるのは client だけ（`base/backend/networkpolicy.yaml`）。backend は利用者の IP を `X-Forwarded-For` の右端で決める（`TRUSTED_PROXY_COUNT: "1"`）ので、ほかの Pod から直接つながると IP を偽って回数制限を避けられるため
- backend は専用の ServiceAccount `kakeibon-backend` で動き、audience `kappaas-auth` の projected token（`/var/run/secrets/kappaas-auth/token`）で kappaas-auth のサービス用の API（利用者の作成・kakeibon のロールの設定）を呼ぶ。kappaas-auth 側の許可は `services/kappaas-auth/base/configmap.yaml` の `AUTH_CLIENTS` と `networkpolicy.yaml`
- 利用者・ロールは kappaas-auth が持つ（Cognito のグループ `kakeibon:user`・`kakeibon:admin`）。既存のユーザーの移行は kakeibon リポジトリの `docs/kappaas-auth-migration.md`
- backend の `/readyz` は DynamoDB への疎通を確認し、client の `/readyz` は backend の `/health` を呼ぶ。**AWS の認証が無いと両方 Ready にならない**
- 以前のマニフェストの置き場所だった kakeibon-apps リポジトリは、どちらのクラスタからも参照されない（変更しても反映されない）

## イメージを更新する

1. kakeibon リポジトリの main にマージ → GitHub Actions が GHCR に push（タグは `backend` / `client` ディレクトリのツリーハッシュ）
2. `services/kakeibon/base/{backend,client}/deployment.yaml` の `image:` のタグを書き換え、feature ブランチ → dev への PR
3. 開発（https://kakeibon-dev.local）で確認 → dev → main → release で本番に反映

## 環境ごとの値を変える

- テーブル・バケット・kappaas-auth の issuer・ホスト名は `overlays/<env>/patches/` を変える
- テーブル・バケットを変えるときは、`aws/rolesanywhere.yaml` の `KakeibonTableArn` / `KakeibonBucketArns` / `KakeibonObjectArns` も変えてスタックを更新する（権限が無いと Ready にならない）
