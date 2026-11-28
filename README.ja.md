# ackbird

[English](README.md)

**ステータス:** v0.1（プレリリース）。**ライセンス:** MIT。

ackbird は、別のマシンで動いているコーディングエージェントが、作業を終えた・行き詰まった・判断を求めている・失敗した、ということを知らせるツールです。「送信側（sender）」マシンのエージェントにタスクを渡して、その場を離れて構いません。作業が終わると、エージェントは小さな通知（*エンベロープ*）をひとつ、作業のそばにある outbox に書き込みます。「コーディネーター（coordinator）」マシンは、その outbox に向けて SSH 越しのロングポールを 1 本張り続けます。使う鍵は、読み取り専用の待機プログラムしか実行できません。通知が現れると、コーディネーターは *wake アダプター*（チャット、スクリプト、Webhook、ファイル）を通じて、対応すべき相手を起こします。誰かがその通知を確認（ack）するまで、起こし直しを続け、最後にはエスカレーションします。

```
 送信側マシン                                     コーディネーターマシン
 ─────────────────                               ──────────────────────────────
 エージェント ──ackbird emit──> ~/relay/<relay>/outbox/
                                │
                                │  制限付き SSH 鍵: 強制コマンド、
                                │  読み取り専用の `ackbird wait`（ロングポール）
                                ▼
                        境界（Linux: 専用の第 2 sshd + systemd 名前空間、
                              macOS: 強制コマンド + Seatbelt）
                                │
                                └──────────────>  ackbird watch ──> 状態ディレクトリ
                                                       │          （claim / ack、
                                                       │           重複排除、インシデント）
                                                       ▼
                                                  wake アダプター ──> あなた / チャット /
                                                  （jsonl、exec、       スクリプト /
                                                   webhook など）       Webhook
```

## ひとことで言うと

- **wake はアダプターです。** 何を知らせるべきかは ackbird が決めます。アダプターはそれを受け渡すだけで、アダプターが成功しても、それで何かが完了することはありません。
- **メールは予備の経路であって、wake の経路ではありません。** 任意の第 2 経路（たとえば通知ごとのメールのコピー）は、記録を運ぶもう一本の道です。それは分類され、outbox と突き合わされるので、どちらかの側の欠けに気づけます。ただし、人を起こすのは常に wake アダプターです。
- **at-least-once（少なくとも 1 回）。** 同じ通知で 2 回起こされることはあり得ます。黙って取りこぼされることはありません。イベントが完了するのは `ackbird state ack` が記録したときだけで、それまで watcher は起こし直しとエスカレーションを続けます。
- **ポーリング用の鍵には、ほとんど価値がありません。** 境界をインストールした送信側では、コーディネーターの鍵にできるのは読み取り専用のロングポール 1 種類だけで、それ以外は何もできません（docs/security-model.md）。
- **依存関係はありません。** POSIX sh と Python 3.9 以上の標準ライブラリだけで動きます。v0.1 にはインストールするパッケージがありません（pip も pyproject もありません）。リポジトリを clone して、役割ごとのスクリプトを実行します。

## クイックスタート: 1 台のマシン、トライアルモード（約 10 分）

送信側とコーディネーターを**同じ**マシンで、セキュリティ境界なしに動かします。*トライアルモード*は機械的にラベル付けされます。すべてのログ行、ヘルスファイル、インシデント、wake バッチに `"boundary": "none-TRIAL"` と書かれます。流れを見るために使い、実際の作業には決して使わないでください。必要なものは `git`、`python3`（3.9 以上）、`ssh`、そして自分の鍵でのログインを受け付ける sshd が動いていることです。

**1. コードを取得し、両方の役割をインストールします。**

```sh
git clone <repository-url> ackbird && cd ackbird
sh install/sender.sh --machine demo --no-skills --yes
sh install/coordinator.sh --wake jsonl --wake-path "$HOME/ackbird-wakes.jsonl"
export PATH="$HOME/.local/bin:$PATH"
```

`install/sender.sh` は CLI を `~/.local/lib/ackbird` にコピーし、`~/.local/bin/ackbird` にリンクを張り、relay ルート `~/relay` を作ります。`install/coordinator.sh` は状態ディレクトリと、初期設定の `~/.config/ackbird/config.toml` を作ります。この設定の wake アダプターは、wake ごとに JSON を 1 行 `~/ackbird-wakes.jsonl` に追記します。

**2. `ackbird wait` しか実行できないポーリング用の鍵を作ります。**

```sh
mkdir -p ~/.ssh && chmod 700 ~/.ssh
ssh-keygen -t ed25519 -N '' -C ackbird-trial -f ~/.ssh/id_ackbird_trial
printf 'restrict,command="%s wait" %s\n' "$HOME/.local/bin/ackbird" \
  "$(cat ~/.ssh/id_ackbird_trial.pub)" >> ~/.ssh/authorized_keys
```

