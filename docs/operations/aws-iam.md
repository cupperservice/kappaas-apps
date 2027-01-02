# AWS の認証（IAM Roles Anywhere）

クラスタの中から AWS を使うものは、IAM Roles Anywhere で IAM ロールを引き受ける。アクセスキーは使わない。
設計の経緯は [history/2026-11-iam-roles-anywhere.md](../history/2026-11-iam-roles-anywhere.md)。

## 仕組み

```
cert-manager の CA（ClusterIssuer k8s-ca、CN k8s-on-prem-ca）＝ IAM Roles Anywhere のトラストアンカー
   │ 証明書を発行
   ├─ external-secrets コントローラーの Pod
   │    ├─ aws-credential-helper（ネイティブサイドカー、aws_signing_helper serve、127.0.0.1:9911）
   │    │    証明書 CN=external-secrets → KappaasExternalSecretsRole（開発 KappaasDevExternalSecretsRole）
   │    └─ external-secrets … AWS_EC2_METADATA_SERVICE_ENDPOINT=http://127.0.0.1:9911
   ├─ kakeibon-backend の Pod
   │    ├─ aws-credential-helper（同上）
   │    │    証明書 CN=kakeibon-backend → KakeibonBackendRole（開発 KakeibonBackendDevRole）
   │    └─ backend … AWS_EC2_METADATA_SERVICE_ENDPOINT=http://127.0.0.1:9911
   └─ shakyo-backend の Pod
        ├─ aws-credential-helper（同上）
        │    証明書 CN=shakyo-backend → ShakyoBackendRole（開発 ShakyoBackendDevRole）
        └─ backend … AWS_EC2_METADATA_SERVICE_ENDPOINT=http://127.0.0.1:9911
```

| 利用者 | 証明書（CN） | ロール（本番 / 開発） | 権限 |
|---|---|---|---|
| external-secrets コントローラー | `external-secrets` | `KappaasExternalSecretsRole` / `KappaasDevExternalSecretsRole` | Secrets Manager の読み取り（`aws/rolesanywhere.yaml` の `SecretArns`） |
| kakeibon-backend | `kakeibon-backend` | `KakeibonBackendRole` / `KakeibonBackendDevRole` | その環境の DynamoDB テーブル・S3 バケット、SES の送信 |
| shakyo-backend | `shakyo-backend` | `ShakyoBackendRole` / `ShakyoBackendDevRole` | その環境の DynamoDB テーブル（shakyo リポジトリの `cloudformation/`）。筆跡と画像は kappaas-blob |
| kappaas-auth | `kappaas-auth` | `KappaasAuthRole` / `KappaasAuthDevRole` | その環境の Cognito User Pool の管理 API（kappaas-auth リポジトリの `cloudformation/cognito.yaml` の管理ポリシー） |
| kappaas-blob | `kappaas-blob` | `KappaasBlobRole` / `KappaasBlobDevRole` | その環境のバケットの読み書き（kappaas-blob リポジトリの `cloudformation/s3.yaml` の管理ポリシー） |
| kappaas-mail-sender | `kappaas-mail-sender` | `KappaasMailSenderRole` / `KappaasMailSenderDevRole` | SES の送信（送信元 `noreply@kappa-as.com` だけ）と、不達の通知のキュー（SQS）の読み取り |

- トラストアンカー・ロール・プロファイルは CloudFormation のスタック（[aws/rolesanywhere.yaml](../../aws/rolesanywhere.yaml)、環境ごとに `kappaas-<env>-rolesanywhere`）で作る。作り方は [setup/06-gitops.md](../setup/06-gitops.md) の 4
- ロールの信頼ポリシーは「その環境のトラストアンカー（`aws:SourceArn`）」かつ「証明書の CN」が条件。同じ CA の別の証明書では引き受けられない
- サイドカーは Pod の中の `127.0.0.1:9911` で待ち受けるだけなので、資格情報は Pod の外に出ない。ネイティブサイドカー（`initContainers` に `restartPolicy: Always`）なので、サイドカーの startupProbe が通るまで本体が起動しない
- ARN は環境ごとに `charts/external-secrets/<env>/values.yaml`（`aws.*`）・`services/kakeibon/overlays/<env>/patches/backend/aws-config-patch.yaml`・`services/kappaas-auth/overlays/<env>/patches/aws-config-patch.yaml`・`services/shakyo/overlays/<env>/patches/backend/aws-config-patch.yaml`・`services/kappaas-blob/overlays/<env>/patches/aws-config-patch.yaml`・`services/kappaas-mail-sender/overlays/<env>/patches/aws-config-patch.yaml`
- 証明書は cert-manager が自動で更新し、サイドカーは資格情報を更新するたびに証明書を読み直す

### 確認

```bash
# [Mac] サイドカーが引き受けたロール名
kubectl --context <env> -n external-secrets exec deploy/external-secrets -c aws-credential-helper -- sh -c '
  T=$(curl -s -X PUT http://127.0.0.1:9911/latest/api/token -H "X-aws-ec2-metadata-token-ttl-seconds: 60")
  curl -s -H "X-aws-ec2-metadata-token: $T" http://127.0.0.1:9911/latest/meta-data/iam/security-credentials/; echo'
kubectl --context <env> get secretstore,externalsecret -A          # Ready / SecretSynced
```

