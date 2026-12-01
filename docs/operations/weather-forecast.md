# 業務アプリ weather-forecast（services/weather-forecast）

weather-forecast のマニフェストは `services/weather-forecast/` にあり、Argo CD の `app-weather-forecast` が Namespace `app-weather-forecast` に同期する。
イメージは GHCR の `ghcr.io/cupperservice/weather-forecast`（タグは `sha-<コミット>`）。

## 構成

```
services/weather-forecast/
├── base/                          両環境で共通
│   ├── kustomization.yaml
│   ├── external-secrets.yaml      SecretStore と ExternalSecret（GHCR の PAT）
│   ├── deployment.yaml            replicas 2、ポート 8080、liveness /healthz・readiness /readyz
│   ├── service.yaml               ClusterIP 8080
│   └── httpproxy.yaml             Contour の HTTPProxy（ホスト名は overlays）
└── overlays/
    ├── prod/patches/httpproxy-patch.yaml   LAN 内のホスト名
    └── dev/                       ホスト名と TLS（weather-forecast-tls.yaml）、replicas 1 の deployment-patch
```

- 環境変数・秘密情報は使わない（GHCR の認証情報だけ）
- Application は `argocd-config/applications/base/app-weather-forecast.yaml`。path と targetRevision は `argocd-config/applications/overlays/<env>/patches/app-weather-forecast-patch.yaml`
- Namespace は Application の `CreateNamespace=true` で作られる

| 項目 | 本番 | 開発 |
|---|---|---|
| LAN 内のホスト名 | `http://weather-forecast.local`（192.168.3.120） | `https://weather-forecast-dev.local`（192.168.3.121。HTTP は HTTPS にリダイレクト。証明書は k8s-ca で発行した `overlays/dev/weather-forecast-tls.yaml`） |
| 外部公開 | Cloudflare Tunnel（https://weather-forecast.kappa-as.com。転送先はダッシュボードで設定。[setup/03-external.md](../setup/03-external.md)「Cloudflare Tunnel」） | なし |
| replicas | 2 | 1 |
| 同期するもの | `release` の `overlays/prod` | `dev` の `overlays/dev` |

- resources（requests 100m / 128Mi、limits memory 256Mi）は使用量が分からないまま決めた仮の値。Grafana で様子を見て調整する

## イメージを更新する

1. GHCR に新しいイメージを push する
2. `services/weather-forecast/base/deployment.yaml` の `image:` のタグを書き換え、feature ブランチ → dev への PR
3. 開発（https://weather-forecast-dev.local）で確認 → dev → main → release で本番に反映
