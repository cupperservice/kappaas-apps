# blob サービス kappaas-blob（services/kappaas-blob）

kappaas-blob は、業務アプリのサーバーがオブジェクト（ファイル）を S3 に保存・取得するための API。マニフェストは `services/kappaas-blob/` にあり、Argo CD の `app-kappaas-blob` が Namespace `kappaas-blob` に同期する。**今は開発だけ**に入れている。
アプリのソース・API の仕様（`openapi.yaml`）・バケットの CloudFormation テンプレートは kappaas-blob リポジトリ。イメージは GHCR の `ghcr.io/cupperservice/kappaas-blob`（タグは `sha-<コミット>`）。

## 構成

```
services/kappaas-blob/
├── base/                          両環境で共通
│   ├── external-secrets.yaml      SecretStore と ExternalSecret（GHCR の PAT だけ。アプリ用のシークレットは無い）
│   ├── configmap.yaml             呼び出し元の認証（issuer・公開鍵の取得先・許可リスト BLOB_CLIENTS）
│   ├── serviceaccount.yaml        kappaas-blob 自身の SA（公開鍵を取るときに使う）
│   ├── deployment.yaml            ポート 8080、liveness /health・readiness /readyz、AWS 認証のサイドカー
│   ├── aws-certificate.yaml・aws-config.yaml   サイドカー用（aws-iam.md）
│   ├── service.yaml               ClusterIP 8080
│   └── networkpolicy.yaml         接続できる相手（利用するアプリだけ）
└── overlays/dev/                  環境ごとの値（バケット名・ARN）。開発は replicas 1
```

| 項目 | 開発 |
|---|---|
| バケットのスタック | `kappaas-blob-s3-dev`（バケット `kappaas-blob-dev-391726422976`） |
| IAM ロール（サイドカー） | `KappaasBlobDevRole`（権限はバケットのスタックの管理ポリシー `kappaas-blob-dev-bucket-access`） |
| クラスタ内の URL | `http://kappaas-blob.kappaas-blob.svc.cluster.local:8080` |

- 設定が足りない・形が違う（`BLOB_CLIENTS` が空など）と、起動時にエラーで終了する（ログに原因が出る）
- `/readyz` はバケットへの疎通（HeadBucket）を確認する。**AWS の認証が無いと Ready にならない**

## 公開方法

LAN にもインターネットにも公開しない（HTTPProxy を置かない）。各アプリの**サーバー側**から、クラスタ内の URL で呼ぶ。

- 接続できるのは `networkpolicy.yaml` に書いたアプリだけ
- 本体を直接やり取りさせたいときは、アプリが presigned URL（`POST /v1/upload-urls`・`/v1/download-urls`）を発行してもらい、その URL をブラウザなどに渡す。URL の先は S3 なので、kappaas-blob を公開しなくてよい

## 認証

呼び出し元の Kubernetes ServiceAccount の projected token（`audience: kappaas-blob`）で認証する。共有するシークレットは無い。

- kappaas-blob は、kube-apiserver の公開鍵（`https://kubernetes.default.svc/openid/v1/jwks`）でトークンを検証する。公開鍵は自分の SA（`serviceaccount.yaml`）の token を付けて取る。読む権限は kubeadm 既定の ClusterRoleBinding `system:service-account-issuer-discovery`（全 SA）で足りる
- トークンの `iss` は開発・本番とも `https://kubernetes.default.svc.cluster.local`（kubeadm の既定）。同じ値だが、署名鍵がクラスタごとに違うので、片方のクラスタのトークンはもう片方では通らない
- 受け入れる相手は `configmap.yaml` の `BLOB_CLIENTS`（`サービス名=system:serviceaccount:<namespace>:<name>`）。無い相手は 403
- サービス名は S3 のキーの先頭になり、サービスごとにオブジェクトが分かれる。**あとから変えると、そのサービスの既存のオブジェクトが見えなくなる**
- 検証は公開鍵だけで行うので、Pod を消してもトークンは期限まで通る。すぐ止めたいときは `BLOB_CLIENTS` から外す

