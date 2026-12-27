# 認証サービス kappaas-auth（services/kappaas-auth）

kappaas-auth は、業務アプリが共通で使う認証・ユーザー管理の API（裏側は Cognito）。マニフェストは `services/kappaas-auth/` にあり、Argo CD の `app-kappaas-auth` が Namespace `kappaas-auth` に同期する。
アプリのソース・API の仕様（`openapi.yaml`）・Cognito の CloudFormation テンプレートは kappaas-auth リポジトリ。イメージは GHCR の `ghcr.io/cupperservice/kappaas-auth`（タグは `sha-<コミット>`）。

## 構成

```
services/kappaas-auth/
├── base/                          両環境で共通
│   ├── external-secrets.yaml      SecretStore と ExternalSecret（GHCR の PAT、トークンの鍵、client secret）
│   ├── configmap.yaml             発行先のサービス・プロキシの段数・サービスから使う API の呼び出し元など
│   ├── deployment.yaml            ポート 8080、liveness /health・readiness /readyz、AWS 認証のサイドカー
│   ├── serviceaccount.yaml        kappaas-auth 自身の SA（kube-apiserver の公開鍵を取る）
│   ├── aws-certificate.yaml・aws-config.yaml   サイドカー用（aws-iam.md）
│   ├── service.yaml               ClusterIP 8080
│   ├── valkey.yaml                レート制限の回数を共有する Valkey（Deployment・Service・NetworkPolicy）
│   ├── valkey-sessions.yaml       サーバー側のセッションを置く Valkey（StatefulSet・PVC・Service・NetworkPolicy）
│   ├── httpproxy.yaml             Contour の HTTPProxy（ホスト名は overlays）
│   └── networkpolicy.yaml         接続できる相手（Contour の Envoy と、利用するアプリ）
└── overlays/{prod,dev}/           環境ごとの値（User Pool・issuer・鍵の取得元・ARN・ホスト名）、TLS 証明書。開発は replicas 1
```

| 項目 | 本番 | 開発 |
|---|---|---|
| Cognito のスタック | `kappaas-auth-prod` | `kappaas-auth-dev` |
| トークンの鍵（Secrets Manager） | `kappaas-auth/prod/` の同じ名前 | `kappaas-auth/dev/signing-key`・`kappaas-auth/dev/token-encryption-key` |
| app client のシークレット（Secrets Manager） | `kappaas-auth/prod/cognito-client-secret` | `kappaas-auth/dev/cognito-client-secret`（Cognito のスタックが作って値も入れる） |
| IAM ロール（サイドカー） | `KappaasAuthRole`（`kappaas-auth-prod-cognito-access`） | `KappaasAuthDevRole`（権限は Cognito のスタックの管理ポリシー `kappaas-auth-dev-cognito-access`） |
| メールの送信元 | SES（`noreply@kappa-as.com`。kakeibon と共用のドメイン） | Cognito の標準送信（英語、1 日 50 通まで） |
| LAN 内の URL | `https://kappaas-auth.local`（192.168.3.120） | `https://kappaas-auth-dev.local`（192.168.3.121） |
| クラスタ内の URL | `http://kappaas-auth.kappaas-auth.svc.cluster.local:8080` | ← |

- 設定や鍵が足りない・仮の値のままだと、起動時にエラーで終了する（ログに原因が出る）
- `/readyz` は Cognito への疎通を確認する。**AWS の認証が無いと Ready にならない**
- レート制限のクライアント IP は `X-Forwarded-For` の右端から取る（`TRUSTED_PROXY_COUNT: "1"` は Contour の 1 段分）。クラスタ内から Contour を通さずに呼ぶアプリは、利用者の IP を `X-Forwarded-For` に入れないと、全員が同じ IP として数えられる
- レート制限の回数は Valkey（`valkey.yaml`）に置き、全 Pod で共有する。接続できるのは kappaas-auth の Pod だけ（NetworkPolicy）
  - Valkey が止まってもログインは止まらない。その間は Pod ごとに数え、戻ると共有を再開する（kappaas-auth のログに `[Valkey] unavailable` / `[Valkey] recovered` が出る）。`/readyz` には影響しない
  - 回数は永続化しないので、Valkey が再起動すると 0 に戻る

## セッション用の Valkey

ブラウザにトークンを置かないアプリ（今は shakyo）のために、kappaas-auth はサーバー側のセッション（`/v1/sessions`）を持つ。
セッション（Cognito のリフレッシュトークンを暗号化したもの）は `valkey-sessions.yaml` の Valkey に置く。`/v1/auth/*`（管理者のログインなど）は、この Valkey を使わない。

