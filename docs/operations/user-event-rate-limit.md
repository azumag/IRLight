# User session event posting rate admission

Issue #93 の残存受入条件のうち、`POST /v1/sessions/{id}/events` が受け付ける**投稿の頻度**を owner/session 単位で bounded にする運用契約です。保持分離（user-api イベントの retention cap）が「大量投稿で内部監査イベントが押し出されないこと」を保証するのに対し、この gate は「同じ owner が一定時間に何回投稿できるか」を bound し、script 化した・壊れた client による event log / state store / pagination feed の churn を防ぎます。

## 何を制限するか

投稿ごとに key を作り、2 つの sliding window を両方とも通過したときだけ store へ append します。

- burst window: 既定 **30 回 / 60 秒**
- sustained window: 既定 **120 回 / 600 秒**

key は「認証済み owner の user id + session id」です。人間の注記操作（数回/分）に対して十分な余裕を持たせつつ、高速な連投だけを拒否する出発点であり、実 traffic に対する最適値を証明したものではありません。未設定・不正値・範囲外はすべて既定値へ戻ります。

| 環境変数 | 既定値 | 範囲 |
| --- | --- | --- |
| `IRLIGHT_USER_EVENT_RATE_LIMIT_BURST_LIMIT` | `30` | `1..10000` |
| `IRLIGHT_USER_EVENT_RATE_LIMIT_BURST_WINDOW_SECONDS` | `60` | `1..86400` |
| `IRLIGHT_USER_EVENT_RATE_LIMIT_SUSTAINED_LIMIT` | `120` | `1..10000` |
| `IRLIGHT_USER_EVENT_RATE_LIMIT_SUSTAINED_WINDOW_SECONDS` | `600` | `1..86400` |

## API の過負荷契約

window が尽きた場合、store への append を開始せず HTTP 429 を返します。

```json
{"detail":{"code":"USER_EVENT_RATE_LIMITED"}}
```

応答には `Retry-After` ヘッダが付き、window が自然回復するまでの秒数を示します。拒否は期限付きで、operator 操作や手動 unlock は不要です。拒否された投稿は budget を消費しません。

## カウンタの境界

カウンタは Control Plane プロセス内の in-memory state で、永続化も authority も持ちません。Control Plane イメージは単一 uvicorn プロセスで起動する（image `CMD` に `--workers` 指定なし）ため、1 プロセスがそのまま 1 enforcement point です。これは authentication limiter（`auth-rate-limit.md`）の共有 filesystem 契約とは意図的に異なります: 認証と違って cross-account lockout や高コスト KDF は対象ではなく、irlight#93 の保持分離によって大量投稿の被害自体が既に bounded であるため、per-process カウンタが被害に見合う比例した境界です。水平スケールした場合は worker 数だけ実効 limit が乗算される点に留意してください。

tracked key は 4096 件に有界化され、最長 window の経過で自然失効します。counter には payload・token・event 内容を一切保持しません。
