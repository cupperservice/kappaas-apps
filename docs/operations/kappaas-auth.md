# 認証サービス kappaas-auth（services/kappaas-auth）

kappaas-auth は、業務アプリが共通で使う認証・ユーザー管理の API（裏側は Cognito）。マニフェストは `services/kappaas-auth/` にあり、Argo CD の `app-kappaas-auth` が Namespace `kappaas-auth` に同期する。
アプリのソース・API の仕様（`openapi.yaml`）・Cognito の CloudFormation テンプレートは kappaas-auth リポジトリ。イメージは GHCR の `ghcr.io/cupperservice/kappaas-auth`（タグは `sha-<コミット>`）。

**開発クラスタだけに入れている。** 本番は `argocd-config/applications/overlays/prod/patches/app-kappaas-auth-patch.yaml` の `$patch: delete` で除いている。

## 構成

```
services/kappaas-auth/
├── base/                          両環境で共通
│   ├── external-secrets.yaml      SecretStore と ExternalSecret（GHCR の PAT、トークンの鍵、client secret）
│   ├── configmap.yaml             発行先のサービス・プロキシの段数など
│   ├── deployment.yaml            ポート 8080、liveness /health・readiness /readyz、AWS 認証のサイドカー
│   ├── aws-certificate.yaml・aws-config.yaml   サイドカー用（aws-iam.md）
│   ├── service.yaml               ClusterIP 8080
│   ├── valkey.yaml                レート制限の回数を共有する Valkey（Deployment・Service・NetworkPolicy）
│   └── httpproxy.yaml             Contour の HTTPProxy（ホスト名は overlays）
└── overlays/dev/                  開発の値（User Pool・issuer・鍵の取得元・ARN・ホスト名）、TLS 証明書、replicas 1
```

| 項目 | 開発 |
|---|---|
| Cognito のスタック | `kappaas-auth-dev` |
| トークンの鍵（Secrets Manager） | `kappaas-auth/dev/signing-key`・`kappaas-auth/dev/token-encryption-key` |
| app client のシークレット（Secrets Manager） | `kappaas-auth/dev/cognito-client-secret`（Cognito のスタックが作って値も入れる） |
| IAM ロール（サイドカー） | `KappaasAuthDevRole`（権限は Cognito のスタックの管理ポリシー `kappaas-auth-dev-cognito-access`） |
| LAN 内の URL | `https://kappaas-auth-dev.local`（192.168.3.121） |
| クラスタ内の URL | `http://kappaas-auth.kappaas-auth.svc.cluster.local:8080` |

- 設定や鍵が足りない・仮の値のままだと、起動時にエラーで終了する（ログに原因が出る）
- `/readyz` は Cognito への疎通を確認する。**AWS の認証が無いと Ready にならない**
- レート制限のクライアント IP は `X-Forwarded-For` の右端から取る（`TRUSTED_PROXY_COUNT: "1"` は Contour の 1 段分）。クラスタ内から Contour を通さずに呼ぶアプリは、利用者の IP を `X-Forwarded-For` に入れないと、全員が同じ IP として数えられる
- レート制限の回数は Valkey（`valkey.yaml`）に置き、全 Pod で共有する。接続できるのは kappaas-auth の Pod だけ（NetworkPolicy）
  - Valkey が止まってもログインは止まらない。その間は Pod ごとに数え、戻ると共有を再開する（kappaas-auth のログに `[Valkey] unavailable` / `[Valkey] recovered` が出る）。`/readyz` には影響しない
  - 回数は永続化しないので、Valkey が再起動すると 0 に戻る

## 初めて入れる

上から順に行う。順番を変えると、スタックの更新が失敗するか、仮の鍵がクラスタに入る。

**[Mac]** 1〜3 は kappaas-auth リポジトリのルートで。

```bash
# 1. Cognito（User Pool・グループ・鍵のシークレット・IAM ポリシー）
aws cloudformation deploy --region ap-northeast-1 --stack-name kappaas-auth-dev \
  --template-file cloudformation/cognito.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides Environment=dev PasswordMinimumLength=15

# 2. 鍵を作って Secrets Manager に入れる（表示されたコマンドを実行する。鍵は画面に出ない）
aws cloudformation describe-stacks --region ap-northeast-1 --stack-name kappaas-auth-dev \
  --query 'Stacks[0].Outputs[?OutputKey==`SecretSetupCommands`].OutputValue' --output text

# 3. UserPoolId・UserPoolClientId を確認する
aws cloudformation describe-stacks --region ap-northeast-1 --stack-name kappaas-auth-dev \
  --query 'Stacks[0].Outputs[?starts_with(OutputKey,`UserPool`)].[OutputKey,OutputValue]' --output table
```

4. `kappaas-dev-rolesanywhere` スタックを更新する（[aws-iam.md](aws-iam.md)「スタックを更新する」）。5 の PR に `aws/rolesanywhere.yaml` の変更も入っている場合は、マージ前にその PR のブランチのテンプレートで更新する
5. 3 の値を `services/kappaas-auth/overlays/dev/patches/configmap-patch.yaml` に書き、dev への PR をマージする
6. Mac の `/etc/hosts` の `192.168.3.121` の行に `kappaas-auth-dev.local` を足し、確認する