- 接続先は ConfigMap の `SESSION_VALKEY_URL`。接続できるのは kappaas-auth の Pod だけ（NetworkPolicy）
- 期限：1 日使わなければ切れる。ログインから最長 30 日で切れる（変えるときは ConfigMap に `SESSION_IDLE_SECONDS`・`SESSION_ABSOLUTE_SECONDS` を秒で足す）
- AOF でディスク（PVC `data-valkey-sessions-0`、`openebs-hostpath` の 1Gi）に毎秒書き出す。Pod を作り直してもセッションは残る
- 本番は sirius に固定する（`overlays/prod/patches/valkey-sessions-patch.yaml` の nodeSelector）。spica は NVMe の不具合で繰り返し止まるため。ほかのノードに移すときは、下の「置くノードを変える」
- **止まっている間は、セッションの API が 503 になる**（shakyo のログイン・保存・読み込みができない）。kappaas-auth のログに `[Valkey] session store unavailable` / `[Valkey] session store recovered` が出る。`/readyz` には影響しない
- 上限（64 MB、3 万件ほど）に達すると、古いセッションを消さずに新しいログインを 503 にする

```bash
kubectl --context prod -n kappaas-auth get statefulset,pod,pvc -l app=valkey-sessions
kubectl --context prod -n kappaas-auth get pvc data-valkey-sessions-0
```

### PV のあるノードが戻らないとき

`openebs-hostpath` の PV はノードのディスクにあるため、そのノードが故障すると Pod は他のノードで動けず Pending のままになる。
ノードが戻らないときは、ボリュームを作り直す。**セッションはすべて消え、利用者はログインし直しになる**（データは失ってもよい設計）。

```bash
# 1. どのノードの PV かを確かめる
kubectl --context prod -n kappaas-auth get pvc data-valkey-sessions-0 -o jsonpath='{.spec.volumeName}{"\n"}'
kubectl --context prod get pv <上の名前> -o jsonpath='{.spec.nodeAffinity}{"\n"}'

# 2. PVC と Pod を消す。StatefulSet が別のノードに新しい PVC と Pod を作る
kubectl --context prod -n kappaas-auth delete pvc data-valkey-sessions-0 --wait=false
kubectl --context prod -n kappaas-auth delete pod valkey-sessions-0

# 3. StorageClass が Retain なので、古い PV は Released で残る。ノードを外したあとで消す
kubectl --context prod get pv | grep valkey-sessions
kubectl --context prod delete pv <古い PV の名前>
```

### 置くノードを変える

nodeSelector を変えても、PV が前のノードにあるので、新しい Pod は Pending のままになる。PVC を作り直す。**セッションはすべて消え、利用者はログインし直しになる**。

```bash
# 1. nodeSelector を変えた変更が同期され、valkey-sessions-0 が Pending になっていることを確かめる
kubectl --context prod -n kappaas-auth get pod valkey-sessions-0 -o wide
kubectl --context prod -n kappaas-auth get pvc data-valkey-sessions-0 -o jsonpath='{.spec.volumeName}{"\n"}'   # 古い PV の名前を控える

# 2. PVC と Pod を消す。StatefulSet が新しいノードに PVC と Pod を作る
kubectl --context prod -n kappaas-auth delete pvc data-valkey-sessions-0 --wait=false
kubectl --context prod -n kappaas-auth delete pod valkey-sessions-0
kubectl --context prod -n kappaas-auth get pod,pvc -o wide | grep valkey-sessions   # 新しいノードで Running・Bound

# 3. 古い PV（Retain なので Released で残る）を消す。前のノードのディレクトリ（/var/openebs/local/<PV の名前>）も、そのノードで消してよい
kubectl --context prod delete pv <古い PV の名前>
```

## サービスから使う API

自分の登録画面を持つアプリ（今は kakeibon）は、そのアプリのサーバーから利用者を作り（`POST /v1/service-users`）、自分のアプリのロールを付け外しする（`PUT /v1/service-users/{id}/roles`）。

- 認証は、呼び出し元 Pod の projected ServiceAccount token（audience `kappaas-auth`）。kappaas-blob と同じ方式（[kappaas-blob.md](kappaas-blob.md)「認証」）
- 受け入れる呼び出し元は ConfigMap の `AUTH_CLIENTS`（`サービス名=system:serviceaccount:<namespace>:<name>`）。サービス名は `KAPPAAS_SERVICES` にあるもの
- 呼び出し元が触れるのは、自分のアプリのロールだけ。既にいる利用者のパスワードは変えられず、利用者の削除もできない
- 公開鍵は kube-apiserver の `/openid/v1/jwks` から、kappaas-auth 自身の SA（`serviceaccount.yaml`）の token で取る。取れない間は、この API が 503 になる（ログインには影響しない）
- `AUTH_CLIENTS` を空にすると、どのアプリにも使わせない（403）

## 公開方法

インターネットには公開しない。各アプリの**サーバー側**から、クラスタ内の URL で呼ぶ（ブラウザから直接は呼ばない）。

| 項目 | 本番 | 開発 |
|---|---|---|
| issuer（トークンの `iss`） | `https://auth.kappa-as.com`（識別名。DNS には登録しない） | `https://kappaas-auth-dev.local` |
| LAN からの入口（管理用） | `https://kappaas-auth.local` | `https://kappaas-auth-dev.local` |
| アプリから | クラスタ内の URL | ← |