`command=` は、この鍵のすべてのセッションを `ackbird wait` に強制します。`restrict` はフォワーディングと端末を無効にします。それでも、サンドボックスのない自分自身のアカウントであることに変わりはありません。それが「トライアル」の意味です。

**3. コーディネーターに、そのための SSH エイリアスを与えます。** このマシンのホスト鍵は、専用の known_hosts ファイルに固定（pin）します。鵜呑みにせず、フィンガープリントを `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`（システムのものではない sshd を動かしている場合は、その sshd のホスト鍵ファイル）の出力と照合してください。sshd が 22 以外のポートで待ち受けている場合は、`ssh-keyscan` に `-p <port>` を付け、Host ブロックに `Port <port>` の行を加えてください。ssh は Host ブロック内の `~` を、アカウントの passwd 上のホームディレクトリとして展開します。通常のアカウントでは `$HOME` もそこを指しています。あなたの環境で両者が異なる場合は、Host ブロックで絶対パスを使ってください。

```sh
ssh-keyscan -t ed25519 127.0.0.1 > ~/.ssh/ackbird_known_hosts
cat >> ~/.ssh/ackbird_config <<EOF
Host ackbird-demo
  HostName 127.0.0.1
  User $(id -un)
  IdentityFile ~/.ssh/id_ackbird_trial
  IdentitiesOnly yes
  BatchMode yes
  StrictHostKeyChecking yes
  UserKnownHostsFile ~/.ssh/ackbird_known_hosts
  GlobalKnownHostsFile /dev/null
  ControlMaster no
  ControlPath none
  ForwardAgent no
  ClearAllForwardings yes
EOF
cat >> ~/.config/ackbird/config.toml <<'EOF'

[machine.demo]
ssh_alias = "ackbird-demo"
ssh_config = "~/.ssh/ackbird_config"
boundary = "none-TRIAL"
ack_trial = true
EOF
ackbird doctor
```

`doctor` はトライアルのマシンについて WARN を出しますが、FAIL は出ないはずです。

**4. relay を開き、「エージェント」に作業を終えさせ、watch します。**

```sh
ackbird relay open 20990101-demo-01 --machine demo --owner me \
  --run run-01:agent-a --mode live --expires +1h
ackbird emit --relay 20990101-demo-01 --run run-01 --agent agent-a \
  --machine demo --owner me --kind completed --summary "hello from agent-a"
ackbird watch --once --machine demo --owner me
tail -n 1 ~/ackbird-wakes.jsonl
```

`ackbird emit` がイベント ID（event_id）を出力しており、wake の行にも同じイベントが書かれています。ワーカーがするのと同じように、それを確認します（`verify` は `"ok": true` と表示します。このイベントにはレポートがないので、レポートは `unverified` です）。

```sh
ackbird state claim <event_id>
ackbird verify <event_id>
ackbird state ack <event_id> run-01 outbox
```

もう一度 `ackbird watch --once --machine demo --owner me` を実行すると、ロングポールを最大 25 秒（`wait_timeout_s`）開いたあと、今度は何も起きません。ack しなければ、その後の実行で +3 分と +10 分に起こし直し、それからエスカレーションします。

**後片付け**として、`~/.ssh/authorized_keys` から `ackbird-trial` の行を、`~/.ssh/ackbird_config` から `ackbird-demo` のブロックを、設定ファイルから `[machine.demo]` テーブルを削除してください。

実際に使うときは docs/setup.md に従ってください。別の送信側マシン、セキュリティ境界、そして watcher と日次チェックのためのスケジューラーを用意します。

## 対応プラットフォーム

| プラットフォーム | 送信側 CLI と outbox | コーディネーター | セキュリティ境界 |
|---|---|---|---|
| Linux（systemd 240 以上、cgroup v2） | 対応 | 対応 | 対応: `install/linux/install-boundary.sh` |
| macOS | 対応 | 対応 | 新しいマシンでの検証（V3）が済むまでは**実験的**: `install/macos/install-boundary.sh` |

どの環境でも Python 3.9 以上が必要です。macOS では Command Line Tools の Python 3.9 で足ります。

## ドキュメント

| ドキュメント | 内容 |
|---|---|
| docs/concept.md | 解決する問題、設計、ackbird ではないもの |
| docs/setup.md | 全手順: コーディネーター、送信側、両方の境界、スケジューリング、アンインストール |
| docs/operations.md | インシデント、doctor、reconcile、鍵のローテーション、更新、バックアップ |
| docs/adapters.md | wake アダプターの契約、同梱のアダプター、独自アダプターの書き方 |
| docs/config.md | 設定ファイル |
| docs/checks.md | mail-classify、reconcile、watchdog、verify、incident、selftest、doctor、bench |
| docs/security-model.md | 境界が何を、どのように守るか、そして明記された限界 |
| docs/protocol.md | エンベロープ、識別子、配送と状態の意味論（規範） |
| spec/ | JSON Schema、wait プロトコル、wake アダプターの契約（規範） |

## ライセンス

MIT。LICENSE を参照してください。