## サイドカーの helper とイメージを更新する

`aws_signing_helper` は AWS の資格情報を扱うため、取得したファイルを SHA256 で確かめ、一致しなければ initContainer（download-helper）を失敗させて Pod を起動しない。イメージ（`alpine`・`amazonlinux`）も、同じタグのまま中身が変わらないようダイジェストで固定している。どれも Dependabot では更新されないので、手で変える。

同じ定義が次の 6 か所にあるので、すべて同じ値にそろえる。

- `charts/external-secrets/values.yaml`（`extraInitContainers`）
- `services/kakeibon/base/backend/deployment.yaml`
- `services/kappaas-auth/base/deployment.yaml`
- `services/shakyo/base/backend/deployment.yaml`
- `services/kappaas-blob/base/deployment.yaml`
- `services/kappaas-mail-sender/base/deployment.yaml`

```bash
# [Mac] helper の版を上げるとき。ハッシュは https://docs.aws.amazon.com/rolesanywhere/latest/userguide/credential-helper.html の表の値を使い、
# ダウンロードしたものと一致することも確かめる（URL の版とハッシュ HELPER_SHA256 を一緒に変える）
curl -sSfLo /tmp/aws_signing_helper https://rolesanywhere.amazonaws.com/releases/<版>/X86_64/Linux/Amzn2023/aws_signing_helper
shasum -a 256 /tmp/aws_signing_helper

# [Mac] イメージのダイジェスト（マルチアーキテクチャのインデックスの値）
docker buildx imagetools inspect alpine:<タグ> --format '{{json .Manifest.Digest}}'
docker buildx imagetools inspect amazonlinux:2023 --format '{{json .Manifest.Digest}}'
```

- 今の 1.8.2 のハッシュは AWS のページに載っていない（載っているのは最新版だけ）。2026-12-26 に取得した実物の値を固定している
- `amazonlinux:2023` はダイジェストで固定したため、OS の更新は取り込まれない。数か月に一度、helper の版と合わせて見直す

## シークレットを追加する

1. Secrets Manager に登録する（[setup/03-external.md](../setup/03-external.md)「Secrets Manager」）
2. そのシークレットが、その環境の ExternalSecretsRole で読める範囲か確認する（`aws/rolesanywhere.yaml` の `Mappings` → `SecretArns`）
   - 範囲外なら `SecretArns` に足して PR → マージ後にスタックを更新する（下）
3. SecretStore（その Namespace のもの）と ExternalSecret をマニフェストに足す

## スタックを更新する

テンプレートを変えたとき、またはクラスタを作り直して CA が変わったとき。

```bash
# [Mac] リポジトリのルートで（テンプレートの変更はマージ済みのブランチで）
kubectl --context <env> get secret k8s-ca-secret -n cert-manager -o jsonpath='{.data.tls\.crt}' | base64 -d > ~/k8s-backup/<env>-ca.crt
aws cloudformation deploy --region ap-northeast-1 --stack-name kappaas-<env>-rolesanywhere \
  --template-file aws/rolesanywhere.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides Environment=<env> CaCertificate="$(cat ~/k8s-backup/<env>-ca.crt)"
```

- `SecretArnPatterns` を指定すると `SecretArns` の既定は使われない（必要なものをすべてカンマ区切りで書く）。普段はテンプレートの `Mappings` を変える
- 本番のスタックの変更は、本番の external-secrets・kakeibon・kappaas-auth・shakyo・kappaas-blob に影響する。差分を `aws cloudformation deploy --no-execute-changeset` と `describe-change-set` で確認してから実行する
- どちらのスタックも Cognito のスタック `kappaas-auth-<env>` の管理ポリシーを参照する。無いと更新が失敗するので、先に作る（[kappaas-auth.md](kappaas-auth.md)）
- どちらのスタックもバケットのスタック `kappaas-blob-s3-<env>` の管理ポリシーも参照する。同じく先に作る（[kappaas-blob.md](kappaas-blob.md)）
- どちらのスタックも不達の通知のスタック `kappaas-mail-sender-ses-<env>` の管理ポリシーも参照する。同じく先に作る（[kappaas-mail-sender.md](kappaas-mail-sender.md)）

## AWS を使うものを新しく足す

kakeibon-backend と同じ形にする。

1. `aws/rolesanywhere.yaml` にロールを足す（信頼ポリシーの CN を新しい名前に、権限は必要なものだけ）。プロファイルの `RoleArns` にも足す
2. その Pod に、k8s-ca で発行する Certificate（CN を 1 と同じに）・ARN の ConfigMap・サイドカーを足す（`services/kakeibon/base/backend/` の `aws-certificate.yaml`・`aws-config.yaml`・`deployment.yaml` が見本）
3. スタックを更新して、Outputs の ARN を ConfigMap に書く