- 接続できるのは、Contour の Envoy と `networkpolicy.yaml` に書いたアプリだけ（今は shakyo-backend と kakeibon-backend。[shakyo.md](shakyo.md)・[kakeibon.md](kakeibon.md)）
- 後からインターネットに公開しても issuer は変えない。変えると、全アプリの検証の設定を同時に変えることになる

## 初めて入れる（開発）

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
POOL=<その環境の UserPoolId>; EMAIL=<メールアドレス>; NAME=<名前>
read -rs "PW?パスワード（15文字以上）: "                            # zsh
aws cognito-idp admin-create-user --region ap-northeast-1 --user-pool-id $POOL --username "$EMAIL" --message-action SUPPRESS \
  --user-attributes Name=email,Value="$EMAIL" Name=email_verified,Value=true Name=name,Value="$NAME"
aws cognito-idp admin-set-user-password --region ap-northeast-1 --user-pool-id $POOL --username "$EMAIL" --password "$PW" --permanent
aws cognito-idp admin-add-user-to-group --region ap-northeast-1 --user-pool-id $POOL --username "$EMAIL" --group-name kappaas:admin
unset PW
```

## ユーザーを招待する

管理者はパスワードを決めない。ユーザーを作ると本人に 6 桁のコードがメールで届き（本番は SES から日本語の「確認コードのお知らせ」、開発は Cognito の標準送信で英語のパスワード再設定メール）、本人がそのコードでパスワードを決めるとログインできる。宛先を間違えたら、そのユーザーをすぐ削除する。

```bash
# [Mac] 管理者: ログインして招待する（zsh）
API=https://kappaas-auth.local/v1        # 開発は https://kappaas-auth-dev.local/v1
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
3. `services/kappaas-auth/base/networkpolicy.yaml` の `from` に、そのアプリのサーバーの Namespace と Pod を足す
   - 利用者の作成・ロールの設定もさせるときは、`AUTH_CLIENTS` にそのアプリの ServiceAccount を足し、アプリの Pod に audience `kappaas-auth` の projected token をマウントする（上の「サービスから使う API」）
4. アプリ側では、次のように使う
   - 呼び出し先は `http://kappaas-auth.kappaas-auth.svc.cluster.local:8080/v1`、公開鍵は同じホストの `/.well-known/jwks.json`
   - トークンの `iss`（上の issuer）と `aud`（サービス名）を検証する
   - 利用者の IP を `X-Forwarded-For` の右端に入れる（レート制限に使う）

ConfigMap・Secret は環境変数として渡しているので、変えた後は同期を待ってから Pod を再起動する（`kubectl -n kappaas-auth rollout restart deploy/kappaas-auth`）。

## 本番に入れる

本番の Cognito・IAM を先に作ってから、マニフェストを入れる。**3 を 1・2 より先に行うと、本番の `kappaas-prod-rolesanywhere` の更新が失敗する**（Cognito のスタックの管理ポリシーを参照するため）。

```bash
# [Mac] 1. Cognito が SES（kakeibon と共用の kappa-as.com）から送れるようにする
aws sesv2 create-email-identity-policy --region ap-northeast-1 --email-identity kappa-as.com --policy-name cognito-send \
  --policy '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"email.cognito-idp.amazonaws.com"},"Action":["ses:SendEmail","ses:SendRawEmail"],"Resource":"arn:aws:ses:ap-northeast-1:391726422976:identity/kappa-as.com","Condition":{"StringEquals":{"aws:SourceAccount":"391726422976"}}}]}'

# 2. Cognito のスタック（kappaas-auth リポジトリのルートで）
aws cloudformation deploy --region ap-northeast-1 --stack-name kappaas-auth-prod \
  --template-file cloudformation/cognito.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides Environment=prod PasswordMinimumLength=15 \
    SesSourceArn=arn:aws:ses:ap-northeast-1:391726422976:identity/kappa-as.com \
    "SesFromAddress=kappaas <noreply@kappa-as.com>"
# 鍵を入れるコマンドを表示して実行する
aws cloudformation describe-stacks --region ap-northeast-1 --stack-name kappaas-auth-prod \
  --query 'Stacks[0].Outputs[?OutputKey==`SecretSetupCommands`].OutputValue' --output text
```

3. `kappaas-prod-rolesanywhere` スタックを更新する（[aws-iam.md](aws-iam.md)「スタックを更新する」。本番の external-secrets と kakeibon も使うスタックなので、変更セットを確認してから実行する）
4. 2 の `UserPoolId`・`UserPoolClientId` を `services/kappaas-auth/overlays/prod/patches/configmap-patch.yaml` に書く
5. dev → main → release の順に PR をマージし、Mac の `/etc/hosts` の `192.168.3.120` の行に `kappaas-auth.local` を足す
6. 最初の管理者を作る（上の「最初の管理者を作る」。User Pool は本番のもの）