## 初めて入れる（開発）

上から順に行う。順番を変えると、スタックの更新が失敗する。

```bash
# [Mac] 1. バケットとアプリ用の IAM ポリシー（kappaas-blob リポジトリのルートで）
aws cloudformation deploy --region ap-northeast-1 --stack-name kappaas-blob-s3-dev \
  --template-file cloudformation/s3.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides Environment=dev

# バケット名が overlays/dev/patches/configmap-patch.yaml の S3_BUCKET と同じか確かめる
aws cloudformation describe-stacks --region ap-northeast-1 --stack-name kappaas-blob-s3-dev \
  --query 'Stacks[0].Outputs[?OutputKey==`BucketName`].OutputValue' --output text
```

2. `kappaas-dev-rolesanywhere` スタックを更新する（[aws-iam.md](aws-iam.md)「スタックを更新する」）。3 の PR に `aws/rolesanywhere.yaml` の変更も入っている場合は、マージ前にその PR のブランチのテンプレートで更新する
3. dev への PR をマージし、確認する

```bash
kubectl --context dev -n kappaas-blob get pod,externalsecret,certificate
kubectl --context dev -n kappaas-blob logs deploy/kappaas-blob -c kappaas-blob   # Server running on ...
```

`/readyz` はクラスタの外から呼べない（NetworkPolicy）。Pod が Ready になっていれば、バケットに届いている。

## 利用するサービスを足す

1. `services/kappaas-blob/base/configmap.yaml` の `BLOB_CLIENTS` に `サービス名=system:serviceaccount:<namespace>:<name>` を足す（カンマ区切り）
2. `services/kappaas-blob/base/networkpolicy.yaml` の `from` に、そのアプリのサーバーの Namespace と Pod を足す
3. アプリ側のマニフェストで、次のようにする
   - サーバーの Pod に専用の ServiceAccount を作り、`serviceAccountName` で指定する（`default` の SA を登録すると、同じ Namespace の他の Pod も通ってしまう）
   - `audience: kappaas-blob` の projected token をマウントする

     ```yaml
     volumes:
       - name: kappaas-blob-token
         projected:
           sources:
             - serviceAccountToken:
                 audience: kappaas-blob
                 expirationSeconds: 600
                 path: token
     ```
4. アプリ側では、次のように使う
   - 呼び出し先は `http://kappaas-blob.kappaas-blob.svc.cluster.local:8080/v1`
   - マウントした token を、**リクエストのたびにファイルから読み直して** `Authorization: Bearer` で送る（kubelet が期限前に入れ替える）

ConfigMap は環境変数として渡しているので、変えた後は同期を待ってから Pod を再起動する（`kubectl -n kappaas-blob rollout restart deploy/kappaas-blob`）。

登録済み: `shakyo`（`system:serviceaccount:shakyo:shakyo-backend`。ServiceAccount と token のマウントは `services/shakyo/base/backend/`）。

## イメージを更新する

1. kappaas-blob リポジトリの main にマージ → GitHub Actions が GHCR に push
2. `services/kappaas-blob/base/deployment.yaml` の `image:` のタグを書き換え、feature ブランチ → dev への PR

## 本番に入れる

開発で使ってみてから行う。**バケットのスタックより先に `kappaas-prod-rolesanywhere` を更新すると失敗する**（バケットのスタックの管理ポリシーを参照するため）。

1. バケットのスタック `kappaas-blob-s3-prod` を作る（上の 1 の `dev` を `prod` に）
2. `aws/rolesanywhere.yaml` の `HasKappaasBlob` の条件を外し、ロール名を `Mappings` に移す（本番は `KappaasBlobRole`）。`kappaas-prod-rolesanywhere` スタックを更新する（本番の external-secrets と kakeibon も使うスタックなので、変更セットを確認してから実行する）
3. `services/kappaas-blob/overlays/prod`（aws-config・configmap の patch）を作り、`argocd-config/applications/overlays/prod/patches/app-kappaas-blob-patch.yaml` を他の app と同じ形（path・targetRevision）に変える
4. dev → main → release の順に PR をマージする