```bash
kubectl --context dev -n kappaas-auth get pod,externalsecret,certificate
curl https://kappaas-auth-dev.local/readyz                      # {"status":"ready"}
```

### 最初の管理者を作る

サインアップの API は無く、ユーザーを作る API は管理者しか使えないので、1 人目だけ AWS CLI で作る。

```bash
# [Mac]
POOL=<UserPoolId>; EMAIL=<メールアドレス>; NAME=<名前>
read -rs "PW?パスワード（15文字以上）: "                            # zsh
aws cognito-idp admin-create-user --region ap-northeast-1 --user-pool-id $POOL --username "$EMAIL" --message-action SUPPRESS \
  --user-attributes Name=email,Value="$EMAIL" Name=email_verified,Value=true Name=name,Value="$NAME"
aws cognito-idp admin-set-user-password --region ap-northeast-1 --user-pool-id $POOL --username "$EMAIL" --password "$PW" --permanent
aws cognito-idp admin-add-user-to-group --region ap-northeast-1 --user-pool-id $POOL --username "$EMAIL" --group-name kappaas:admin
unset PW
```

## ユーザーを招待する

管理者はパスワードを決めない。ユーザーを作ると本人に 6 桁のコードがメールで届き（Cognito の標準送信なので英語のパスワード再設定メール）、本人がそのコードでパスワードを決めるとログインできる。宛先を間違えたら、そのユーザーをすぐ削除する。

```bash
# [Mac] 管理者: ログインして招待する（zsh）
API=https://kappaas-auth-dev.local/v1
read -r "ADMIN?管理者のメールアドレス: "; read -rs "PW?管理者のパスワード: "; echo
TOKEN=$(E="$ADMIN" P="$PW" jq -n '{email:env.E,password:env.P}' \
  | curl -sS $API/auth/login -H 'Content-Type: application/json' -d @- | jq -r .accessToken); unset PW
read -r "EMAIL?招待するメールアドレス: "; read -r "NAME?名前: "
E="$EMAIL" N="$NAME" jq -n '{email:env.E,name:env.N,role:"user"}' \
  | curl -sS $API/users -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d @- | jq .

# 招待された人: 届いたコードでパスワードを決める（204 なら成功）
read -r "CODE?メールのコード: "; read -rs "PW?新しいパスワード（15文字以上）: "; echo
E="$EMAIL" C="$CODE" P="$PW" jq -n '{email:env.E,code:env.C,newPassword:env.P}' \
  | curl -sS -o /dev/null -w '%{http_code}\n' $API/auth/password/reset -H 'Content-Type: application/json' -d @-

# ログインできることを確認する（200 なら成功）
E="$EMAIL" P="$PW" jq -n '{email:env.E,password:env.P}' \
  | curl -sS -o /dev/null -w '%{http_code}\n' $API/auth/login -H 'Content-Type: application/json' -d @-; unset PW TOKEN
```

- コードの期限が切れたら、`POST /v1/auth/password/forgot`（本文は `email` だけ）で送り直す
- 管理者はほかのユーザーのメールアドレスを変えられない。変えられるのは本人だけ（`PUT /v1/users/me/email`）

## イメージを更新する

1. kappaas-auth リポジトリの main にマージ → GitHub Actions が GHCR に push
2. `services/kappaas-auth/base/deployment.yaml` の `image:` のタグを書き換え、feature ブランチ → dev への PR

## app client を作り直すとき

Cognito のスタックで app client が作り直されると（`GenerateSecret` を変えたときなど）、client ID とシークレットが変わり、全員が再ログインになる。反映が済むまでログインはできない。

1. 新しい `UserPoolClientId` を `services/kappaas-auth/overlays/<env>/patches/configmap-patch.yaml` に書いて反映する
2. ExternalSecret は `refreshPolicy: OnChange` なので、Secrets Manager の値が変わっただけでは読み直さない。読み直させてから Pod を再起動する

```bash
kubectl --context dev -n kappaas-auth annotate externalsecret kappaas-auth-secret force-sync=$(date +%s) --overwrite
kubectl --context dev -n kappaas-auth rollout restart deploy/kappaas-auth
```

## 利用するサービスを足す

1. kappaas-auth リポジトリの `cloudformation/cognito.yaml` にグループ（`<サービス>:<ロール>`）を足し、スタックを更新する
2. `services/kappaas-auth/base/configmap.yaml` の `KAPPAAS_SERVICES` にサービス名を足す（カンマ区切り）

ConfigMap・Secret は環境変数として渡しているので、変えた後は同期を待ってから Pod を再起動する（`kubectl -n kappaas-auth rollout restart deploy/kappaas-auth`）。

## 本番に入れるとき

1. 公開方法とホスト名（issuer になる）を決める。メールは SES から送る（Cognito の標準送信は 1 日 50 通まで・英語）
2. 本番の Cognito のスタック（`Environment=prod`）を作り、鍵を入れる
3. `aws/rolesanywhere.yaml` の `HasKappaasAuth` を外し、ロール名を環境ごとにする（`Mappings`）。本番の `SecretArns` に `kappaas-auth/prod/*` を足す
4. `services/kappaas-auth/overlays/prod` を作り、`app-kappaas-auth-patch.yaml` の `$patch: delete` をやめる
