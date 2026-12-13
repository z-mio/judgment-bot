<div align="center">

# 🛡️ Telegramの风纪委员

**行動検知ベースの Telegram グループ認証・スパム対策 Bot**

[![Telegram](https://img.shields.io/badge/Telegram-@Shirai__Kuroko__Bot-26A5E4?logo=telegram&logoColor=white)](https://t.me/Shirai_Kuroko_Bot)
[![Python](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Kurigram](https://img.shields.io/badge/Kurigram-MTProto-26A5E4?logo=telegram&logoColor=white)](https://github.com/KurimuzonAkuma/kurigram)
[![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](docker-compose.yaml)
[![License](https://img.shields.io/github/license/z-mio/judgment-bot)](LICENSE)

[简体中文](README.md) · [English](README.en.md) · **日本語** · [Русский](README.ru.md)

</div>

---

> [!NOTE]
> Bot の返信は中国語です。認証メッセージのみ中国語と英語の 2 言語表示です。

## ✨ 機能

- 🧩 **入室認証**：内蔵絵文字ボタン、Turnstile Mini App、外部行動リスク制御の 3 段階から選択可能
- 💬 **コメント欄認証**：未参加のチャンネルコメント投稿者をその場で認証、通過後は全グループで 30 日間免除
- 🚨 **荒らし対策**：急激な参加には無言キックで対処、緩やかな侵入には強制チャレンジを自動付与
- 🔨 **メンバーによるキック**：参加 30 日以上のメンバーが `/kick` で新規スパムを BAN し直近投稿を一括削除
- 🧹 **自動クリーンアップ**：入退室メッセージ、30 日失敗マーク付き発言、新規メンバーのゲスト Bot 呼び出しを自動削除

## 🏗️ アーキテクチャ

オープンソース側はセッション・権限・処分に特化し、公式ホスティングのリスク制御サービス（`verify.telekit.org`）を任意で連携可能。障害時は自動で内蔵ボタン認証へフォールバックします。

```mermaid
flowchart LR
    TG["Telegram グループ / コメント欄"] <-->|MTProto| BOT["judgment-bot (オープンソース実行側)"]
    BOT <--> REDIS[("Redis 7")]
    BOT -.->|標準 / フォールバック| LOCAL["絵文字ボタン / Turnstile"]
    BOT <-->|任意連携| RISK["公式行動リスク制御サービス<br/>verify.telekit.org"]
```

## 📖 コマンド

| コマンド | 権限 | 説明 |
| --- | --- | --- |
| `/kick` | 古参メンバー / 管理者 | スパムに返信して BAN と直近 100 件からの投稿削除、チャンネル投稿への返信はチャンネルを BAN（管理者のみ） |
| `/unban <@ユーザー名 \| ID>` | 管理者 | BAN 解除と DM 通知 |
| `/raid [on \| off]` | 管理者 | 荒らし対策の統計表示、または手動切替 |
| `/start` · `/help` | 全員 | コマンド一覧を表示 |

<details>
<summary><b>ルールと制限</b></summary>

<br>

- **`/kick`**：実行者は参加 30 日以上・対象は 30 日未満。クールダウンは在籍日数別（90 日以上 1 分 / 60 日以上 30 分 / 30 日以上 1 時間）、管理者は制限なし
- **突発荒らし対策**：5 分で 15 人以上かつ通過率 20% 以下、または 1 分で 20 人以上で自動開始。10 分以上経過かつ直近 5 分が 5 人未満で自動終了
- **スロードリップ検知**：60 分で 20 人以上かつ通過率 15% 以下で強制チャレンジ付与、直近 30 分が 5 人未満で自動解除
- **コメント欄認証**：制限時間 30 秒、タイムアウトで削除、同一グループで 5 回連続失敗すると BAN。グループメンバーとチャンネル管理者は免除

</details>

## 🚀 クイックスタート

1. [@BotFather](https://t.me/BotFather) で `BOT_TOKEN`、[my.telegram.org](https://my.telegram.org) で `API_ID` と `API_HASH` を取得
2. Bot をグループ管理者に追加（**ユーザーの追放**・**メッセージの削除**権限。チャンネル管理者を自動免除する場合は連携チャンネルの管理者にも追加）
3. 設定して起動：

```shell
cp .env.example .env
docker compose up -d
```

<details>
<summary>ソースから実行 (Python 3.12+ / uv / Redis)</summary>

<br>

```shell
uv sync
uv run bot.py
```

</details>

## ⚙️ 設定

| 変数 | 説明 | デフォルト |
| --- | --- | --- |
| `API_ID` | Telegram API ID | **必須** |
| `API_HASH` | Telegram API Hash | **必須** |
| `BOT_TOKEN` | BotFather のトークン | **必須** |

<details>
<summary><b>任意設定 (プロキシ / Redis / Turnstile / 外部リスク制御)</b></summary>

<br>

| 変数 | 説明 | デフォルト |
| --- | --- | --- |
| `BOT_PROXY` | プロキシ URL（`PROXY` 互換） | 空 |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_PASSWORD` | Redis 接続（`docker compose` では自動設定） | `localhost` / `6379` / 空 |
| `DEBUG` | デバッグログ（`true` / `false`） | `false` |
| `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY` | 両方設定すると内蔵 Mini App 認証を有効化 | 空 |
| `TURNSTILE_HOSTNAME` | Turnstile のドメイン検証 | 空 |
| `VERIFY_WEB_HOST` / `VERIFY_WEB_PORT` | 内蔵 Web・コールバックの待受アドレス/ポート | `0.0.0.0` / `8080` |
| `RISK_API_URL` / `RISK_API_SECRET` | 公式サービス（`https://verify.telekit.org`）と発行シークレット | 空 |
| `RISK_BOT_ID` / `RISK_KEY_VERSION` | インスタンス ID とキーバージョン | `judgment-bot` / `v1` |
| `RISK_MODE` | `off` / `shadow` / `challenge_only` / `enforce` | `off` |

- 内蔵 Turnstile 利用時は `VERIFY_WEB_PORT` を HTTPS で公開し、`@BotFather` の Mini App に設定
- 公式リスク制御連携時は `RISK_API_URL` と `@BotFather` の Mini App URL の両方に `https://verify.telekit.org` を設定

</details>

## 📄 License

[MIT](LICENSE) © 梓澪
